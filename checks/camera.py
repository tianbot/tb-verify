"""14. USB 摄像头。"""

from __future__ import annotations

import re
import time

from core.verdict import CheckResult, Status, judge_all, judge_range

from ._util import echo_once, measure_hz, parse_float, read_vid_pid


# R28-4：udev 规则里写大写 `ATTRS{idVendor}=="0BDA"` 也是合法的，
# 只匹配小写会误报「规则里没有这个 VID:PID」。加 IGNORECASE 防御。
_RE_VENDOR = re.compile(r'idVendor\}\s*==\s*"([0-9a-f]{4})"', re.IGNORECASE)
_RE_PRODUCT = re.compile(r'idProduct\}\s*==\s*"([0-9a-f]{4})"', re.IGNORECASE)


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

    返回诊断文字行（列表），调用方拼进 result.detail。
    """
    lines = []

    # a) 软链本身
    link = r.run(
        f"if [ -L {link_path} ]; then readlink -f {link_path}; "
        f"elif [ -e {link_path} ]; then echo EXISTS_NOT_LINK; "
        "else echo MISSING; fi",
        timeout=15, record=False,
    ).stdout.strip()
    if link == "MISSING":
        lines.append(f"✗ 软链 {link_path} 不存在 —— 这是最关键的一条")
    elif link == "EXISTS_NOT_LINK":
        lines.append(f"⚠ {link_path} 存在但不是软链（应是 video* 的链接）")
    else:
        lines.append(f"✓ 软链 {link_path} → {link}")

    # b) 实际有哪些 video 设备
    vids = r.run("ls /dev/video* 2>/dev/null | tr '\n' ' '",
                 timeout=15, record=False).stdout.strip()
    lines.append(f"  video 设备：{vids or '（一个都没有）'}")

    # c) 摄像头的真实 VID:PID（决定 udev 规则能不能匹配）
    vid_pid = ""
    if vids:
        first = vids.split()[0]
        # 与第 5 项共用同一套取法（checks/_util.py:read_vid_pid）——
        # 两边各写一套曾在「只有 VID 没有 PID」时行为不一致（R28-3）。
        vid_pid = read_vid_pid(r, first)
        if vid_pid:
            lines.append(f"  实际 VID:PID：{vid_pid}")

    # d) udev 规则里覆盖了哪些 VID:PID
    #    读规则文件原文，在 Python 侧解析 —— 避免把复杂正则塞进 shell
    #    引号里（那样转义层次太多，极易出错）。
    if vid_pid:
        rules = r.run(
            "cat /etc/udev/rules.d/*cam*.rules "
            "/etc/udev/rules.d/*video*.rules 2>/dev/null",
            timeout=20, record=False,
        ).stdout or ""
        covered = _covered_vid_pids(rules)
        if covered:
            lines.append("  udev 规则覆盖：" + "、".join(sorted(covered)[:8]))
        # _covered_vid_pids 已统一小写，比较前也要小写 ——
        # 否则 udevadm 某天输出大写时会误报「规则里没有」（R28-4）。
        if vid_pid.lower() not in covered:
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

    link = r.run("readlink -f /dev/tianbot_usb_cam 2>&1", timeout=15)
    result.add("软链指向", link.stdout.strip() or "不存在")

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
