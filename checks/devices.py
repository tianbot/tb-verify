"""5. 设备节点。

本车期望的节点与常见缺失项都在这里核对。
注意 /dev/tianbot_lidar -> ttyUSB0 是已知的错误软链指向，报告里说明但不修改。
"""

from __future__ import annotations

from core.verdict import CheckResult, Status

from ._util import read_vid_pid


REQUIRED = {
    "/dev/ttyUSB0": "底盘主控（CP2102）",
    "/dev/tianbot_usb_cam": "相机软链",
    "/dev/video0": "摄像头设备",
}

OPTIONAL = {
    "/dev/ttyACM0": "ESP32 工具板（未插属正常）",
    "/dev/tianbot_toolkit": "工具板软链",
    "/dev/tianbot_base": "底盘软链（udev 规则缺陷，本车不期望存在）",
}

SUSPICIOUS = {
    "/dev/tianbot_lidar": (
        "本车雷达走网口（192.168.198.2），不需要串口。"
        "此软链若指向 ttyUSB0（底盘）是错误配置，正是它可能让 oradar 分支抢占底盘串口"
    ),
}


def run(ctx) -> CheckResult:
    result = CheckResult(number=5, title="设备节点", status=Status.PASS)
    r = ctx.remote

    present = set()
    listing = r.run("ls -l /dev/ttyUSB* /dev/ttyACM* /dev/video* 2>&1", timeout=20)
    result.add_command("ls -l /dev/ttyUSB* /dev/ttyACM* /dev/video*")

    for path in list(REQUIRED) + list(OPTIONAL) + list(SUSPICIOUS):
        exists = r.run(f"test -e {path}", timeout=10, record=False).ok
        if exists:
            present.add(path)

    missing_required = []
    for path, desc in REQUIRED.items():
        if path in present:
            result.add(path, "存在", note=desc)
        else:
            missing_required.append(path)
            result.add(path, "缺失", expected="存在", note=desc)

    for path, desc in OPTIONAL.items():
        result.add(path, "存在" if path in present else "缺失", note=desc)

    # 软链指向检查
    warnings = []
    for path, why in SUSPICIOUS.items():
        if path not in present:
            continue
        target = r.run(f"readlink -f {path}", timeout=10, record=False).stdout.strip()
        result.add(path, f"→ {target}" if target else "存在", note="可疑软链")
        if "ttyUSB0" in target:
            warnings.append(path)
            result.add("软链冲突", f"{path} 指向底盘串口", note=why)

    if missing_required:
        result.status = Status.WARN
        result.summary = "缺失关键节点：" + "、".join(missing_required)
        if "/dev/ttyUSB0" in missing_required:
            result.status = Status.FAIL
            result.summary = "底盘串口 /dev/ttyUSB0 缺失，无法继续"

        # 摄像头软链缺失要单独说明「设备在、软链不在」——
        # 2026-11-26 实测：一台改装车的摄像头换成了 Realtek 0bda:9143，
        # 而 udev 规则只认 05a3/0c45/32e6，于是软链不创建。
        # 用户看到「缺失关键节点：/dev/tianbot_usb_cam」会以为摄像头坏了，
        # 但 ls /dev/video0 明明在。这两种情况必须区分开。
        if ("/dev/tianbot_usb_cam" in missing_required
                and "/dev/video0" in present):
            # 与第 14 项共用同一套取法（checks/_util.py:read_vid_pid）。
            # 原来这里用 shell 的 `cut -d= -f2 | paste -d: - -`，
            # 只有 VID 没有 PID 时会输出 `0bda:` —— 末尾多一个冒号看着像完整值（R28-3）。
            vid = read_vid_pid(r, "/dev/video0")
            tip = ("摄像头设备 /dev/video0 **存在**，只是软链 /dev/tianbot_usb_cam "
                   "没有创建 —— 这是 udev 规则没覆盖它的 VID:PID，不是摄像头坏。")
            if vid:
                tip += f"\n实际 VID:PID：{vid}。"
            else:
                tip += ("\n（未能读到 /dev/video0 的 VID:PID；"
                        "可手动执行 `udevadm info -q property -n /dev/video0` 查看）")
            tip += ("\n检查 /etc/udev/rules.d/ 下摄像头规则里的 idVendor/idProduct，"
                    "缺这个组合就补一条带 SYMLINK+=\"tianbot_usb_cam\" 的规则，"
                    "然后 udevadm control --reload-rules && udevadm trigger。"
                    "\n注意：软链缺失会让 supervisor.service 的 ExecStartPre 等不到设备而启动失败，"
                    "进而让 ffmpeg 等推流程序全都不跑 → 图像话题无数据。")
            if "/dev/ttyUSB0" in missing_required:
                # 底盘串口也缺 —— 那才是致命问题，summary 与 status 已被它占用，
                # 不能在这里覆盖。摄像头的情况仅作为附加信息，追加到 detail 末尾。
                result.detail = ((result.detail + "\n\n") if result.detail else "") + tip
            else:
                result.detail = tip
                # 设备本身在，只是软链缺 → 这是配置问题，不影响底盘，保持 WARN
                result.summary = ("缺失关键节点：/dev/tianbot_usb_cam"
                                  "（摄像头设备在，仅软链未创建）")
    elif warnings:
        # 软链重复指向不影响底盘通信，但属于交付前该清理的卫生问题。
        # 如实报 WARN，是否接受由人在报告里逐条确认。
        result.status = Status.WARN
        result.summary = f"{len(warnings)} 个软链指向可疑，建议清理（不影响本次测试）"
    else:
        result.summary = f"必需节点齐全（共检测 {len(REQUIRED) + len(OPTIONAL) + len(SUSPICIOUS)} 项）"

    # 设备清单附在最后，但**不能覆盖已有诊断**。
    # 2026-11-26：原来无条件 `result.detail = listing.stdout`，而 listing 是
    # `ls -l /dev/ttyUSB* /dev/ttyACM* /dev/video*` —— 在正常车上必然有输出，
    # 于是上面刚生成的「摄像头软链缺失」诊断被整段冲掉，
    # 报告里只剩一串 ls 输出，用户仍然无从下手。
    if listing.stdout.strip():
        if result.detail:
            result.detail += "\n\n--- 设备列表 ---\n" + listing.stdout.strip()
        else:
            result.detail = listing.stdout.strip()
    return result
