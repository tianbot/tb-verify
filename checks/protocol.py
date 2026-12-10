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

判定规则（2026-12-10 审查 P1-2）
--------------------------------
这一项曾经把「收到过字节」等同于「链路正常」，于是：

  - 1 个 bcc 错帧就能当唯一的电压样本，报出一个不该采信的电压并判 PASS；
  - 上行完全缺失（或全坏）也能判 PASS；
  - 一整个窗口全是未知类型也能判「链路正常」。

现在把**有效样本**与**诊断统计**彻底分开：

  - 有效样本 = `bcc_ok=True` 的帧（`ParseStats.by_type_ok` / `bcc_ok`）。
    电压等任何数值只能取自有效样本；
  - bcc 错帧、长度错误、EOF 残帧只进统计（计数、类型分布），
    用于解释「为什么没拿到样本」，不参与任何判定；
  - 方向状态分四档：**双向**（下行+上行都有有效帧）、**仅下行**、
    **仅上行**、**无有效数据**。只有「双向」才可能判 PASS；
  - 上行 bcc 错误率过高要降级 —— 下行完好不能掩盖上行噪声；
  - 下行有效帧全是 `UNKNOWN_*` 时不能支撑「链路正常」。

未启用采集时本项判 SKIP，不判 FAIL —— 采集是可选增强，
不能因为没开就把车判成不可交付。

取回路径（2026-12-10 审查 P1-3）
--------------------------------
取回曾经是 `head -c N <file> 2>/dev/null | base64 -w0`：

  - 退出码是**管道末段**（base64）的，`head` 失败（文件不存在、权限不足）
    被掩成成功 —— 于是「采集没产出」被读成「取到了空数据」；
  - `2>/dev/null` 把 `head` 的错误信息一并吞掉，报告里只剩一个空字符串；
  - `base64.b64decode` 非严格：非法字符被静默忽略，**截断的数据也能解出
    半截字节**，随后的协议解析报「帧不完整」—— 把取回失败伪装成固件问题；
  - 空输出直接当 `b""`，分不清「文件是空的」与「读取失败」。

现在改成：临时文件 + 显式 `RC=` 尾行（rc 取自 `head`，不取 `base64`），
严格解码，四态分开（`ok` / `empty` / `missing` / `error`），
并把这批文档的**会话归属**一起写进结果：读的必须是本轮的
`<log_dir>/session-<token>`，目录对不上就判「归属不明」而不是硬读。
"""

from __future__ import annotations

import base64
import re
from typing import NamedTuple

from core.protocol import FrameParser, ParseStats, pack_type_name
from core.profile import TapConfig
from core.ssh import shquote
from core.verdict import CheckResult, Status

# 每方向最多回传这么多字节用于统计。2 MB 约 18 万帧，
# 足够算出稳定的错误率，又不会让 SSH 传输卡住。
MAX_FETCH_BYTES = 2 * 1024 * 1024

# bcc 错帧占比超过这个值就判线路有问题。
# 正常串口应该是 0；给 1% 容忍偶发噪声。
BCC_ERROR_LIMIT = 0.01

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


class Fetched(NamedTuple):
    """一次取数的结果：数据 + 四态 + 人能看的原因。

    `state` 只有四种，且**必须**分开：

      - ``ok``      取到数据，严格解码成功，且字节数与远端一致
      - ``empty``   文件确定存在、`head` 退出码 0，但 0 字节
      - ``missing`` `head` 报文件不存在 —— 采集没产出
      - ``error``   其它失败（SSH 超时、权限、base64 非法或截断……）

    `missing` 与 `empty` 不能合并：前者是「采集没产出」（查启动、查补丁），
    后者是「产出了空文件」（查写入、查端口）。把两者当成同一件事，
    现场就会朝错误的方向排查。
    """

    data: bytes
    state: str
    reason: str


# 取数脚本尾部固定回传这一行：
# `RC=<head 退出码> B64=<base64 退出码> N=<临时文件字节数> WHY=<原因>`。
# 与 `checks/source.py:_full_shas` 的做法一致 —— 脚本自己把退出码写成
# 数据的一部分，不依赖 `exec_command` 的退出码（那个只反映最后一条命令）。
#
# `N=` 不是冗余：`validate=True` 只拦非法字符与错误 padding，
# **拦不住按 4 字符量子截断的 base64**（64 字符砍成 60 仍「合法」，
# 静默解出 45/48 字节）。所以还要拿远端实际字节数对一遍长度。
_TRAILER = re.compile(
    r"RC=(-?\d+) B64=(-?\d+) N=(-?\d+) WHY=([a-z_]+)"
)


def fetch_command(path: str, limit: int = MAX_FETCH_BYTES) -> str:
    """生成取数脚本。

    为什么不用 `head -c N <file> | base64 -w0`：管道退出码是**末段**的，
    `head` 失败会被 `base64` 的成功掩掉，而 `base64` 读空输入照样退出 0。

    为什么用临时文件而不是 `${PIPESTATUS[0]}`：远端 `Remote.run` 目前
    走 `bash -c`，但换个 shell（sh/dash）时 `PIPESTATUS` 是空数组，
    `RC=` 会回传空值 —— 那正是「静默成功」的另一种形态。临时文件不依赖
    任何 bash 扩展，rc 在 `head` 之后**立刻**捕获，语义不含糊。

    `2>/dev/null` 仍保留（stderr 不能混进 base64 流），但错误不再被丢掉：
    失败后立刻用 `[ -e ]` 区分「不存在」与「存在但读不出来」，写进 WHY。

    尾部同时回传临时文件的字节数（N=），Python 侧拿它校验解码长度。
    只靠 `validate=True` 不够：base64 按 4 字符量子截断后仍然“合法”，
    会静默解出半截字节，而协议解析随后报「帧不完整」。

    path 来自 profile 的 log_dir，只校验过「绝对路径」，**未禁空格** ——
    一律 `shquote`，否则带空格的路径会被 shell 拆成多个参数。
    """
    quoted = shquote(path)
    return (
        "_tt_tmp=$(mktemp 2>/dev/null)\n"
        "if [ -z \"$_tt_tmp\" ]; then printf '\\n'; "
        "echo 'RC=255 B64=255 N=-1 WHY=no_tmp'; exit 0; fi\n"
        f"head -c {int(limit)} {quoted} > \"$_tt_tmp\" 2>/dev/null\n"
        "_tt_rc=$?\n"
        "if [ \"$_tt_rc\" -eq 0 ]; then _tt_why=ok; "
        f"elif [ -e {quoted} ]; then _tt_why=eacces; else _tt_why=absent; fi\n"
        "_tt_n=$(wc -c < \"$_tt_tmp\" 2>/dev/null | tr -d '[:space:]')\n"
        "case \"$_tt_n\" in ''|*[!0-9]*) _tt_n=-1;; esac\n"
        "base64 -w0 \"$_tt_tmp\" 2>/dev/null\n"
        "_tt_brc=$?\n"
        "rm -f \"$_tt_tmp\"\n"
        # base64 -w0 不补换行，必须自己补一个，否则 RC 行会粘在数据尾巴上。
        "printf '\\n'\n"
        "echo \"RC=$_tt_rc B64=$_tt_brc N=$_tt_n WHY=$_tt_why\"\n"
    )


def _remote_ok(res) -> bool:
    """远端命令本身是否跑完。替身可能只有 ok，没有 exit_code。"""
    code = getattr(res, "exit_code", None)
    if isinstance(code, int):
        return code == 0
    return bool(getattr(res, "ok", True))


def _parse_trailer(raw: str):
    """拆出 (rc, b64_rc, nbytes, why) 与 base64 正文。拿不到尾行就返回 (None, "")。"""
    lines = (raw or "").splitlines()
    while lines and not lines[-1].strip():
        lines.pop()
    if not lines:
        return None, ""
    match = _TRAILER.fullmatch(lines[-1].strip())
    if not match:
        return None, ""
    return (
        (int(match.group(1)), int(match.group(2)), int(match.group(3)),
         match.group(4)),
        "".join(lines[:-1]),
    )


def fetch_raw(remote, path: str, limit: int = MAX_FETCH_BYTES,
              timeout: int = 60) -> Fetched:
    """把车上的二进制日志取回本地（四态 + 严格解码 + 长度核对）。

    走 base64 而不是直接 cat —— exec_command 的 stdout 是文本管道，
    原始二进制会被解码器改坏（0x0D/0x0A 翻译、编码替换）。

    这是**唯一**一处取回实现：`checks/protocol.py` 与 `tools/tap_probe.py`
    都走这里。两边各写一份的话，迟早一边修了另一边没修 ——
    而这个工具正是用来「先手动确认再集成」的，判定口径必须完全一致。

    为什么需要两层校验：

      - 严格解码（`validate=True`）：拦非法字符与错误 padding。
        非严格模式下这些会被静默忽略。
      - 字节数核对：`validate=True` **拦不住按 4 字符量子截断的 base64**。
        实测 48 字节编成 64 字符，砍掉末尾 4 个后严格解码仍解出 45 字节。
        不核对就会把 3 字节的丢失静默成「帧不完整」。
    """
    try:
        res = remote.run(fetch_command(path, limit), timeout=timeout,
                         record=False)
    except Exception as exc:                  # SSH 断、连接未建立、超时抛异常
        return Fetched(b"", "error", f"远端命令没跑成：{exc}")

    if not _remote_ok(res):
        code = getattr(res, "exit_code", "?")
        return Fetched(b"", "error", f"远端退出码 {code}，命令未正常结束")

    parsed, body = _parse_trailer(getattr(res, "stdout", "") or "")
    if parsed is None:
        # 脚本最后一行固定是 `echo "RC=..."`。没有它说明远端执行没走完，
        # 哪怕前面已经拿到半截 base64 也不能当成功。
        return Fetched(b"", "error", "没有回传 RC 行（远端执行中断）")

    rc, b64_rc, nbytes, why = parsed
    if why == "no_tmp":
        return Fetched(b"", "error", "远端建不了临时文件（mktemp 失败）")
    if why == "absent":
        return Fetched(b"", "missing", f"文件不存在（head 退出码 {rc}）")
    if rc != 0:
        return Fetched(b"", "error",
                       f"head 退出码 {rc}：文件存在但读不出来")
    if b64_rc != 0:
        return Fetched(b"", "error", f"base64 退出码 {b64_rc}，内容不可信")

    text = "".join(body.split())
    if not text:
        if nbytes > 0:
            # 远端说有 N 字节，却一个 base64 字符都没回传 —— 传输层把正文丢了。
            return Fetched(b"", "error",
                           f"远端称 {nbytes} 字节，但 base64 正文为空")
        return Fetched(b"", "empty", "文件存在、head 成功，但 0 字节")
    try:
        data = base64.b64decode(text, validate=True)
    except Exception:
        return Fetched(b"", "error",
                       f"base64 非法或截断（{len(text)} 字符，严格解码失败）")
    # 长度核对：`validate=True` 拦不住按 4 字符量子截断的 base64，
    # 必须拿远端实际字节数对一遍。对不上就是取回不完整。
    if nbytes >= 0 and len(data) != nbytes:
        return Fetched(b"", "error",
                       f"长度不符：远端 {nbytes} 字节，解出 {len(data)} 字节"
                       "（base64 被截断或损坏）")
    return Fetched(data, "ok", f"{len(data)} 字节")


def _doc_path(session_dir: str, name: str) -> str:
    """会话目录下的日志绝对路径。

    不用 `TapConfig.log_path`：那个走 `active_dir`，而 `active_dir` 在
    token 不可信时会**静默退回父目录** —— 本轮就会读到上一轮、甚至
    用户自己进程的采集。这里只接受 `_session_scope` 校验过的目录。
    """
    return f"{session_dir.rstrip('/')}/{name}"


def _session_scope(ctx, tap_cfg: TapConfig):
    """本轮该读哪个目录。返回 `(目录, 会话标签, 拒绝原因)`。

    审查要求「启用后的捕获也缺少与本轮关联的标识」。标识就是 runner
    每轮生成的 `session_token`，车端写在 `<log_dir>/session-<token>`，
    本项必须读**同一个**目录，并把标签一起写进结果。

    拒绝读取的两种情形（宁可报「归属不明」，也不静默读别人的数据）：

      1. 本轮有 token，但采集配置里的 token 对不上 —— 说明绑定漏了，
         读的会是父目录；
      2. token 拼出的目录过不了 `verified_session_dir`（非法字符、
         目录名不是 `session-<token>`、父目录不是 log_dir）。

    两边都没有 token 是 attach 模式：目录归用户自己的录音进程所有，
    本轮只读不删（PR5 P0-1）。此时归属标签写「attach（无 token）」，
    不能谎称是「本轮的会话」。
    """
    ctx_token = str(getattr(ctx, "session_token", "") or "").strip()
    cfg_token = str(tap_cfg.session_token or "").strip()

    if ctx_token and cfg_token != ctx_token:
        return "", "", (
            f"本轮 token 是 {ctx_token}，采集配置里的 token 是 "
            f"{cfg_token or '（空）'}；读取路径会落到上一轮或别人的目录上"
        )
    if cfg_token:
        path = tap_cfg.verified_session_dir(cfg_token)
        if not path:
            return "", "", (
                f"token {cfg_token!r} 拼出的目录不是 "
                f"{tap_cfg.log_dir}/session-<token> 形式"
            )
        return path, f"session-{cfg_token}", ""
    return (tap_cfg.log_dir.rstrip("/") or "/"), "attach（无会话 token）", ""


def _fetch(ctx, path: str, limit: int = MAX_FETCH_BYTES) -> Fetched:
    """`fetch_raw` 的 ctx 版本：第 12 项只需要 ctx.remote。"""
    return fetch_raw(ctx.remote, path, limit=limit)


def _tap_config(ctx) -> TapConfig:
    """取本产品的 tap 配置。拿不到就当成未启用。

    不抛异常：第 12 项是可选项，不能因为配置缺失把整个检测拖垮。
    但也不能猜 —— 拿到 None 一律视为未启用，宁可 SKIP 也不能伪 PASS。
    """
    profile = getattr(ctx, "profile", None)
    ros = getattr(profile, "ros", None) if profile is not None else None
    tap = getattr(ros, "tap", None) if ros is not None else None
    return tap if isinstance(tap, TapConfig) else TapConfig()


def _type_breakdown(stats: ParseStats) -> str:
    """把类型计数拼成一行短文本。

    不要直接把 dict 塞进 note —— 报告表格里会变成一整行大括号，
    而 note 是要在窄列里显示的。
    """
    if not stats.by_type:
        return ""
    items = sorted(stats.by_type.items(), key=lambda kv: -kv[1])
    text = "、".join(f"{name}×{count}" for name, count in items)
    return text if len(text) <= 80 else text[:77] + "…"


def run(ctx) -> CheckResult:
    result = CheckResult(number=12, title="通讯链路（协议层）", status=Status.PASS)

    # ---- 先看开关 ----
    # 第 12 项读的是车上的原始日志文件，而文件**存在不代表本次采过**：
    # tap_probe 只在采集开始前清目录，如果清理没做到位（手动跑过、
    # 中途异常退出），上一次的数据会一直留在那里。
    # 没有开关就无法区分「本次采集」与「上次残留」，会把旧数据当本次
    # 结果判 PASS —— 那是伪验证，比 SKIP 更危险。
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
            f"  2. 在 profile 的 env_overrides 里加 `{TAP_ENV_VAR}: /tmp/tap`。\n"
            "  3. 把 `ros.tap.enabled` 改为 true。\n"
            "01 是修 raw 模式的位操作（改写 config() 里三处，等价替换），\n"
            "02 是录音本体（纯新增）。回退都是 git checkout 那两个文件再重编。\n"
            "录音在底盘节点收发路径上顺手写一份，通信路径不变，\n"
            f"录音坏了也不影响控制。不设 `{TAP_ENV_VAR}` 则完全不写文件。\n\n"
            "备选：串口桥接（probes/serial_tap.py）。不用改车端源码，\n"
            "但桥接是控制链路单点故障，采集期间必须架空。\n\n"
            "未启用时其它检测项照常工作，判定不受影响。"
        )
        return result

    # ---- 先确定「读哪个目录」：必须能指到本轮会话 ----
    # 审查要求「启用后的捕获也缺少与本轮关联的标识」。一轮一个
    # `session-<token>`，本项读的与控制侧写的必须是同一个。
    tap_dir, session_label, ownership_problem = _session_scope(ctx, tap_cfg)
    if ownership_problem:
        result.status = Status.FAIL
        result.summary = "采集目录归属不明，未读取（可能是上一轮或别人的数据）"
        result.detail = (
            f"不能确认 {tap_cfg.log_dir} 下的日志属于本轮采集：{ownership_problem}。\n"
            "直接读下去会把上一轮、甚至用户自己录音进程的数据当成本次结果，"
            "而那正是本仓库反复出现过的伪验证。\n"
            "查：runner 是否把本轮 token 绑到了 ros.tap.session_token；"
            "token 只允许字母数字与 `_-`，目录名必须恰好是 `session-<token>`。"
        )
        return result

    # 归属标签跟着本项一起走，报告读者能对上「这份数据属于哪一轮」。
    result.add("采集会话", session_label, note=f"读取目录 {tap_dir}")

    up = _fetch(ctx, _doc_path(tap_dir, "to_mcu.raw"))
    down = _fetch(ctx, _doc_path(tap_dir, "from_mcu.raw"))
    to_mcu, from_mcu = up.data, down.data
    up_state, down_state = up.state, down.state

    # 传输故障不能当成「未启用」—— 那会把一次采集失败藏成 SKIP。
    # 取回失败包括：没有 RC 行（远端执行中断）、head 非 0（权限）、
    # base64 非法或截断（严格解码失败）。这几种都不能拿半截数据去解析。
    failures = [(label, got) for label, got in (("上行", up), ("下行", down))
                if got.state == "error"]
    if failures:
        result.status = Status.FAIL
        result.summary = "已采集但取回失败，无法判定链路"
        result.detail = (
            f"采集会话：{session_label}（{tap_dir}）。\n"
            "日志状态：" + "；".join(
                f"{label} {got.state}（{got.reason}）"
                for label, got in (("上行", up), ("下行", down))) + "。\n"
            "这不是协议链路异常，而是取回路径本身出了问题，需要重新采集。\n"
            "注意：本项**不接受**半截 base64 —— 截断的数据解析出来会报\n"
            "「帧不完整」，把取回失败伪装成固件问题，所以一律按失败处理。"
        )
        return result

    if not to_mcu and not from_mcu:
        result.status = Status.SKIP
        # `missing` 与 `empty` 分开报：一个是「采集没产出」，
        # 一个是「产出了空文件」，排查方向完全不同。
        if up_state == "empty" or down_state == "empty":
            result.summary = "已启用采集但日志为空文件，本项跳过"
            hint = ("文件存在且能读，但长度为 0：录音进程起来了却没写进任何字节。\n"
                    "查：车端补丁是否真的挂在底盘收发路径上、串口是否打开了。")
        else:
            result.summary = "已启用采集但车上没有数据，本项跳过"
            hint = ("文件不存在：采集根本没产出。\n"
                    "查：采集是否启动、补丁是否装了、目录是否被提前清掉。")
        result.detail = (
            f"采集会话：{session_label}（{tap_dir}）。\n"
            f"日志状态：上行 {up_state}、下行 {down_state}。\n"
            + hint + "\n"
            "未取得数据不能计为通过，需要重新采集后再判定。"
        )
        return result

    result.add("上行字节", str(len(to_mcu)), "B",
               note=f"上位机→下位机；{up_state}")
    result.add("下行字节", str(len(from_mcu)), "B",
               note=f"下位机→上位机；{down_state}")

    # ---- 解析：两个方向独立，且**都必须 EOF 收尾** ----
    # 离线日志是有限窗口（head -c 截断、进程被 kill、文件本身不完整）。
    # 只 feed() 不 finalize() 的话，一条「声明长度大于实际字节数」的残帧
    # 会把后面**已经完整**的帧永远埋在缓冲里（2026-12-10 审查 P1-1 复现）。
    down_stats = ParseStats()
    down_parser = FrameParser(down_stats)
    down_frames = down_parser.feed(from_mcu) + down_parser.finalize()

    up_stats = ParseStats()
    up_parser = FrameParser(up_stats)
    up_frames = up_parser.feed(to_mcu) + up_parser.finalize()

    # **有效样本** = bcc 通过的帧。bcc 错帧只进统计，绝不参与数值判定：
    # 一个坏帧可能带着完全错乱的载荷（电压 0.5 V 就能把结论带偏）。
    down_valid = [f for f in down_frames if f.bcc_ok]
    up_valid = [f for f in up_frames if f.bcc_ok]

    down_total = down_stats.frames
    down_bad = down_stats.bcc_errors
    down_ratio = down_bad / down_total if down_total else 0.0
    up_total = up_stats.frames
    up_bad = up_stats.bcc_errors
    up_ratio = up_bad / up_total if up_total else 0.0

    # 下行有字节却连一个候选帧都凑不出：波特率或帧格式不匹配。
    # 这与「没有数据」是两件事，必须单独报出来。
    if from_mcu and not down_frames:
        result.status = Status.FAIL
        result.summary = "下位机无任何可解析回传帧"
        result.detail = (
            f"已收到 {len(from_mcu)} 字节，但没有一帧通过帧头/长度校验。\n"
            "这说明波特率或帧格式不匹配，而不是「没有数据」。\n"
            f"丢弃字节 {down_stats.dropped_bytes}，长度错误 {down_stats.length_errors}，"
            f"EOF 残帧 {down_stats.truncated_frames}。"
        )
        return result

    down_known = {name: count for name, count in down_stats.by_type_ok.items()
                  if not name.startswith("UNKNOWN_")}

    # ---- 诊断统计（含坏帧）与有效样本分开报 ----
    result.add("下行帧数", str(down_total), note=_type_breakdown(down_stats))
    result.add("下行有效帧", str(len(down_valid)),
               note="bcc 通过；只有这些帧可作为数据样本")
    result.add("bcc 错误", f"{down_bad}", note=f"占下行候选帧 {down_ratio:.2%}")
    if to_mcu:
        result.add("上行有效帧", str(len(up_valid)),
                   note=f"上行候选帧 {up_total}，bcc 错误 {up_bad}（{up_ratio:.2%}）")

    # ---- 方向状态：只有「双向」才说明收发两路都活着 ----
    if down_valid and up_valid:
        direction = "双向"
    elif down_valid:
        direction = "仅下行"
    elif up_valid:
        direction = "仅上行"
    else:
        direction = "无有效数据"
    result.add("链路方向", direction,
               note="下行=下位机→上位机，上行=上位机→下位机")

    # ---- 两方向都没有有效样本：不能报「链路正常」，也不能判 PASS ----
    if not down_valid and not up_valid:
        result.status = Status.FAIL
        if down_total or up_total:
            result.summary = (
                f"无有效数据：下行候选 {down_total} 帧（bcc 错误 {down_bad}），"
                f"上行候选 {up_total} 帧（bcc 错误 {up_bad}），无一通过校验"
            )
        else:
            result.summary = "无有效数据：两个方向都没有可校验的帧"
        result.detail = (
            "收到字节但没有任何一帧同时满足「帧头 + 长度 + bcc」。\n"
            "这属于线路或帧格式问题，不是「没有数据」，不能计为通过。\n"
            f"下行丢弃 {down_stats.dropped_bytes} 字节、长度错误 "
            f"{down_stats.length_errors}、EOF 残帧 {down_stats.truncated_frames}；\n"
            f"上行丢弃 {up_stats.dropped_bytes} 字节、长度错误 "
            f"{up_stats.length_errors}、EOF 残帧 {up_stats.truncated_frames}。"
        )
        return result

    # ---- 下行有候选帧但一帧都没过 bcc：不论错误率多少，结论都是「没有数据」 ----
    # 这一条必须排在通用的错误率判定前面：下行 100% 坏时，报「错误率 100%」
    # 虽然不错，但读者真正需要的是「这个方向没有任何可用数据」。
    if down_total and not down_valid:
        result.status = Status.FAIL
        result.summary = (
            f"下行无有效数据：候选 {down_total} 帧全部 bcc 校验失败"
            f"（错误率 {down_ratio:.2%}），不能支撑任何结论"
        )
        result.detail = (
            "下行收到了字节且帧头/长度都能对上，但没有一帧 bcc 通过。\n"
            "载荷一个字节都不能采信（电压等数值可能完全错乱）。\n"
            f"方向：{direction}（下行有效 0，上行有效 {len(up_valid)}）。\n"
            "高错误率通常意味着：波特率不匹配、线路干扰，\n"
            "或帧长公式与固件不一致（见 core/protocol.py 的 LEN_TO_TOTAL）。"
        )
        return result

    # ---- 下行错误率超限 → FAIL（沿用原有阈值） ----
    if down_total and down_ratio > BCC_ERROR_LIMIT:
        result.status = Status.FAIL
        result.summary = f"bcc 校验错误率 {down_ratio:.2%}，超过 {BCC_ERROR_LIMIT:.0%}"
        result.detail = (
            "高错误率通常意味着：波特率不匹配、线路干扰、\n"
            "或帧长公式与固件不一致（见 core/protocol.py 的 LEN_TO_TOTAL）。"
        )
        return result

    # ---- 电压帧专项：只采信 bcc 通过的帧 ----
    # 2026-11-06 实车确认：下位机会主动低频上报 Voltage_RESPONSE，
    # 上行并没有对应的查询帧。所以「上行没有查询」不能推出
    # 「不会有回传」—— 短窗口内没收到，只能说明采得太短。
    volt_frames = [f for f in down_frames if f.name == "Voltage_RESPONSE"]
    volt_valid = [f for f in volt_frames if f.bcc_ok]
    volts = [v for v in (f.voltage() for f in volt_valid)
             if v is not None and 0 < v < 30]
    volt_dropped = len(volt_frames) - len(volt_valid)
    if volts:
        note = f"{len(volts)} 帧有效，下位机主动上报、间隔不规律"
        if volt_dropped:
            note += f"；另有 {volt_dropped} 帧 bcc 校验失败未采信"
        result.add("电压回传", f"{min(volts):.2f}~{max(volts):.2f}", "V",
                   note=note)
    elif volt_frames:
        # 捕到了电压帧，但都是坏帧 —— 不能拿坏样本当读数。
        result.add("电压诊断", f"捕获 {len(volt_frames)} 帧电压但 bcc 校验全失败，未采信",
                   note="坏帧只用于诊断，不参与数值判定；需排查线路干扰")
    elif "Voltage_RESPONSE" in up_stats.by_type_ok:
        result.add("电压诊断", "已发查询但本窗口内无回传",
                   note="加长采集窗口，或检查下位机固件")
    else:
        result.add("电压诊断", "本窗口内未捕到电压帧",
                   note="实测下位机会主动低频上报；窗口太短会漏采，不等于不回传")

    # ---- 上行告警（原有信息，保留） ----
    # 上行空白但下行有数据：底盘节点可能根本没连上 pty，
    # 也可能用的是别的设备。其它项会报错，但单看第 12 项会误导。
    if not to_mcu:
        result.add("上行告警", "上位机未发出任何帧",
                   note="底盘节点可能未连到 pty，或设备路径不对")
    elif up_stats.frames == 0:
        result.add("上行告警", "上位机发出的字节无一帧可解析",
                   note="链路可能被旁路干扰，或波特率不一致")
    elif not up_valid:
        result.add("上行告警", f"上行 {up_total} 帧全部 bcc 校验失败",
                   note="上行方向不可用，不能只凭下行完好判断链路健康")

    # ---- 长度错误 / EOF 残帧：明确计入，不静默 ----
    truncated = down_stats.truncated_frames + up_stats.truncated_frames
    if down_stats.length_errors or up_stats.length_errors:
        result.add("长度错误帧",
                   str(down_stats.length_errors + up_stats.length_errors),
                   note="已丢弃并重新同步")
    if truncated:
        result.add("截断残帧", str(truncated),
                   note="EOF 收尾时放弃的凑不齐候选，已计入丢弃字节")
    if down_stats.unknown_types:
        # 未知类型只作为诊断：它不能支撑任何「正常」结论，
        # 但也不能因为多了一个未知类型就把已知功能帧判死。
        result.add("未知下行类型", str(down_stats.unknown_types),
                   note="不计入已知类型，不能单独支撑链路正常")

    # ---- 结论：只有「双向 + 已知类型 + 上行错误率在限内」才判 PASS ----
    status = Status.PASS
    reasons = []

    if down_valid and not down_known:
        # 有效帧全是未知类型：说明收到了东西，但我们没有任何一个能解释的
        # 功能帧。此时不能声称「链路正常」（审查 P1-2）。
        # 注意必须先看 down_valid：只有上行有效时，「下行无已知类型」
        # 是「没有下行」而不是「下行类型全未知」，不能报错原因。
        status = Status.WARN
        reasons.append(
            f"下行 {len(down_valid)} 帧有效但均为未知类型，"
            "无法确认任何已知功能帧，固件可能比软件新"
        )

    if up_total and up_ratio > BCC_ERROR_LIMIT:
        # 上行错误率高：下行完好不能掩盖它。
        status = Status.WARN
        reasons.append(
            f"上行 bcc 错误率 {up_ratio:.2%}（{up_bad}/{up_total}），"
            f"超过 {BCC_ERROR_LIMIT:.0%}，上行方向不可信"
        )

    if direction == "仅下行":
        status = Status.WARN
        # 文案不能出现「链路正常」这个短语 —— 它会被报告读者当成结论，
        # 而测试也按它断言。这里描述事实，不下结论。
        reasons.append("只有下行有效帧（仅下行），上行无有效帧，"
                       "双向收发未验证")
    elif direction == "仅上行":
        # 只有上行 = 上位机在发，下位机一帧也不回。原实现对
        # 「下位机无任何可解析回传帧」判 FAIL，这里保持同样严格：
        # 车不会动，不能因为在发命令就降成 WARN。
        status = Status.FAIL
        reasons.append("只有上行有效帧（仅上行），下位机无任何可解析回传帧")

    if reasons:
        result.status = status
        result.summary = "；".join(reasons)
        result.summary += (f"。下行有效 {len(down_valid)}/{down_total} 帧 / "
                           f"{len(down_known)} 种已知类型，bcc 错误 {down_bad}")
        result.detail = (
            "本项只在**双向都有有效帧**且存在已知类型时才判通过。\n"
            "有效帧 = bcc 校验通过的帧；bcc 错帧、长度错误与 EOF 残帧\n"
            "只进统计，不参与结论。\n"
            f"方向：{direction}（下行有效 {len(down_valid)}，上行有效 {len(up_valid)}）。\n"
            f"下行候选 {down_total} 帧（bcc 错误 {down_bad}），"
            f"上行候选 {up_total} 帧（bcc 错误 {up_bad}）。\n"
            "若上行始终为空，先确认底盘节点确实连在这条串口/pty 上。"
        )
        return result

    result.summary = (
        f"链路双向正常，下行有效 {len(down_valid)}/{down_total} 帧 / "
        f"{len(down_known)} 种类型，bcc 错误 {down_bad}"
    )
    if up_bad:
        result.summary += f"；上行有效 {len(up_valid)} 帧，bcc 错误 {up_bad}"
    return result
