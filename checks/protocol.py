"""12. 通讯链路（协议层）。

这一项与其它所有检测项的根本区别：**它不读 ROS，读串口原始字节**。

存在的理由
----------
其余检测项全部依赖 ROS 话题。话题没数据时，报告只能说「没收到」，
无法区分四种成因：

    a) 下位机压根没发       → 硬件/固件问题
    b) 下位机发了但 ROS 丢了 → 驱动/节点问题
    c) 发了也收到了但解析错   → 软件问题
    d) 上位机从没请求过       → 协议使用问题

电压项长期属于 d) 的误判：源码里 `buildCmd` 只有 5 个调用点，没有一处
发起 `PACK_TYPE_Voltage_RESPONSE` 查询，于是推断「话题 advertise 了但
永不发布」。2026-11-06 实车采集推翻了后半句：下行 20 秒收到 3 帧
`Voltage_RESPONSE`（11.68~11.71 V），上行却没有任何电压查询 ——
说明下位机会**主动低频上报**，只是间隔极不规律。ROS 层短窗口订阅
抓不到，属于「发得太稀」，不是「从不发」。这类区分只有协议层能给出。

数据来源
--------
两种方式，产物格式**完全一致**（两路纯原始字节流），解析端不区分：

- **首选：车端内嵌录音**（`docs/patches/`）。在底盘节点自己的收发路径上
  顺手写一份，通讯路径不变；录音模块挂掉只丢录音。需装车端补丁并重编
  `tianbot_core`。
- **备选：串口桥接**（`probes/serial_tap.py`）。不需改车端源码，代价是
  桥接成为控制链路单点：它挂掉链路就断，两边都不会立刻发现。

两者都把两个方向的原始字节分别落到 `to_mcu.raw` / `from_mcu.raw`。
本项把日志取回本地，用 `core/protocol.py` 离线解析。

未启用采集时本项判 SKIP，不判 FAIL —— 采集是可选增强，
不能因为没开就把车判成不可交付。
"""

from __future__ import annotations

from collections import Counter

from core.protocol import BCC_ERROR_LIMIT, analyze_capture
from core.profile import TapConfig
from core.verdict import CheckResult, Status

# 每方向最多回传这么多字节用于统计。2 MB 约 18 万帧，
# 足够算出稳定的错误率，又不会让 SSH 传输卡住。
MAX_FETCH_BYTES = 2 * 1024 * 1024

# 车端录音的开关环境变量名。
# 这里是**唯一权威定义**：SKIP 文案与测试都引用它，不各自硬编码字符串。
# 用 TIANBOT_ 前缀而非 TIANRACER_：tianbot_core 服务多种车型，
# 录音是通用能力（见 docs/patches/README.md）。
TAP_ENV_VAR = "TIANBOT_TAP_DIR"

# 补丁所在目录，以及它们在 README 里的编号顺序。
# 文案不写具体文件名 —— 以前硬编码 `tianracer_core-serial-tap.patch`，
# 补丁改成 `tianbot_core-01/02` 后文案没跟上，用户照做会 patch 找不到文件
# （Round 13 审查 R13-1）。现在只说「按编号顺序」，
# 具体文件由 tests/test_check_protocol.py 断言与目录一致。
TAP_PATCH_DIR = "docs/patches"


def _tap_config(ctx) -> TapConfig:
    """取本产品的 tap 配置。拿不到就当成未启用。

    不抛异常：第 12 项是可选项，不能因为配置缺失把整个检测拖垮。
    但也不能猜 —— 拿到 None 一律视为未启用，宁可 SKIP 也不能伪 PASS。
    """
    profile = getattr(ctx, "profile", None)
    ros = getattr(profile, "ros", None) if profile is not None else None
    tap = getattr(ros, "tap", None) if ros is not None else None
    return tap if isinstance(tap, TapConfig) else TapConfig()


def _type_breakdown(frames) -> str:
    """把类型计数拼成一行短文本。

    不要直接把 dict 塞进 note —— 报告表格里会变成一整行大括号，
    而 note 是要在窄列里显示的。
    """
    items = Counter(frame.name for frame in frames).most_common()
    text = "、".join(f"{name}×{count}" for name, count in items)
    return text if len(text) <= 80 else text[:77] + "…"


def run(ctx) -> CheckResult:
    result = CheckResult(number=12, title="通讯链路（协议层）", status=Status.PASS)

    tap_cfg = _tap_config(ctx)
    if not tap_cfg.enabled:
        result.status = Status.SKIP
        result.summary = "本产品未启用底层采集，本项跳过"
        result.detail = (
            "未启用底层采集（本项为可选增强）。\n"
            # 不能写死「当前为 false」：若配置读取失败，_tap_config() 会退回
            # 默认 TapConfig()，而用户确实在 profile 里写了 true。
            # 报「本次读到 X」把两种情形区分开（2026-11-10 Round 14 审查）。
            f"开关：profile.yaml 的 `ros.tap.enabled`，本次读到 {tap_cfg.enabled}。\n"
            "若你确认配置里写的是 true，则说明配置没读到，"
            "需检查产品 id 与 profile.yaml 路径。\n\n"
            "开启方式（首选）：车端内嵌录音。\n"
            f"  1. 先装车端补丁：{TAP_PATCH_DIR}/ 下按编号顺序（01 → 02），\n"
            "     用 patch -p1，装在 tianbot_core 包（底盘串口 I/O 在那里，\n"
            "     不在 tianracer_core），然后只重编该包。\n"
            "  2. 把 `ros.tap.enabled` 改为 true，由自动启动流程分配采集目录。\n"
            "01 是修 raw 模式的位操作（改写 config() 里三处，等价替换），\n"
            "02 是录音本体（纯新增）。回退都是 git checkout 那两个文件再重编。\n"
            "录音在底盘节点收发路径上顺手写一份，通信路径不变，\n"
            f"录音坏了也不影响控制。不设 `{TAP_ENV_VAR}` 则完全不写文件。\n\n"
            "备选：串口桥接（probes/serial_tap.py）。不用改车端源码，\n"
            "但桥接是控制链路单点故障，采集期间必须架空。\n\n"
            "未启用时其它检测项照常工作，判定不受影响。"
        )
        return result

    session = getattr(ctx, "tap_session", None)
    if session is None:
        result.status = Status.SKIP if not getattr(ctx, "owns_bringup", True) else Status.FAIL
        result.summary = "本轮没有经过验证的串口采集会话，无法判定链路"
        return result
    tap_dir = session.directory
    to_mcu, up_state = session.fetch(ctx.remote, "to_mcu.raw", MAX_FETCH_BYTES)
    from_mcu, down_state = session.fetch(ctx.remote, "from_mcu.raw", MAX_FETCH_BYTES)

    # 传输故障不能当成「未启用」—— 那会把一次采集失败藏成 SKIP。
    if "error" in (up_state, down_state):
        result.status = Status.FAIL
        result.summary = "已采集但取回失败，无法判定链路"
        result.detail = (
            f"日志状态：上行 {up_state}、下行 {down_state}。\n"
            "会话归属验证、文件检查或 SSH 取回失败。\n"
            "这是传输层问题，不代表协议链路异常，需重新采集。"
        )
        return result

    if not to_mcu and not from_mcu:
        result.status = Status.SKIP
        result.summary = "已启用采集但车上没有数据，本项跳过"
        result.detail = (
            f"开关已开（ros.tap.enabled=true），但 {tap_dir} 下没有可用日志。\n"
            "可能原因：采集未启动、启动后立即失败，或本次未跑桥接。\n"
            "未取得数据不能计为通过，需要重新采集后再判定。"
        )
        return result

    result.add("上行字节", str(len(to_mcu)), "B", note="上位机→下位机")
    result.add("下行字节", str(len(from_mcu)), "B", note="下位机→上位机")

    # ---- 下行（下位机回传）是判断链路是否活着的关键 ----
    down_stats, down_frames = analyze_capture(from_mcu, upstream=False)
    up_stats, up_frames = analyze_capture(to_mcu, upstream=True)
    errors = []
    for label, stats, frames in (("下行", down_stats, down_frames),
                                 ("上行", up_stats, up_frames)):
        ratio = stats.bcc_errors / stats.frames if stats.frames else 0.0
        result.add(f"{label}有效帧数", str(len(frames)), note=_type_breakdown(frames))
        result.add(f"{label} bcc 错误", str(stats.bcc_errors),
                   note=f"{ratio:.2%}，候选 {stats.frames}，未知类型 {stats.unknown_types}，"
                        f"长度错误 {stats.length_errors}，截断 {stats.truncated_frames}，"
                        f"丢弃字节 {stats.dropped_bytes}")
        if ratio > BCC_ERROR_LIMIT:
            errors.append(f"{label} bcc 校验错误率 {ratio:.2%}，超过 {BCC_ERROR_LIMIT:.0%}")

    # ---- 电压帧专项 ----
    # 2026-11-06 实车确认：下位机会主动低频上报 Voltage_RESPONSE，
    # 上行并没有对应的查询帧。所以「上行没有查询」不能推出
    # 「不会有回传」—— 短窗口内没收到，只能说明采得太短。
    volt_frames = [f for f in down_frames if f.name == "Voltage_RESPONSE"]
    volts = [v for v in (f.voltage() for f in volt_frames)
             if v is not None and 0 < v < 30]
    if volts:
        result.add("电压回传", f"{min(volts):.2f}~{max(volts):.2f}", "V",
                   note=f"{len(volts)} 帧，下位机主动上报、间隔不规律")
    elif any(frame.name == "Voltage_RESPONSE" for frame in up_frames):
        result.add("电压诊断", "已发查询但本窗口内无回传",
                   note="加长采集窗口，或检查下位机固件")
    else:
        result.add("电压诊断", "本窗口内未捕到电压帧",
                   note="实测下位机会主动低频上报；窗口太短会漏采，不等于不回传")

    if errors or not down_frames or not up_frames:
        result.status = Status.FAIL
        direction = ("仅下行有有效帧" if down_frames else
                     "仅上行有有效帧" if up_frames else "双向均无有效帧")
        result.summary = "；".join(errors) if errors else direction
        return result

    result.summary = f"链路正常，上行 {len(up_frames)} 帧，下行 {len(down_frames)} 帧"
    return result
