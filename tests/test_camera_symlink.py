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
from core.verdict import Status  # noqa: E402


class _Result:
    def __init__(self, stdout="", ok=True):
        self.stdout = stdout
        self.stderr = ""
        self.ok = ok


class _Remote:
    """按命令子串返回预设输出的假 remote。"""

    def __init__(self, table):
        self.table = table

    def run(self, cmd, timeout=30, record=True):
        for needle, out in self.table:
            if needle in cmd:
                return _Result(out)
        return _Result("", ok=False)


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

    def test_reports_missing_symlink_with_present_device(self):
        """核心场景：video0 在、软链缺、规则不覆盖 0bda:9143。"""
        out = self._diag([
            ("-L /dev/tianbot_usb_cam", "MISSING\n"),
            ("ls /dev/video*", "/dev/video0 /dev/video1 \n"),
            # needle 必须是命令里**真的出现**的子串。
            # 实现发的是 `udevadm info ... | grep -E '^ID_(VENDOR_ID|MODEL_ID)='`，
            # 里面没有字面量 "ID_VENDOR_ID"（R28-1：就是这一条让测试红了）。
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
            ("-L /dev/tianbot_usb_cam", "MISSING\n"),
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
            ("-L /dev/tianbot_usb_cam", "MISSING\n"),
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
            ("-L /dev/tianbot_usb_cam", "/dev/video0\n"),
            ("ls /dev/video*", "/dev/video0 \n"),
            ("udevadm info", "ID_VENDOR_ID=0bda\nID_MODEL_ID=9143\n"),
            ("cat /etc/udev/rules.d", ""),
            ("is-active supervisor", "active\n"),
        ])
        assert "/dev/video0" in out and "不存在" not in out.split("\n")[0]

    def test_no_video_devices_at_all(self):
        out = self._diag([
            ("-L /dev/tianbot_usb_cam", "MISSING\n"),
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
