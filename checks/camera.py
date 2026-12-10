"""14. USB 摄像头。"""

from __future__ import annotations

import re
import time

from core.ssh import shquote
from core.verdict import CheckResult, Status, judge_all, judge_range

from ._util import echo_once, measure_hz, parse_float, read_vid_pid


# R28-4：udev 规则里写大写 `ATTRS{idVendor}=="0BDA"` 也是合法的，
# 只匹配小写会误报「规则里没有这个 VID:PID」。加 IGNORECASE 防御。
_RE_VENDOR = re.compile(r'idVendor\}\s*==\s*"([0-9a-f]{4})"', re.IGNORECASE)
_RE_PRODUCT = re.compile(r'idProduct\}\s*==\s*"([0-9a-f]{4})"', re.IGNORECASE)
_RE_VIDEO = re.compile(r"/dev/video(\d+)$")

# 软链状态：前四种是**事实**，最后一种是**不知道**。
# 旧实现只有 MISSING / EXISTS_NOT_LINK / 其它=✓，于是 SSH 掉线（stdout 空）
# 也被归到 else 分支报「✓ 软链存在」（P2-1）。
_LINK_OK = "ok"
_LINK_MISSING = "missing"
_LINK_DANGLING = "dangling"
_LINK_NOTLINK = "notlink"
_LINK_UNREADABLE = "unreadable"

# 软链状态的报告文字。读取失败必须和「不存在」分开 —— 前者要人去看连接，
# 后者要人去建软链，给的排查方向完全相反。
_LINK_TEXT = {
    _LINK_OK: "✓ 软链 {path} → {detail}",
    _LINK_MISSING: "✗ 软链 {path} 不存在 —— 这是最关键的一条",
    _LINK_DANGLING: "✗ 软链 {path} 是悬挂链接（指向 {detail}，该目标不存在）",
    _LINK_NOTLINK: "⚠ {path} 存在但不是软链（应是 video* 的链接）",
    _LINK_UNREADABLE: "？无法判断软链 {path}：{detail}",
}

# 进报告表格的短写法。表格一行放不下上面的整句。
_LINK_SHORT = {
    _LINK_OK: "{detail}",
    _LINK_MISSING: "不存在",
    _LINK_DANGLING: "悬挂（指向 {detail}，目标不存在）",
    _LINK_NOTLINK: "存在但不是软链",
    _LINK_UNREADABLE: "无法判断：{detail}",
}


def _symlink_state(r, link_path: str = "/dev/tianbot_usb_cam"):
    """读一个软链的状态。返回 (状态, 细节文字)。

    状态取自 `_LINK_*`。关键点是**不能把「没读到」当成「存在」**：

    | 状态 | 判定方式 | 报告 |
    | --- | --- | --- |
    | `_LINK_OK` | `-L` 真且 `-e` 真（目标确实存在） | ✓ |
    | `_LINK_DANGLING` | `-L` 真但 `-e` 假 | ✗ 悬挂 |
    | `_LINK_NOTLINK` | `-L` 假但 `-e` 真 | ⚠ 类型不符 |
    | `_LINK_MISSING` | 两者都假 | ✗ 不存在 |
    | `_LINK_UNREADABLE` | 命令失败 / 输出没有可识别的标记 | 无法判断 |

    为什么不能只看 `readlink -f` 的输出是否为空：GNU coreutils 的
    `readlink -f` 只要求「除最后一段之外都存在」。一个指向不存在节点的
    悬挂软链会**原样输出**那个路径，看上去像个正常目标。所以悬挂必须
    用 `-e` 判，而不是靠 `readlink -f` 有没有输出。

    整个判定放进一条命令（一次往返），把结论打成固定标记，
    避免依赖 `if/elif/else` 的最后一个分支兜底 —— 旧实现恰好就是
    让空输出（SSH 失败、悬挂链接）流进了「✓」。
    """
    quoted = shquote(link_path)
    res = r.run(
        f"if [ -L {quoted} ]; then "
        f"if [ -e {quoted} ]; then echo \"TARGET=$(readlink -f {quoted} 2>/dev/null)\"; "
        f"else echo \"DANGLING=$(readlink {quoted} 2>/dev/null)\"; fi; "
        f"elif [ -e {quoted} ]; then echo 'NOTLINK'; "
        "else echo 'MISSING'; fi",
        timeout=15, record=False,
    )
    text = (res.stdout or "").strip()
    if not getattr(res, "ok", False):
        err = (getattr(res, "stderr", "") or "").strip()
        return _LINK_UNREADABLE, f"命令执行失败（{err or 'SSH/远端异常'}）"
    if not text:
        # 命令成功却什么都不输出：远端 shell 或环境异常。
        # 既不能当「存在」，也不能当「不存在」。
        return _LINK_UNREADABLE, "命令成功但没有输出（无法判断）"

    first = text.splitlines()[0].strip()
    if first == "MISSING":
        return _LINK_MISSING, ""
    if first == "NOTLINK":
        return _LINK_NOTLINK, ""
    if first.startswith("TARGET="):
        target = first[len("TARGET="):].strip()
        if not target:
            # `-L`/`-e` 都说目标在，`readlink -f` 却空 —— 解释不了，报读不到。
            return _LINK_UNREADABLE, "readlink -f 没有输出目标路径"
        return _LINK_OK, target
    if first.startswith("DANGLING="):
        return _LINK_DANGLING, first[len("DANGLING="):].strip() or "未知目标"
    return _LINK_UNREADABLE, f"输出无法识别：{first[:40]}"


def _link_line(state: str, link_path: str, detail: str) -> str:
    return _LINK_TEXT[state].format(path=link_path, detail=detail)


def _link_short(state: str, detail: str) -> str:
    return _LINK_SHORT[state].format(detail=detail)


def _video_nodes(r):
    """枚举 /dev/video*。返回 (设备列表, 读不到的原因)。"""
    res = r.run("ls /dev/video* 2>/dev/null", timeout=15, record=False)
    if not getattr(res, "ok", False):
        # 没有匹配时 `ls` 返回 2，但 stdout 也为空；脚本已 2>/dev/null。
        # 走到这里说明命令没执行成（SSH/远端异常），不是「一个都没有」。
        return None, "设备枚举失败（SSH/远端异常）"
    nodes = []
    for line in (res.stdout or "").splitlines():
        name = line.strip()
        if name and _RE_VIDEO.search(name):
            nodes.append(name)
    return nodes, ""


def _usb_cameras(r, nodes):
    """挑出真正的 USB 摄像头。返回 (候选项, 读不到 VID:PID 的节点)。

    候选项是 `[(设备节点, "vid:pid")]`，按设备编号排序。

    为什么不能直接取 `ls /dev/video*` 的第一个（P2-1）：
    同一个 UVC 相机会暴露多个 `/dev/videoN`（采集 + 元数据两路），
    车上也可能同时有车载摄像头与深度相机。前者第一个恰好可用，
    后者就会把另一颗相机的 VID:PID 报上去，拿它去对 udev 规则
    必然得出错误结论。
    识别依据是设备属性而不是位置：只有能读到 `ID_VENDOR_ID` +
    `ID_MODEL_ID` 的节点才按 USB 摄像头计；v4l2loopback 之类的
    虚拟设备没有这两个字段。
    """
    found = []
    unreadable = []
    for node in nodes:
        vid_pid = read_vid_pid(r, node)
        if vid_pid:
            found.append((node, vid_pid.lower()))
        else:
            unreadable.append(node)

    def _order(item):
        match = _RE_VIDEO.search(item[0])
        return int(match.group(1)) if match else 10 ** 6

    found.sort(key=_order)
    return found, unreadable


def _pick_camera(candidates, covered, symlink_target=""):
    """从候选中选一个摄像头。返回 (选中项 或 None, 选择理由)。

    优先级：
      1. 软链目标指向的那个节点 —— 推流程序真正打开的就是它
      2. 唯一被 udev 规则覆盖的候选（规则就是给这颗相机写的）
      3. 编号最小的 —— 并明说是保底选择，让读者知道结论基于猜测
    """
    if not candidates:
        return None, ""
    by_node = {node: (node, vp) for node, vp in candidates}
    target = (symlink_target or "").strip()
    if target in by_node:
        return by_node[target], f"软链目标指向 {target}"

    covered_hits = [c for c in candidates if c[1] in covered]
    if len(covered_hits) == 1:
        return covered_hits[0], "udev 规则覆盖的是它"
    return candidates[0], "按设备编号取最小（多个候选时无法从属性进一步区分）"


def _covered_vid_pids(rules_text: str):
    """从 udev 规则文本里提取所有 VID:PID 组合。

    规则是逐行写的，一行里通常同时有 idVendor 与 idProduct。
    逐行配对，避免把不同行的 vendor/product 交叉组合；
    注释行（以 # 开头）跳过 —— 那是不生效的旧规则。
    """
    out = set()
    for line in (rules_text or "").splitlines():
        if line.lstrip().startswith("#"):
            continue
        v = _RE_VENDOR.search(line)
        p = _RE_PRODUCT.search(line)
        if v and p:
            # 规则里的大小写不影响匹配，统一小写比较
            out.add(f"{v.group(1).lower()}:{p.group(1).lower()}")
    return out


def _diagnose_no_frames(r, link_path: str = "/dev/tianbot_usb_cam"):
    """图像话题无数据时，查清是「设备不在」「软链缺」还是「上游没跑」。

    2026-11-26 实测：一台从 Jetson Nano 改装的车，摄像头是 Realtek
    0bda:9143，而 /etc/udev/rules.d/ 下的摄像头规则只认
    05a3:9230 / 0c45:636b / 0c45:1915 / 32e6:9211，于是软链不创建。
    连锁反应：

        软链缺失 → supervisor.service 的 ExecStartPre 等 30 秒失败
                 → 它管的 ffmpeg-whip 没起来
                 → WHIP 推流无源 → bridge 拉不到流 → 话题无数据

    而原来的 detail 只说「看 /dev/video0 在不在、有没有被独占」——
    这两条当时都是正常的，用户完全无从下手。

    P2-1（2026-12-10）：四件事必须分开说，且**读不到不能报 ✓**：

      - 不存在 / 悬挂（`-L` 真但目标不在）/ 存在但非软链 / 读取失败
      - 摄像头按设备属性（VID:PID）识别，不盲取第一个 `/dev/video*`

    返回诊断文字行（列表），调用方拼进 result.detail。
    """
    lines = []

    # a) 软链本身 —— 四种事实 + 「读不到」单独一条。
    #    旧实现把空输出交给 `else` 分支报「✓ 软链存在」，SSH 掉线和
    #    悬挂链接因此都变成了「正常」。
    state, detail = _symlink_state(r, link_path)
    lines.append(_link_line(state, link_path, detail))

    # b) 实际有哪些 video 设备
    nodes, nodes_err = _video_nodes(r)
    if nodes is None:
        lines.append(f"？video 设备：{nodes_err}")
        nodes = []
    else:
        lines.append(f"  video 设备：{' '.join(nodes) if nodes else '（一个都没有）'}")

    # c) udev 规则里覆盖了哪些 VID:PID
    #    读规则文件原文，在 Python 侧解析 —— 避免把复杂正则塞进 shell
    #    引号里（那样转义层次太多，极易出错）。
    rules = r.run(
        "cat /etc/udev/rules.d/*cam*.rules "
        "/etc/udev/rules.d/*video*.rules 2>/dev/null",
        timeout=20, record=False,
    ).stdout or ""
    covered = _covered_vid_pids(rules)

    # d) 按设备属性识别摄像头（不盲取第一个 /dev/video*）
    candidates, no_vid = _usb_cameras(r, nodes)
    symlink_target = detail if state == _LINK_OK else ""
    chosen, why = _pick_camera(candidates, covered, symlink_target)
    vid_pid = ""
    if len(candidates) > 1:
        listed = "、".join(f"{node}({vp})" for node, vp in candidates)
        lines.append(f"  发现 {len(candidates)} 个带 VID:PID 的 video 节点：{listed}")
    if chosen:
        vid_pid = chosen[1]
        lines.append(f"  实际 VID:PID：{vid_pid}（{chosen[0]}，{why}）")
    elif nodes:
        # 有节点但都读不到 VID:PID：可能是虚拟视频设备，也可能 udevadm 不可用。
        # 后者是真故障，但不归本项判定，所以只如实记录。
        lines.append("  实际 VID:PID：读不到（" + "、".join(no_vid)
                     + " 上都没有 ID_VENDOR_ID/ID_MODEL_ID，"
                       "可能是虚拟视频设备或 udevadm 不可用）")

    if covered:
        lines.append("  udev 规则覆盖：" + "、".join(sorted(covered)[:8]))
    # _covered_vid_pids 已统一小写，比较前也要小写 ——
    # 否则 udevadm 某天输出大写时会误报「规则里没有」（R28-4）。
    if vid_pid and vid_pid not in covered:
        lines.append(
            f"  ✗ 规则里没有 {vid_pid} —— 补一条带 "
            'SYMLINK+="tianbot_usb_cam" 的规则即可，'
            "改完执行 udevadm control --reload-rules && udevadm trigger"
        )

    # e) 如果系统有 supervisor，它可能是推流链的上游
    sup = r.run(
        "systemctl is-active supervisor 2>/dev/null || echo none",
        timeout=15, record=False,
    ).stdout.strip()
    if sup and sup != "none":
        lines.append(f"  supervisor.service：{sup}")
        if sup != "active":
            lines.append(
                "  ✗ supervisor 没起来 —— 它的 ExecStartPre 通常要等摄像头软链，"
                "软链缺失会导致它启动失败，进而让推流程序（ffmpeg 等）全都不跑"
            )
        else:
            progs = r.run("supervisorctl status 2>/dev/null | grep -v RUNNING | head -4",
                          timeout=20, record=False).stdout.strip()
            if progs:
                lines.append("  supervisor 里有未运行的程序：")
                lines.extend(f"    {x.strip()}" for x in progs.splitlines())

    return lines


def run(ctx) -> CheckResult:
    result = CheckResult(number=14, title="USB 摄像头", status=Status.PASS)
    cfg = ctx.baseline.get("camera", {})
    freq = ctx.baseline.get("frequency", {}).get("camera_hz", {})
    r = ctx.remote

    devices = r.run("v4l2-ctl --list-devices 2>&1", timeout=25)
    result.add("设备枚举", devices.stdout.splitlines()[0].strip()
               if devices.stdout.strip() else "未发现设备")

    # 软链指向也要过四态：旧版 `stdout or "不存在"` 在 SSH 失败时
    # 会报「不存在」，用户会去重建一个其实存在的软链。
    link_state, link_detail = _symlink_state(r)
    result.add("软链指向", _link_short(link_state, link_detail))

    topic = ctx.profile.ros.topic("camera")
    hz = measure_hz(ctx, topic, seconds=8)

    # 相机由 webrtc 桥推流，bringup 刚起来时可能还没开始发帧。
    # 实车验证：刚启动时读到 None，等一段时间后稳定 30 Hz。
    # 所以第一次拿不到就重试，不直接判失败。
    if hz is None:
        ctx.say("       相机暂无数据，等待 10 秒后重试…")
        time.sleep(10)
        hz = measure_hz(ctx, topic, seconds=8)

    low = float(freq.get("min", 20.0))
    high = float(freq.get("max", 40.0))
    result.add("频率", f"{hz:.2f}" if hz is not None else "无数据", "Hz",
               expected=f"{low}–{high}",
               note="允许偶发卡顿；首次无数据会等待并重试一次")
    hz_status = judge_range(hz, low, high)

    if hz is None:
        # 根本拿不到帧，不必再去读分辨率等其他字段。
        # 这里要给出**能直接定位**的诊断，而不是泛泛的「查设备在不在」——
        # 实测最常见的成因是 udev 规则不覆盖这个摄像头的 VID:PID，
        # 导致软链缺失、推流链上游起不来（见 _diagnose_no_frames 的说明）。
        result.status = Status.FAIL
        result.summary = f"图像话题无数据（{topic}），重试后仍未收到"
        diag = _diagnose_no_frames(r)
        result.detail = "\n".join(
            ["按顺序自查（下面已经是本机的实际状态）：", ""]
            + [f"  {ln}" for ln in diag]
            + [
                "",
                "推流链路通常是：摄像头 → ffmpeg/推流服务 → bridge → 话题。",
                "软链缺 → supervisor 启动失败 → ffmpeg 没跑 → 话题必然无数据。",
                "逐段确认：ls -l /dev/video0（设备）→ ls -l /dev/tianbot_usb_cam（软链）",
                "         → systemctl status supervisor（推流服务）→ rostopic hz（话题）",
            ]
        )
        return result

    width = parse_float(echo_once(ctx, topic, "width") or "")
    height = parse_float(echo_once(ctx, topic, "height") or "")
    encoding = echo_once(ctx, topic, "encoding") or ""

    exp_w = cfg.get("expected_width", 640)
    exp_h = cfg.get("expected_height", 480)
    exp_enc = cfg.get("expected_encoding", "bgr8")

    result.add("分辨率", f"{int(width) if width else '?'}×{int(height) if height else '?'}",
               expected=f"{exp_w}×{exp_h}")
    result.add("编码", encoding or "?", expected=exp_enc)

    fmt_status = Status.PASS
    if width is None or height is None:
        fmt_status = Status.SKIP
    elif int(width) != exp_w or int(height) != exp_h:
        fmt_status = Status.WARN
    if encoding and encoding != exp_enc:
        fmt_status = Status.WARN

    statuses = [hz_status, fmt_status]
    # 统一收口，避免「子项 SKIP 但初始 PASS 没被覆盖」（审查发现）
    result.status = judge_all(statuses)

    if result.status is Status.FAIL:
        result.summary = "图像参数或频率不合格"
    elif result.status is Status.WARN:
        result.summary = "图像参数与期望不符或频率偏低"
    elif result.status is Status.SKIP:
        missing = []
        if width is None or height is None:
            missing.append("分辨率")
        if not encoding:
            missing.append("编码")
        result.summary = "未取得数据：" + "、".join(missing or ["图像参数"])
    else:
        result.summary = f"{int(width)}×{int(height)} {encoding} @ {hz:.1f} Hz"
    return result
