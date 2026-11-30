#!/usr/bin/env python3
"""协议层采集工具 —— 手动跑一次「看下位机到底在发什么」。

用途
----
不接 GUI，纯命令行验证：把 serial_tap.py 送到车上，用 pty 接管底盘串口，
采一段原始字节，取回本地解析，打印下位机真实在发什么。

这是接进 GUI 流程**之前**的验证步骤。先确认「pty 桥接不影响底盘正常工作、
帧长公式与固件一致、能解出电压」，再谈集成。

用法
----
    python tools/tap_probe.py --host 192.168.128.10 --seconds 120

安全（必读）
------------
- ⚠️ **采集期间车辆必须架空且不得运动。** 桥接是控制链路上的单点：
  本工具退出后，底盘节点已发给 MCU 的运动指令**不会自动撤销**。
  停车靠 MCU 固件的通信超时保护 —— 已于 2026-11-07 两次实测确认
  （实测 0.4~2.1 秒内停住车），但**属固件特性**，换车型/固件需重做实验。
  因此架空仍是硬约束，不因上述结论放宽。
- 全程 try/finally：无论怎么退出，都停 bringup、停 tap
- 同时监视本轮进程退出与**循环停摆**
  （`TAP_STATS` 不再刷新）。请先停止已有的 ROS bringup。
- 只读不写：本工具不发送任何运动指令
- 电压帧上报极稀疏（实车 20 秒仅 3 帧），要稳定观测请用 ≥120 秒

退出码：0 正常，1 参数/连接错误，2 车辆侧失败，3 解析失败
"""
from __future__ import annotations

import argparse
import base64
import json
import math
import os
import re
import sys
import time
from collections import Counter

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core.protocol import BCC_ERROR_LIMIT, analyze_capture  # noqa: E402
from core.profile import load as load_profile              # noqa: E402
from core.remote import source_only                        # noqa: E402
from core.ssh import Remote, SSHError, shquote             # noqa: E402
from core.tap import TapSession                            # noqa: E402

TAP_SCRIPT = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                          "..", "probes", "serial_tap.py")
HEARTBEAT_TIMEOUT = 12.0
CAPTURE_FILES = ("serial_tap.py", "tap.out", "launch.out", "meta.json")


def _last_stats(out: str):
    """从 tap 输出里取最后一行的转发计数。

    返回统计对象；还没出现可解析的 TAP_STATS 时返回 None。

    解析失败的那一行要**跳过继续往前找**，不能直接放弃：输出文件可能
    恰好读到半行（写入中），如果 return None，上层只能 continue，
    则可能掩盖上一条完整的统计。
    """
    for line in reversed(out.splitlines()):
        if not line.startswith("TAP_STATS "):
            continue
        try:
            stats = json.loads(line.split(" ", 1)[1])
        except (ValueError, IndexError):
            continue
        if not isinstance(stats, dict):
            continue
        return stats
    return None


def _last_stats_progress(out: str):
    stats = _last_stats(out)
    if stats is None:
        return None
    return stats.get("to_mcu", 0), stats.get("from_mcu", 0)


def _watchdog(out, now, last_progress, progress_at):
    if any(line.startswith(("TAP_ERROR ", "TAP_EXIT ")) for line in out.splitlines()):
        raise SSHError("桥接报告错误或提前退出")
    stats = _last_stats(out)
    if stats is not None:
        if stats.get("pending_dropped") or stats.get("log_dropped") or stats.get("log_error"):
            raise SSHError("桥接报告字节丢失或录音故障")
        progress = _last_stats_progress(out)
        if progress != last_progress:
            last_progress, progress_at = progress, now
    if now - progress_at >= HEARTBEAT_TIMEOUT:
        raise SSHError("从未收到桥接心跳" if last_progress is None else "桥接转发无进展")
    return last_progress, progress_at


def env_exports(profile, overrides: dict) -> str:
    """把 profile 的 env_overrides 拼成 export 语句，再用 overrides 覆盖。

    工作空间、启动包、环境变量全部从 profile 取 —— 这个工具没有任何
    产品专属字符串，换产品只改 profile。
    """
    merged = dict(getattr(profile.ros, "env_overrides", {}) or {})
    merged.update(overrides)
    parts = [f"export {key}={shquote(str(value))}" for key, value in merged.items()]
    return "; ".join(parts) + "; " if parts else ""


def log(msg: str) -> None:
    print(msg, flush=True)


def parse_ready(out: str) -> str:
    """从 tap 的 stdout 里取 pty 路径。"""
    for line in out.splitlines():
        if line.startswith("TAP_READY "):
            path = line.split(" ", 1)[1].strip()
            if re.fullmatch(r"/dev/pts/[0-9]+", path):
                return path
    return ""


def _start(remote, session, command, output, prefix=""):
    path = shquote(session.path(output))
    result = remote.run(
        f"{session.guard()} || exit 1; {prefix}umask 077; set -C; "
        f": > {path} || exit 1; "
        f"nohup setsid env TB_VERIFY_TAP_SESSION={session.token} {command} "
        f">> {path} 2>&1 < /dev/null & echo $!",
        timeout=8, record=False,
    )
    pid = result.stdout.strip()
    if not result.ok or not re.fullmatch(r"[1-9][0-9]+", pid):
        raise SSHError(f"远端进程启动失败（退出码 {result.exit_code}）")
    return pid


def _owned(session, pid):
    return (f"test -r /proc/{pid}/environ && "
            f"grep -zFxq -- TB_VERIFY_TAP_SESSION={session.token} /proc/{pid}/environ")


def _alive(remote, session, pid):
    result = remote.run(
        f"if {_owned(session, pid)}; then echo owned; else echo gone; fi",
        timeout=5, record=False,
    )
    if not result.ok:
        raise SSHError(f"无法核对远端进程（退出码 {result.exit_code}）")
    return result.stdout.strip() == "owned"


def _signal(remote, session, pid, signal):
    return remote.run(
        f"if {_owned(session, pid)}; then kill -{signal} -- -{pid}; fi",
        timeout=5, record=False,
    ).ok


def _read_output(remote, session):
    result = remote.run(f"tail -n 20 -- {shquote(session.path('tap.out'))}",
                        timeout=5, record=False)
    if not result.ok:
        raise SSHError(f"读取桥接状态失败（退出码 {result.exit_code}）")
    return result.stdout


def _finish(remote, session, launch_pid, tap_pid):
    tap_ok = not tap_pid or _signal(remote, session, tap_pid, "TERM")
    launch_ok = not launch_pid or _signal(remote, session, launch_pid, "INT")
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        launch_alive = bool(launch_pid and _alive(remote, session, launch_pid))
        tap_alive = bool(tap_pid and _alive(remote, session, tap_pid))
        if not (launch_alive or tap_alive):
            return launch_ok and tap_ok
        time.sleep(0.2)
    for pid in (launch_pid, tap_pid):
        if pid:
            _signal(remote, session, pid, "KILL")
    return False


def main() -> int:
    ap = argparse.ArgumentParser(
        description="协议层采集与解析",
        epilog="⚠ 采集期间车辆必须架空且不得运动。桥接退出后，底盘节点"
               "已发出的运动指令不会自动撤销；停车靠 MCU 通信超时保护"
               "（已实测确认 0.4~2.1 秒，但属固件特性）。",
    )
    ap.add_argument("--host", default="192.168.128.10")
    ap.add_argument("--user", default="sunrise")
    ap.add_argument("--password", default="sunrise")
    ap.add_argument("--seconds", type=float, default=20.0,
                    help="采集时长。电压帧上报极稀疏，建议 ≥120 秒。")
    ap.add_argument("--profile", default=None,
                    help="产品 id，缺省用默认产品")
    ap.add_argument("--port", default=None,
                    help="真实串口，缺省从 profile 的 *_BASE_PORT 取")
    ap.add_argument("--baud", type=int, default=None,
                    help="波特率，缺省从 profile 的 *_BASE_BAUDRATE 取")
    ap.add_argument("--keep-raw", action="store_true",
                    help="把原始日志存到本地，便于事后复查")
    args = ap.parse_args()
    if not math.isfinite(args.seconds) or args.seconds <= 0:
        ap.error("--seconds must be positive and finite")

    profile = load_profile(args.profile)
    # 日志目录从 profile 取，与 checks/protocol.py 用同一个来源。
    # 两边各写一份硬编码迟早会分叉。
    tap_dir = profile.ros.tap.log_dir
    overrides = getattr(profile.ros, "env_overrides", {}) or {}

    # 串口与波特率未显式指定时，从同一个 env_overrides 取，
    # 避免工具里再写一份设备名 / 波特率。
    if args.port is None:
        port_var = profile.ros.tap.port_env or next(
            (key for key in overrides if key.endswith("_BASE_PORT")), "")
        args.port = overrides.get(port_var, "/dev/ttyUSB0")
    if args.baud is None:
        baud_var = profile.ros.tap.baudrate_env or next(
            (key for key in overrides if key.endswith("_BASE_BAUDRATE")), "")
        args.baud = int(overrides.get(baud_var, 115200))

    with open(TAP_SCRIPT, "r", encoding="utf-8") as fh:
        tap_source = fh.read()

    # 运行时也必须提醒一次 —— help 里的文字安装完就没人看了。
    log("⚠  安全约束：采集期间车辆必须架空且不得运动。")
    log("   桥接退出后，底盘节点已发出的运动指令不会自动撤销；")
    log("   停车靠 MCU 通信超时保护（已实测确认 0.4~2.1 秒，属固件特性）。")

    remote = Remote(args.host, args.user, args.password)
    session = launch_pid = tap_pid = None
    connected = False
    cleanup_ok = True
    try:
        remote.connect()
        connected = True
        log(f"[1/6] 已连接 {args.host}")

        master = remote.run("ss -H -ltn 'sport = :11311'", timeout=5, record=False)
        if not master.ok or master.stdout.strip():
            raise SSHError("无法确认 11311 端口空闲，请先停止已有 ROS bringup")
        session = TapSession.create(remote, tap_dir)
        script = shquote(session.path("serial_tap.py"))
        encoded = shquote(base64.b64encode(tap_source.encode()).decode())
        upload = remote.run(
            f"{session.guard()} && (umask 077; set -C; "
            f"printf %s {encoded} | base64 -d > {script})", record=False,
        )
        if not upload.ok:
            raise SSHError(f"上传桥接失败（退出码 {upload.exit_code}）")
        tap_pid = _start(
            remote, session,
            f"python3 {script} --port {shquote(args.port)} --baud {args.baud} "
            f"--out {shquote(session.directory)} --max-log-mb {profile.ros.tap.max_log_mb}",
            "tap.out",
        )
        log("[2/6] 桥接已启动，等待 pty 就绪…")

        deadline = time.monotonic() + 15
        pty_path = ""
        while time.monotonic() < deadline:
            out = _read_output(remote, session)
            _watchdog(out, 0, None, 0)
            pty_path = parse_ready(out)
            if pty_path:
                break
            if out and not _alive(remote, session, tap_pid):
                raise SSHError(f"桥接提前退出：{out}")
            time.sleep(0.5)

        if not pty_path:
            raise SSHError("15 秒内没等到 TAP_READY")
        log(f"[3/6] pty 就绪：{pty_path}")

        # --- 用 pty 启 bringup ---
        # source 前缀与启动包名都来自 profile，工具里不写死产品信息
        port_env = profile.ros.tap.port_env or next(
            (key for key in overrides if key.endswith("_BASE_PORT")), "")
        if not port_env:
            raise SSHError("产品配置未声明底盘串口环境变量")
        launch_pid = _start(
            remote, session,
            f"roslaunch {shquote(profile.ros.launch_package)} {shquote(profile.ros.launch_file)}",
            "launch.out",
            prefix=(source_only(profile) + env_exports(profile, {port_env: pty_path})
                    + f"unset {profile.ros.tap.dir_env}; "),
        )
        log(f"[4/6] bringup 已用 {pty_path} 启动，采集 {args.seconds:.0f} 秒…")

        progress_at = time.monotonic()
        end = progress_at + args.seconds
        last_progress = None
        while True:
            time.sleep(1)
            if not _alive(remote, session, tap_pid) or not _alive(remote, session, launch_pid):
                raise SSHError("本轮桥接或 bringup 进程已退出")
            out = _read_output(remote, session)
            now = time.monotonic()
            last_progress, progress_at = _watchdog(out, now, last_progress, progress_at)
            if now >= end and last_progress is not None:
                break
        log("[5/6] 采集完成")

        if not _finish(remote, session, launch_pid, tap_pid):
            raise SSHError("未确认本轮进程已正常关闭")
        tap_pid = launch_pid = None
        out = _read_output(remote, session)
        if "TAP_EXIT 0" not in out.splitlines() or any(
                line.startswith("TAP_ERROR ") for line in out.splitlines()):
            raise SSHError(f"桥接未正常退出：{out}")
        down, down_state = session.fetch(remote, "from_mcu.raw", 8_000_000)
        up, up_state = session.fetch(remote, "to_mcu.raw", 8_000_000)
        if "error" in (down_state, up_state):
            raise SSHError(f"取回录音失败（下行 {down_state}，上行 {up_state}）")
    except SSHError as exc:
        log(f"[!] SSH 错误：{exc}")
        return 2 if connected else 1
    finally:
        try:
            if session:
                if _finish(remote, session, launch_pid, tap_pid):
                    if not session.cleanup(remote, *CAPTURE_FILES):
                        cleanup_ok = False
                        log("[!] 本轮采集目录未能完整清理")
                else:
                    cleanup_ok = False
                    log("[!] 未确认本轮进程停止，保留采集目录")
        except Exception as exc:
            cleanup_ok = False
            log(f"[!] 本轮清理失败：{exc}")
        finally:
            remote.close()

    if not cleanup_ok:
        return 2

    log("[6/6] 解析")
    log(f"  下行（下位机→上位机）{len(down)} 字节")
    log(f"  上行（上位机→下位机）{len(up)} 字节")

    if args.keep_raw:
        for name, data in (("from_mcu.raw", down), ("to_mcu.raw", up)):
            path = os.path.join(os.getcwd(), name)
            try:
                with open(path, "xb") as fh:
                    fh.write(data)
            except OSError as exc:
                log(f"[!] 无法保存 {path}：{exc}")
                return 1
            log(f"  已保存 {path}")

    down_stats, down_frames = analyze_capture(down, upstream=False)
    up_stats, up_frames = analyze_capture(up, upstream=True)
    healthy = True
    for label, stats, frames in (("下行", down_stats, down_frames),
                                 ("上行", up_stats, up_frames)):
        ratio = stats.bcc_errors / stats.frames if stats.frames else 0
        healthy = healthy and bool(frames) and ratio <= BCC_ERROR_LIMIT
        log(f"\n{label}有效帧 {len(frames)}，候选 {stats.frames}，bcc 错 {stats.bcc_errors}"
            f"（{ratio:.2%}），未知类型 {stats.unknown_types}，长度错误 {stats.length_errors}，"
            f"截断 {stats.truncated_frames}，丢弃字节 {stats.dropped_bytes}")
        for name, count in sorted(Counter(frame.name for frame in frames).items()):
            log(f"    {name:<22} {count}")

    # 电压专项判断
    volts = [value for value in (frame.voltage() for frame in down_frames)
             if value is not None and 0 < value < 30]
    if volts:
        log(f"\n电压：收到 {len(volts)} 个样本，"
            f"范围 {min(volts):.2f} ~ {max(volts):.2f} V")
    else:
        sent = any(frame.name == "Voltage_RESPONSE" for frame in up_frames)
        log(f"\n电压：本轮无有效样本。观察到上位机查询：{'是' if sent else '否'}")

    return 0 if healthy else 3


if __name__ == "__main__":
    sys.exit(main())
