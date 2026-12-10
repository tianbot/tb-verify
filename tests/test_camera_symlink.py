"""摄像头软链缺失的诊断（2026-11-26 实车问题）。

## 实车现象

一台从 Jetson Nano 改装来的车，摄像头硬件完好（`lsusb` 可见、
`v4l2-ctl --list-devices` 枚举出 video0/video1），但 tb-verify 第 14 项
一直报「图像话题无数据」，用户以为摄像头坏了。

## 实际因果链

    /dev/video0（Realtek 0bda:9143，硬件正常）
      → /etc/udev/rules.d/99-tianbot-usb-cam.rules 只认
        05a3:9230 / 0c45:636b / 0c45:1915 / 32e6:9211
      → 不匹配 → /dev/tianbot_usb_cam 软链不创建
      → supervisor.service 的 ExecStartPre 是
        `for i in {1..30}; do [ -e /dev/tianbot_usb_cam ] && exit 0; sleep 1; done; exit 1`
      → 等 30 秒失败 → supervisord 没起来
      → 它管的 ffmpeg-whip 没跑（`-i /dev/tianbot_usb_cam`）
      → WHIP 推流无源 → bridge 拉不到流 → 图像话题无数据

而旧版 detail 只说「看 /dev/video0 在不在、有没有被独占」——
这两条当时都正常，等于没给任何有用信息。
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from checks.camera import _covered_vid_pids, _diagnose_no_frames  # noqa: E402
from checks import hardware as hardware_check  # noqa: E402
from core.verdict import Status  # noqa: E402


class _Result:
    def __init__(self, stdout="", ok=True, exit_code=None, stderr=""):
        self.stdout = stdout
        self.stderr = stderr
        self.ok = ok
        self.exit_code = exit_code if exit_code is not None else (0 if ok else -1)


class _Remote:
    """按命令子串返回预设输出的假 remote。

    needle 必须是实现**真正发出的命令**里的子串。
    这个类自己不能保证这点，所以下面有 `test_every_needle_matches_a_real_command`
    用 `_RecordingRemote` 把全部命令抓下来逐条比对。

    表项可以是 `(needle, stdout)`，也可以是 `(needle, _Result)` ——
    后者用于「命令失败/空输出」这类需要同时表达 ok 与退出码的场景。
    """

    def __init__(self, table):
        self.table = table

    def run(self, cmd, timeout=30, record=True):
        for needle, out in self.table:
            if needle in cmd:
                if isinstance(out, _Result):
                    return out
                return _Result(out)
        return _Result("", ok=False)


class _MachineRemote:
    """按**机器状态**建模的假 remote（P2-1 用）。

    与 `_Remote` 的区别：它按设备节点分发，能表达「video0 是虚拟设备、
    video1 是真相机」这种现实。按子串表根本表达不了 —— 两次
    `udevadm info -n ...` 会命中同一条 needle，于是「多个候选」这个
    待测性质直接消失。
    """

    def __init__(self, link="missing", target="", nodes=(), vid_pids=None,
                 rules="", supervisor="active", link_failure=False,
                 node_failure=False):
        self.link = link
        self.target = target
        self.nodes = list(nodes)
        self.vid_pids = dict(vid_pids or {})
        self.rules = rules
        self.supervisor = supervisor
        self.link_failure = link_failure
        self.node_failure = node_failure
        self.commands = []

    def run(self, cmd, timeout=30, record=True):
        self.commands.append(cmd)
        if "if [ -L" in cmd:
            if self.link_failure:
                return _Result("", ok=False, stderr="Channel closed")
            if self.link == "ok":
                return _Result(f"TARGET={self.target}\n")
            if self.link == "dangling":
                return _Result(f"DANGLING={self.target}\n")
            if self.link == "notlink":
                return _Result("NOTLINK\n")
            if self.link == "empty":
                return _Result("")
            return _Result("MISSING\n")
        if cmd.startswith("ls /dev/video*"):
            if self.node_failure:
                return _Result("", ok=False)
            return _Result("\n".join(self.nodes) + ("\n" if self.nodes else ""))
        if "udevadm info" in cmd:
            node = cmd.rsplit("-n ", 1)[-1].strip()
            node = node.split()[0] if node else ""
            got = self.vid_pids.get(node)
            if not got:
                return _Result("")
            return _Result(f"ID_VENDOR_ID={got[0]}\nID_MODEL_ID={got[1]}\n")
        if "cat /etc/udev/rules.d" in cmd:
            return _Result(self.rules)
        if "is-active supervisor" in cmd:
            return _Result(f"{self.supervisor}\n")
        return _Result("", ok=False)


class _RecordingRemote(_Remote):
    """与 _Remote 行为一致，另外记录实际发出的每一条命令。"""

    def __init__(self, table):
        super().__init__(table)
        self.commands = []

    def run(self, cmd, timeout=30, record=True):
        self.commands.append(cmd)
        return super().run(cmd, timeout=timeout, record=record)


class TestCoveredVidPids:
    def test_parses_active_rules(self):
        text = (
            'KERNEL=="video[0-9]*", ATTRS{idVendor}=="0c45", '
            'ATTRS{idProduct}=="636b", SYMLINK+="tianbot_usb_cam"\n'
        )
        assert _covered_vid_pids(text) == {"0c45:636b"}

    def test_skips_commented_lines(self):
        """被注释掉的旧规则不生效，不能算进覆盖范围。"""
        text = (
            '#KERNEL=="video[0-9]*", ATTRS{idVendor}=="05a3", '
            'ATTRS{idProduct}=="9230", SYMLINK+="tianbot_usb_cam"\n'
            'KERNEL=="video[0-9]*", ATTRS{idVendor}=="0c45", '
            'ATTRS{idProduct}=="1915", SYMLINK+="tianbot_usb_cam"\n'
        )
        got = _covered_vid_pids(text)
        assert "05a3:9230" not in got
        assert "0c45:1915" in got

    def test_does_not_cross_pair_lines(self):
        """两行各缺一半时不能拼出一个组合。"""
        text = (
            'KERNEL=="video*", ATTRS{idVendor}=="0bda"\n'
            'KERNEL=="video*", ATTRS{idProduct}=="9143"\n'
        )
        assert _covered_vid_pids(text) == set()

    def test_empty_input(self):
        assert _covered_vid_pids("") == set()


class TestDiagnoseNoFrames:
    def _diag(self, table):
        return "\n".join(_diagnose_no_frames(_Remote(table)))

    # ---- 防错：needle 必须真的匹配到实现发出的命令 ----
    #
    # 这类错误在本仓库已出现三次（R28-1 的 ID_VENDOR_ID、P2-1 改造后的
    # 加了引号的路径、以及历史里其它两处）。形态完全一样：
    # mock 的 needle 在实现命令里不存在 → 永远返回空 → 测试断言的东西
    # 压根没被产生，但测试可能因为「恰好没断言到」而继续绿。
    #
    # 下面这个测试不依赖任何具体断言：它把实现真正发出的每条命令抓下来，
    # 要求 table 里的每个 needle 至少命中一条。不命中就是 needle 错了。
    def test_every_needle_matches_a_real_command(self):
        table = [
            ("/dev/tianbot_usb_cam", "MISSING\n"),
            ("ls /dev/video*", "/dev/video0 /dev/video1 \n"),
            ("udevadm info", "ID_VENDOR_ID=0bda\nID_MODEL_ID=9143\n"),
            ("cat /etc/udev/rules.d", ""),
            ("is-active supervisor", "failed\n"),
        ]
        remote = _RecordingRemote(table)
        _diagnose_no_frames(remote)

        issued = remote.commands
        assert issued, "实现没有发出任何命令，测试无从验证"
        for needle, _out in table:
            assert any(needle in cmd for cmd in issued), (
                f"needle {needle!r} 在实现发出的命令里找不到。\n"
                f"实际命令：\n" + "\n".join(f"  {c[:120]}" for c in issued)
            )

    def test_missing_symlink_with_present_device(self):
        """核心场景：video0 在、软链缺、规则不覆盖 0bda:9143。"""
        out = self._diag([
            ("/dev/tianbot_usb_cam", "MISSING\n"),
            ("ls /dev/video*", "/dev/video0 /dev/video1 \n"),
            ("udevadm info", "ID_VENDOR_ID=0bda\nID_MODEL_ID=9143\n"),
            ("cat /etc/udev/rules.d", (
                'KERNEL=="video[0-9]*", ATTRS{idVendor}=="05a3", '
                'ATTRS{idProduct}=="9230", SYMLINK+="tianbot_usb_cam"\n')),
            ("is-active supervisor", "failed\n"),
        ])
        assert "软链" in out and "不存在" in out
        assert "0bda:9143" in out
        assert "规则里没有" in out
        assert "supervisor" in out

    def test_does_not_claim_missing_when_covered(self):
        """规则已覆盖时不该报「规则里没有」。"""
        out = self._diag([
            ("/dev/tianbot_usb_cam", "MISSING\n"),
            ("ls /dev/video*", "/dev/video0 \n"),
            ("udevadm info", "ID_VENDOR_ID=0c45\nID_MODEL_ID=636b\n"),
            ("cat /etc/udev/rules.d", (
                'KERNEL=="video[0-9]*", ATTRS{idVendor}=="0c45", '
                'ATTRS{idProduct}=="636b", SYMLINK+="tianbot_usb_cam"\n')),
            ("is-active supervisor", "active\n"),
        ])
        assert "规则里没有" not in out
        assert "0c45:636b" in out

    def test_uppercase_rule_still_counts_as_covered(self):
        """R28-4：udev 规则写大写 HEX 也是合法的，不能误报。"""
        out = self._diag([
            ("/dev/tianbot_usb_cam", "MISSING\n"),
            ("ls /dev/video*", "/dev/video0 \n"),
            ("udevadm info", "ID_VENDOR_ID=0bda\nID_MODEL_ID=9143\n"),
            ("cat /etc/udev/rules.d", (
                'KERNEL=="video[0-9]*", ATTRS{idVendor}=="0BDA", '
                'ATTRS{idProduct}=="9143", SYMLINK+="tianbot_usb_cam"\n')),
            ("is-active supervisor", "active\n"),
        ])
        assert "规则里没有" not in out, out

    def test_symbol_link_ok_is_reported_as_ok(self):
        out = self._diag([
            ("/dev/tianbot_usb_cam", "/dev/video0\n"),
            ("ls /dev/video*", "/dev/video0 \n"),
            ("udevadm info", "ID_VENDOR_ID=0bda\nID_MODEL_ID=9143\n"),
            ("cat /etc/udev/rules.d", ""),
            ("is-active supervisor", "active\n"),
        ])
        assert "/dev/video0" in out and "不存在" not in out.split("\n")[0]

    def test_no_video_devices_at_all(self):
        out = self._diag([
            ("/dev/tianbot_usb_cam", "MISSING\n"),
            ("ls /dev/video*", ""),
            ("is-active supervisor", "active\n"),
        ])
        assert "一个都没有" in out


class TestDevicesDistinguishesCases:
    """第 5 项要把「设备不在」与「软链没创建」分开说。

    R28-2：原来只有源码断言，实际判定逻辑零测试覆盖。
    现在改为行为测试 —— 真的跑 `checks.devices.run()`。
    """

    class _Remote:
        """按命令形状返回预设值的假 remote。"""

        def __init__(self, present, vid_pid="", listing=""):
            self.present = set(present)
            self.vid_pid = vid_pid
            self.listing = listing

        def run(self, cmd, timeout=30, record=True):
            if cmd.startswith("test -e "):
                path = cmd[len("test -e "):].strip()
                return _Result("", ok=path in self.present)
            if cmd.startswith("readlink -f "):
                return _Result("")
            if cmd.startswith("ls -l /dev/ttyUSB*"):
                return _Result(self.listing)
            if "udevadm info" in cmd:
                return _Result(self.vid_pid)
            return _Result("", ok=False)

    def _run(self, present, vid_pid="", listing=""):
        from checks import devices

        class Ctx:
            pass

        ctx = Ctx()
        ctx.remote = self._Remote(present, vid_pid=vid_pid, listing=listing)
        return devices.run(ctx)

    def test_device_present_but_symlink_missing_is_not_fail(self):
        """底盘串口在、只有摄像头软链缺 → WARN，不能判 FAIL。"""
        result = self._run(
            {"/dev/ttyUSB0", "/dev/video0"},
            vid_pid="ID_VENDOR_ID=0bda\nID_MODEL_ID=9143\n",
        )
        assert result.status is Status.WARN, result.summary
        assert "仅软链未创建" in result.summary, result.summary

    def test_detail_names_the_real_vid_pid(self):
        """报告要告诉用户实际 VID:PID，而不是只说「缺软链」。"""
        result = self._run(
            {"/dev/ttyUSB0", "/dev/video0"},
            vid_pid="ID_VENDOR_ID=0bda\nID_MODEL_ID=9143\n",
        )
        detail = result.detail or ""
        assert "0bda:9143" in detail, detail
        assert "udev" in detail, detail

    def test_detail_survives_device_listing(self):
        """设备清单不能覆盖诊断。

        `ls -l /dev/ttyUSB* …` 在正常车上必然有输出，原来无条件
        `result.detail = listing.stdout`，会把刚生成的诊断整段冲掉。
        """
        result = self._run(
            {"/dev/ttyUSB0", "/dev/video0"},
            vid_pid="ID_VENDOR_ID=0bda\nID_MODEL_ID=9143\n",
            listing="crw-rw---- 1 root dialout 188,0 /dev/ttyUSB0\n",
        )
        detail = result.detail or ""
        assert "仅软链未创建" in result.summary
        assert "0bda:9143" in detail, detail
        assert "设备列表" in detail, detail
        assert "/dev/ttyUSB0" in detail, detail

    def test_incomplete_vid_pid_is_not_printed_as_half_value(self):
        """R28-3：只有 VID 没有 PID 时不能输出 `0bda:` 这种半截值。"""
        result = self._run(
            {"/dev/ttyUSB0", "/dev/video0"},
            vid_pid="ID_VENDOR_ID=0bda\n",
        )
        detail = result.detail or ""
        assert "0bda:" not in detail, detail
        # 读不到也给用户自查办法
        assert "udevadm info" in detail, detail

    def test_missing_base_serial_is_still_fail(self):
        """回归：底盘串口缺失仍必须 FAIL，不能被摄像头分支软化。"""
        result = self._run({"/dev/video0"})
        assert result.status is Status.FAIL
        assert "ttyUSB0" in result.summary

    def test_all_present_is_pass(self):
        result = self._run(
            {"/dev/ttyUSB0", "/dev/tianbot_usb_cam", "/dev/video0"})
        assert result.status is Status.PASS, result.summary


# ---------------------------------------------------------------------------
# P2-1：摄像头四态与按属性识别设备
# ---------------------------------------------------------------------------

class TestSymlinkFourStates:
    """软链必须区分五种情形，否则「读不到」会变成「✓ 存在」。

    旧实现：

        link = r.run("if [ -L ... ]; then readlink -f ...; elif ...; else echo MISSING").stdout.strip()
        if link == "MISSING":   ...
        elif link == "EXISTS_NOT_LINK": ...
        else: 报 ✓                         ← 空输出走这里

    SSH 失败时 stdout 为空，悬挂链接的 `readlink -f` 也可能为空，
    两者都落进 `else` 报「✓ 软链存在」——把一个「不知道」报成了「正常」。
    """

    def _diag(self, remote):
        return "\n".join(_diagnose_no_frames(remote))

    def test_command_failure_is_not_ok(self):
        """readlink 命令失败（ok=False）→ 不能报 ✓，要报无法判断。"""
        out = self._diag(_MachineRemote(link_failure=True, nodes=["/dev/video0"],
                                        vid_pids={"/dev/video0": ("0bda", "9143")}))
        first = out.splitlines()[0]
        assert "✓" not in first, first
        assert "无法判断" in first, first
        assert "不存在" not in first, first

    def test_dangling_symlink_is_its_own_state(self):
        """悬挂软链（-L 真但目标不在）→ 单独报「悬挂」，不能报 ✓。"""
        out = self._diag(_MachineRemote(
            link="dangling", target="/dev/video9",
            nodes=["/dev/video0"],
            vid_pids={"/dev/video0": ("0bda", "9143")},
        ))
        first = out.splitlines()[0]
        assert "✓" not in first, first
        assert "悬挂" in first, first
        assert "/dev/video9" in first, first

    def test_existing_but_not_a_symlink(self):
        out = self._diag(_MachineRemote(
            link="notlink", nodes=["/dev/video0"],
            vid_pids={"/dev/video0": ("0bda", "9143")}))
        first = out.splitlines()[0]
        assert "没有软链" not in first and "✓" not in first, first
        assert "不是软链" in first, first

    def test_missing_is_still_missing(self):
        out = self._diag(_MachineRemote(
            link="missing", nodes=["/dev/video0"],
            vid_pids={"/dev/video0": ("0bda", "9143")}))
        first = out.splitlines()[0]
        assert "不存在" in first and "无法判断" not in first, first

    def test_good_symlink_is_still_ok(self):
        """四态改造不能把正常的软链也改坏。"""
        out = self._diag(_MachineRemote(
            link="ok", target="/dev/video0", nodes=["/dev/video0"],
            vid_pids={"/dev/video0": ("0bda", "9143")}))
        first = out.splitlines()[0]
        assert "✓" in first and "/dev/video0" in first, first

    def test_empty_output_is_unreadable_not_ok(self):
        """命令成功但输出为空 —— 旧实现会把它当「✓」的典型路径。"""
        out = self._diag(_MachineRemote(link="empty", nodes=["/dev/video0"],
                                        vid_pids={"/dev/video0": ("0bda", "9143")}))
        first = out.splitlines()[0]
        assert "✓" not in first, first
        assert "无法判断" in first, first

    def test_device_enumeration_failure_is_not_reported_as_none(self):
        """`ls /dev/video*` 失败 ≠ 「一个都没有」。"""
        out = self._diag(_MachineRemote(node_failure=True))
        assert "设备枚举失败" in out, out
        assert "一个都没有" not in out, out


class TestCameraIdentifiedByAttributes:
    """按设备属性识别摄像头，不盲取第一个 `/dev/video*`（P2-1）。

    车上可能同时挂车载摄像头与深度相机；同一个 UVC 相机会暴露
    video0/video1 两路。旧实现 `vids.split()[0]` 把第一个当成摄像头，
    在「video0 是虚拟/另一颗相机」时会把错的 VID:PID 拿去对 udev 规则。
    """

    def _diag(self, remote):
        return "\n".join(_diagnose_no_frames(remote))

    def test_picks_the_node_with_vid_pid(self):
        """video0 无 VID/PID（虚拟设备），video1 才是真相机。"""
        out = self._diag(_MachineRemote(
            nodes=["/dev/video0", "/dev/video1"],
            vid_pids={"/dev/video1": ("0bda", "9143")},
            rules='KERNEL=="video[0-9]*", ATTRS{idVendor}=="0bda", '
                  'ATTRS{idProduct}=="9143", SYMLINK+="tianbot_usb_cam"\n',
        ))
        assert "0bda:9143" in out, out
        assert "/dev/video1" in out, out
        # 虚拟节点不能被当成摄像头报出去
        assert "/dev/video0（" not in out, out
        # 规则已覆盖，不应报「规则里没有」
        assert "规则里没有" not in out, out

    def test_lists_all_candidates_and_says_which_one(self):
        """多个候选时全部列出，并说用了哪个、为什么。"""
        out = self._diag(_MachineRemote(
            nodes=["/dev/video0", "/dev/video2"],
            vid_pids={"/dev/video0": ("1e45", "8020"),   # 车载/深度相机
                      "/dev/video2": ("0bda", "9143")},
            rules='KERNEL=="video*", ATTRS{idVendor}=="0bda", '
                  'ATTRS{idProduct}=="9143", SYMLINK+="tianbot_usb_cam"\n',
        ))
        assert "1e45:8020" in out, out      # 列出了全部候选
        assert "0bda:9143" in out, out
        assert "发现 2 个" in out, out
        # 规则覆盖的那颗被选中（依据是属性，不是编号最小）
        assert "/dev/video2" in out, out
        assert "规则覆盖的是它" in out, out

    def test_symlink_target_wins_over_numbering(self):
        """软链指向的才是推流程序真正打开的设备 —— 优先级最高。"""
        out = self._diag(_MachineRemote(
            link="ok", target="/dev/video4",
            nodes=["/dev/video0", "/dev/video4"],
            vid_pids={"/dev/video0": ("1e45", "8020"),
                      "/dev/video4": ("0bda", "9143")},
        ))
        assert "软链目标指向 /dev/video4" in out, out

    def test_virtual_only_node_is_reported_as_unreadable(self):
        """一个节点都没有 VID/PID → 如实说读不到，而不是报一个假设备。"""
        out = self._diag(_MachineRemote(nodes=["/dev/video0"], vid_pids={}))
        assert "读不到" in out, out
        assert "0bda" not in out, out


class _HardwareRemote:
    """第 6 项的假 remote：device-tree + ttyUSB0 的 VID:PID。"""

    def __init__(self, vid_pid="ID_VENDOR_ID=10c4\nID_MODEL_ID=ea60\n"):
        self.vid_pid = vid_pid

    def run(self, cmd, timeout=30, record=True):
        if "/proc/device-tree/model" in cmd:
            return _Result("D-Robotics X5 MD V1.2\n")
        if "/proc/device-tree/compatible" in cmd:
            return _Result("d-robotics,x5\n")
        if "/proc/device-tree/serial-number" in cmd:
            return _Result("328150681214c98a00d868f80012004\n")
        if "udevadm info" in cmd:
            return _Result(self.vid_pid)
        return _Result("", ok=False)


class TestHardwareComparesFullVidPid:
    """第 6 项要同时比 VID 与 PID，不能只比 vendor（P2-1）。

    旧实现只有 `if usb_vendor != vendor`。CP2102 是 10c4:ea60，而
    CP2105 是 10c4:ea70 / 10c4:ea71 —— VID 相同，拓扑却已经变了，
    旧实现会判一致。
    """

    def _run(self, vid_pid):
        class Ctx:
            pass

        ctx = Ctx()
        ctx.remote = _HardwareRemote(vid_pid)
        ctx.baseline = {"hardware": {
            "required_platform_keywords": ["D-Robotics X5"],
            "vendor_id": "10c4", "model_id": "ea60",
        }}
        return hardware_check.run(ctx)

    def test_matching_vid_and_pid_passes(self):
        res = self._run("ID_VENDOR_ID=10c4\nID_MODEL_ID=ea60\n")
        assert res.status is Status.PASS, res.summary

    def test_vid_matches_pid_differs_is_warn(self):
        """VID 对但 PID 错（同厂另一颗芯片）→ 不能判一致。"""
        res = self._run("ID_VENDOR_ID=10c4\nID_MODEL_ID=ea70\n")
        assert res.status is Status.WARN, res.summary
        assert "ea70" in res.summary, res.summary
        assert "PID" in res.summary, res.summary

    def test_vid_differs_is_warn(self):
        res = self._run("ID_VENDOR_ID=0403\nID_MODEL_ID=6001\n")
        assert res.status is Status.WARN, res.summary
        assert "VID" in res.summary, res.summary

    def test_case_does_not_affect_comparison(self):
        """udev/规则允许大写 HEX，大小写不能造成假告警。"""
        res = self._run("ID_VENDOR_ID=10C4\nID_MODEL_ID=EA60\n")
        assert res.status is Status.PASS, res.summary

    def test_unreadable_vid_pid_is_not_a_mismatch(self):
        """读不到 VID:PID 时不报不一致（与「读到了但不符」是两件事）。"""
        res = self._run("")
        assert res.status is Status.PASS, res.summary
        assert "读取失败" in [m.value for m in res.measurements], res.measurements
