"""第 20 项「通讯链路（协议层）」的判定测试。

解析器本身由 `test_protocol.py` 覆盖（帧长、bcc、半帧、粘包）。
这里只测**判定逻辑**：拿到什么日志，就得出什么结论。

重点防一处已发生的错误结论：
源码里没有电压查询调用，就被推断成「下位机永不发电压」。
2026-11-06 实车证明下位机会主动低频上报（20 秒 3 帧）。
所以「上行没查询」绝不等于「下行不会有回传」，短窗口没捕到也不能判死。
"""

import base64
import struct
from types import SimpleNamespace

import pytest

from checks import protocol as check
from core.profile import TapConfig
from core.protocol import build_frame
from core.verdict import Status

VOLTAGE = 0xC001
IMU = 0x8003
ODOM = 0x8000


class _Resp:
    """远端命令的返回值替身。`exit_code` 是 SSH 的退出码，不是脚本里的 RC。"""

    def __init__(self, stdout: str = "", exit_code: int = 0):
        self.stdout = stdout
        self.stderr = ""
        self.exit_code = exit_code

    @property
    def ok(self) -> bool:
        return self.exit_code == 0


class _TapRemote:
    """把 tap 日志文件当作 base64 回给 `fetch_raw` 的假远端。

    取回只有**一条**命令（`checks.protocol.fetch_command`）：临时文件 +
    `head` + `base64` + 末尾一行 `RC=<head 退出码> B64=<base64 退出码> WHY=…`。
    夹必须按同一个协议回答 —— 否则测的就不是真实取回路径，
    「head 失败被掩成成功」这类缺陷也就永远测不出来。

    可模拟的故障：
      · `unreachable`      SSH 断（远端命令没跑成）
      · `head_rc`          某个文件 `head` 返回非 0（权限/读不出）
      · `drop_trailer`     远端中断，没有 RC 行
      · `raw_b64`          直接指定回传的 base64 文本（截断/非法字符）
    """

    host = "127.0.0.1"
    user = "test"

    def __init__(self, files, unreachable=False, present_empty=(),
                 head_rc=None, drop_trailer=False, raw_b64=None):
        self.files = dict(files)
        self.unreachable = unreachable          # 模拟 SSH 不可达
        self.present_empty = set(present_empty)  # 模拟存在但为空
        self.head_rc = dict(head_rc or {})       # 文件名 -> head 退出码
        self.drop_trailer = drop_trailer         # 不回 RC 行
        self.raw_b64 = dict(raw_b64 or {})       # 文件名 -> 直接回这段 base64
        self.commands = []

    def _target(self, cmd):
        for name in list(self.files) + list(self.present_empty) + list(self.head_rc) \
                + list(self.raw_b64):
            if name in cmd:
                return name
        return None

    def _reply(self, rc: int, why: str, body: str, b64_rc: int = 0,
               nbytes: int = -1) -> _Resp:
        if self.drop_trailer:
            # 远端执行中断：只有半截正文，没有 RC 行。
            return _Resp(body)
        return _Resp(f"{body}\nRC={rc} B64={b64_rc} N={nbytes} WHY={why}\n")

    def run(self, cmd, timeout=30, record=True):
        self.commands.append(cmd)
        if self.unreachable:
            return _Resp("", exit_code=-1)
        if "head -c" not in cmd:
            # 取数现在只有一条命令。还发别的说明实现回退了。
            return _Resp("", exit_code=127)

        name = self._target(cmd)
        if name is None:
            return self._reply(1, "absent", "")
        real = self.files.get(name, b"")
        if name in self.head_rc:
            known = name in self.files or name in self.present_empty
            return self._reply(self.head_rc[name],
                               "eacces" if known else "absent", "")
        if name in self.raw_b64:
            # 回传的 base64 被弄坏，但**远端文件本身**还是 N 字节 ——
            # 这正是「长度核对」能拓到、纯 validate 拓不到的场景。
            return self._reply(0, "ok", self.raw_b64[name],
                               nbytes=len(real))
        if real:
            return self._reply(0, "ok", base64.b64encode(real).decode(),
                               nbytes=len(real))
        if name in self.files or name in self.present_empty:
            return self._reply(0, "ok", "", nbytes=0)   # 存在但 0 字节
        return self._reply(1, "absent", "")

    def close(self):
        pass


class _Ctx:
    """第 20 项的上下文替身。

    默认 tap.enabled=True —— 大多数用例测的是「有数据时怎么判」。
    专门验开关行为的用例自己传 enabled=False。

    `session_token` 是本轮会话 token（runner 每轮生成），`cfg_token`
    是采集配置里的那个。两者不一致就无法确认目录属于本轮 —— 默认
    都不设，即 attach 模式（读 log_dir 本身）。
    """

    def __init__(self, files, enabled=True, log_dir="/tmp/tap",
                 session_token="", cfg_token=None, **kwargs):
        self.remote = _TapRemote(files, **kwargs)
        self.session_token = session_token
        self.tap_dir = log_dir
        self.profile = SimpleNamespace(
            ros=SimpleNamespace(
                tap=TapConfig(
                    enabled=enabled, log_dir=log_dir,
                    session_token=(session_token if cfg_token is None
                                   else cfg_token),
                )
            )
        )


def _odom(value=0.0):
    return build_frame(ODOM, struct.pack("<10f", *([value] * 10)))


def _imu(value=0.0):
    return build_frame(IMU, struct.pack("<10f", *([value] * 10)))


def _voltage(value: float):
    return build_frame(VOLTAGE, struct.pack("<f", value))


def _run(files, **kwargs):
    return check.run(_Ctx(files, **kwargs))


def _names(result):
    return [m.name for m in result.measurements]


def _measure(result, name):
    return next(m for m in result.measurements if m.name == name)


# ---------------------------------------------------------------------------
# 采集未启用
# ---------------------------------------------------------------------------

def test_no_tap_log_gives_skip():
    result = _run({})
    assert result.status is Status.SKIP
    assert result.number == 12   # 2026-11-13 重新编号（ADR-0009）


# ---------------------------------------------------------------------------
# 链路正常
# ---------------------------------------------------------------------------

def test_healthy_link_passes_and_reports_voltage():
    down = _odom() + _imu() + _voltage(11.71) + _voltage(11.68)
    result = _run({"from_mcu.raw": down, "to_mcu.raw": _odom()})

    assert result.status is Status.PASS
    assert "bcc 错误 0" in result.summary
    volts = _measure(result, "电压回传")
    assert volts.value == "11.68~11.71"
    assert volts.unit == "V"
    # 报告帧数与类型数，便于判断「有没有在发」
    assert "下行帧数" in _names(result)
    assert _measure(result, "链路方向").value == "双向"


def test_link_without_voltage_frames_still_passes():
    """没捕到电压帧不影响链路判定 —— 链路是活的（双向都有有效帧）。"""
    result = _run({"from_mcu.raw": _odom() + _imu(), "to_mcu.raw": _odom()})
    assert result.status is Status.PASS


# ---------------------------------------------------------------------------
# 电压诊断：不能把「没捕到」说成「从不会发」
# ---------------------------------------------------------------------------

def test_missing_voltage_without_query_does_not_claim_request_response():
    """上行没有电压查询时，不能断言「不发请求就不会有回传」。

    实车证明下位机主动低频上报，这条断言会在短窗口下变成假结论。
    """
    result = _run({"from_mcu.raw": _odom() + _imu(), "to_mcu.raw": b""})

    note = _measure(result, "电压诊断").note
    assert "不等于不回传" in note
    assert "不发请求就不会有回传" not in note


def test_missing_voltage_with_query_reports_no_response():
    """上位机确实发过电压查询，才能判「下位机没响应」。"""
    up = _voltage(0.0)  # 同样用 0xC001 作为查询类型
    result = _run({"from_mcu.raw": _odom(), "to_mcu.raw": up})

    diag = _measure(result, "电压诊断")
    assert diag.value == "已发查询但本窗口内无回传"


# ---------------------------------------------------------------------------
# 故障判定
# ---------------------------------------------------------------------------

def test_bad_bcc_ratio_fails():
    good = _odom()
    bad = bytearray(good)
    bad[-1] ^= 0xFF  # 破坏 bcc
    down = good + bytes(bad) * 3

    result = _run({"from_mcu.raw": down})
    assert result.status is Status.FAIL
    assert "bcc" in result.summary


def test_undecodable_downlink_fails():
    """有字节但一帧都解析不出 —— 是格式/波特率问题，不是「没数据」。"""
    result = _run({"from_mcu.raw": b"\x00" * 256})
    assert result.status is Status.FAIL
    assert "无任何可解析回传帧" in result.summary


def test_mixed_errors_under_limit_still_pass():
    """偶发噪声（1 帧错 / 大量正常）在 1% 容忍内应判 PASS。"""
    down = _odom() * 200
    bad = bytearray(_odom())
    bad[-1] ^= 0xFF
    result = _run({"from_mcu.raw": down + bytes(bad), "to_mcu.raw": _odom()})

    assert result.status is Status.PASS
    assert _measure(result, "bcc 错误").value == "1"
    # 坏帧不进有效样本
    assert _measure(result, "下行有效帧").value == "200"


# ---------------------------------------------------------------------------
# P1-2（2026-12-10 审查）：有效样本与诊断统计必须分开
# ---------------------------------------------------------------------------
#
# 旧实现把「收到过帧」等同于「链路正常」：bcc 错帧能当唯一的电压样本，
# 上行全无或全坏也能 PASS，一整个窗口全是未知类型也算「链路正常」。
# 下面六条把审查列的每个场景钉死。


def _bad_bcc(frame: bytes) -> bytes:
    """破坏 bcc 字节，其余字节原样保留（载荷里的数值保持可读）。"""
    out = bytearray(frame)
    out[-1] ^= 0xFF
    return out


def test_bad_voltage_frame_never_becomes_the_voltage_sample():
    """P1-2 场景 7a：100 正常帧 + 1 个坏电压帧 —— 不能拿坏帧当读数。

    审查原话：替身用 100 个正常帧加 1 个坏电压帧复现 PASS 并报告坏样本电压。
    现在坏帧只进统计，不能出现在「电压回传」里。
    """
    down = _odom() * 100 + _bad_bcc(_voltage(0.50))
    result = _run({"from_mcu.raw": down, "to_mcu.raw": _odom()})

    # 坏帧不得成为电压样本
    assert "电压回传" not in _names(result), (
        "坏电压帧被当成了读数：" + repr([(m.name, m.value) for m in result.measurements])
    )
    assert not any("0.50" in str(m.value) for m in result.measurements)
    # 但要能看到它：计数里必须有这 1 个坏帧
    assert _measure(result, "bcc 错误").value == "1"
    assert _measure(result, "下行有效帧").value == "100"
    diag = _measure(result, "电压诊断")
    assert "未采信" in diag.value


def test_voltage_range_uses_only_valid_frames():
    """P1-2 场景 7b：坏电压帧混在好样本里，电压必须取正常帧的值。"""
    down = (_odom() * 99 + _voltage(11.70) + _voltage(11.68)
            + _bad_bcc(_voltage(0.50)))
    result = _run({"from_mcu.raw": down, "to_mcu.raw": _odom()})

    volts = _measure(result, "电压回传")
    assert volts.value == "11.68~11.70", f"电压取到了坏样本：{volts.value}"
    assert "1 帧 bcc 校验失败未采信" in volts.note
    assert _measure(result, "bcc 错误").value == "1"
    assert result.status is Status.PASS


def test_hundred_normal_voltage_frames_plus_one_bad():
    """审查原场景：100 个正常帧 + 1 个坏电压帧 → 电压必须取正常值。

    旧实现在这个场景报「电压回传 0.50~0.50 V」并判 PASS。
    """
    down = _voltage(11.70) * 100 + _bad_bcc(_voltage(0.50))
    result = _run({"from_mcu.raw": down, "to_mcu.raw": _odom()})

    volts = _measure(result, "电压回传")
    assert volts.value == "11.70~11.70", f"电压取到了坏样本：{volts.value}"
    assert "0.50" not in volts.value
    assert _measure(result, "bcc 错误").value == "1"
    assert _measure(result, "下行有效帧").value == "100"
    assert result.status is Status.PASS


def test_all_bcc_broken_is_fail_and_never_says_link_normal():
    """P1-2 场景 8：全部 BCC 错 —— 不能判 PASS，不能报「链路正常」。"""
    down = _bad_bcc(_odom()) * 20
    result = _run({"from_mcu.raw": down, "to_mcu.raw": _odom()})

    assert result.status is not Status.PASS
    assert result.status is Status.FAIL
    assert "链路正常" not in result.summary
    assert "双向正常" not in result.summary
    assert "无有效数据" in result.summary


def test_all_bcc_broken_downlink_only_is_still_fail():
    """上行完全缺失 + 下行全坏：不能因为「有字节」就放过。"""
    result = _run({"from_mcu.raw": _bad_bcc(_odom()) * 5})

    assert result.status is Status.FAIL
    assert "链路正常" not in result.summary


def test_downlink_only_state_is_only_downlink():
    """P1-2 场景 9：只有下行有效、上行全无 → 状态必须是「仅下行」。"""
    result = _run({"from_mcu.raw": _odom() + _imu()})

    assert _measure(result, "链路方向").value == "仅下行"
    assert _measure(result, "链路方向").value != "双向"
    assert result.status is not Status.PASS
    assert "双向正常" not in result.summary


def test_uplink_bytes_that_do_not_parse_are_still_only_downlink():
    """上行有字节但一帧都解不出 → 仍是「仅下行」，不能当双向。"""
    result = _run({"from_mcu.raw": _odom() + _imu(),
                   "to_mcu.raw": b"\x00" * 64})

    assert _measure(result, "链路方向").value == "仅下行"
    assert result.status is Status.WARN
    assert "上行告警" in _names(result)


def test_unknown_downlink_types_cannot_support_link_normal():
    """P1-2 场景 10：未知下行类型 + 无已知类型 → 不能支撑「链路正常」。"""
    unknown = build_frame(0x7777, b"\x01\x02") * 10
    result = _run({"from_mcu.raw": unknown, "to_mcu.raw": _odom()})

    assert result.status is not Status.PASS
    assert result.status is Status.WARN
    assert "链路正常" not in result.summary
    assert "双向正常" not in result.summary
    assert "未知类型" in result.summary
    # 未知类型只作为诊断计数，不进已知类型
    assert _measure(result, "未知下行类型").value == "10"


def test_unknown_types_alongside_known_frames_do_not_block():
    """已知类型存在时，多一个未知类型只是诊断，不把结论判死。"""
    down = _odom() + build_frame(0x7777, b"\x01\x02")
    result = _run({"from_mcu.raw": down, "to_mcu.raw": _odom()})

    assert result.status is Status.PASS
    assert "双向正常" in result.summary
    assert _measure(result, "未知下行类型").value == "1"


def test_high_uplink_error_rate_degrades_even_with_clean_downlink():
    """P1-2 要求 3：上行错误率过高要降级，不能只凭下行完好说正常。"""
    up = _odom() * 10 + _bad_bcc(_odom()) * 5   # 15 帧里 5 帧坏 = 33%
    result = _run({"from_mcu.raw": _odom() * 100, "to_mcu.raw": up})

    assert result.status is not Status.PASS
    assert "上行 bcc 错误率" in result.summary
    assert "双向正常" not in result.summary


# ---------------------------------------------------------------------------
# M1：旧数据不能被当成本次结果
# ---------------------------------------------------------------------------

def test_stale_tap_dir_is_not_reported_as_pass():
    """开关关闭时，即使 /tmp/tap 里躺着健康的旧数据，也必须判 SKIP。

    这是 Round 10 报的「报告说谎」缺陷：tap_probe 只在采集前清目录，
    残留数据会让第 20 项在每次正常检测里都报「链路正常」。
    只看文件在不在决定判决是错的。
    """
    healthy = _odom() * 10 + _voltage(11.65) * 2
    result = _run({"from_mcu.raw": healthy, "to_mcu.raw": b"\x00" * 7},
                  enabled=False)

    assert result.status is Status.SKIP
    assert "未启用" in result.summary
    # 关键：不能把旧数据写进报告
    assert result.measurements == []
    assert "链路正常" not in result.summary


def test_disabled_switch_does_not_even_read_the_files():
    """开关关闭时不应去车上看日志 —— 连一次取数都不发。

    除了正确性，这也是性能：runtime 阶段末尾不必多跑两条命令。
    """
    ctx = _Ctx({"from_mcu.raw": _odom()}, enabled=False)
    check.run(ctx)

    assert not any("-e " in c for c in ctx.remote.commands), ctx.remote.commands


def test_enabled_but_no_data_is_skip_not_pass():
    """开关开了但车上没数据：SKIP（未验证），不能是 PASS。"""
    result = _run({})

    assert result.status is Status.SKIP
    assert "没有数据" in result.summary


def test_log_dir_comes_from_profile_not_hardcoded():
    """日志目录要从 profile 取，不能写死 /tmp/tap。"""
    ctx = _Ctx({"from_mcu.raw": _odom()}, log_dir="/var/tmp/custom_tap")
    check.run(ctx)

    fetches = [c for c in ctx.remote.commands if "head -c" in c]
    assert fetches, "没发出取数命令"
    assert all("/var/tmp/custom_tap" in c for c in fetches), fetches
    assert not any("/tmp/tap" in c for c in fetches), fetches


def test_log_path_is_shell_quoted():
    """路径必须被引号包裹。

    `log_dir` 来自 profile，`core/profile.py` 只校验了「必须是绝对路径」，
    没禁空格。带空格的路径不引号会被 shell 拆成多个参数：
    `head -c N /tmp/my tap/from_mcu.raw` → 读两个文件。
    取数脚本里 `head` 与 `[ -e ]` 两处都用路径，两处都得引号。
    """
    ctx = _Ctx({"from_mcu.raw": _odom()}, log_dir="/tmp/my tap")
    check.run(ctx)

    fetches = [c for c in ctx.remote.commands if "head -c" in c]
    assert fetches, "没发出取数命令"
    for cmd in fetches:
        # 带空格的路径必须以单引号形式出现，否则会被 shell 拆开。
        # 两个方向（to_mcu / from_mcu）都取，不能只断言其中一个。
        assert "'/tmp/my tap/" in cmd, cmd
        # 裸拼（引号外）的同一路径一次都不该出现。
        assert " /tmp/my tap/" not in cmd, f"未加引号: {cmd}"
        assert "[ -e /tmp/my tap/" not in cmd, f"未加引号: {cmd}"


# ---------------------------------------------------------------------------
# 传输层故障不能被当成「未启用采集」
# ---------------------------------------------------------------------------

def test_unreachable_ssh_is_fail_not_skip():
    """SSH 连不上时不能判 SKIP —— 那会把一次故障藏起来。"""
    result = _run({"from_mcu.raw": _odom()}, unreachable=True)

    assert result.status is Status.FAIL
    assert "取回失败" in result.summary


def test_present_but_empty_logs_are_skip():
    """文件在、但两个方向都是 0 字节 —— 真正的「没采到数据」。"""
    result = _run({}, present_empty=("from_mcu.raw", "to_mcu.raw"))

    assert result.status is Status.SKIP


# ---------------------------------------------------------------------------
# P1-3（2026-12-10 审查）：采集数据取回路径不可靠
# ---------------------------------------------------------------------------
#
# 旧实现是一行管道：
#
#     head -c N <file> 2>/dev/null | base64 -w0
#
# 退出码取自管道**末段**（base64），`head` 失败被掩成成功；`2>/dev/null`
# 把错误信息也吞了；`b64decode(text)` 非严格，截断数据能解出半截字节；
# 空输出既可能是「文件为空」也可能是「读失败」。
#
# 下面九条把每个场景钉死。夹具按**新协议**回答（末尾 RC 行），
# 而不是按旧实现的两段式探测 —— 否则测的就不是真实取回路径。


def _fetched(name, files, **kwargs):
    """只跑取回层，不跑整项判定。"""
    remote = _TapRemote(files, **kwargs)
    return check.fetch_raw(remote, f"/tmp/tap/{name}")


def test_head_failure_is_never_reported_as_ok():
    """P1-3 场景 1：`head` 返回 1（文件存在但读不出）→ 不能是 ok。

    旧实现里 `head` 的失败被 `base64` 的成功掩掉，于是报「取到 0 字节」，
    第 12 项再判成「没有数据」SKIP —— 权限问题被藏成了「未启用采集」。
    """
    got = _fetched("from_mcu.raw", {"from_mcu.raw": _odom()},
                   head_rc={"from_mcu.raw": 1})

    assert got.state == "error", f"head 失败被当成成功：{got}"
    assert got.data == b""
    assert "head" in got.reason and "1" in got.reason

    result = _run({"from_mcu.raw": _odom()},
                  head_rc={"from_mcu.raw": 1})
    assert result.status is Status.FAIL
    assert "取回失败" in result.summary
    assert "链路正常" not in result.summary


def test_head_failure_on_absent_file_is_missing_not_ok():
    """`head` 非 0 且文件不存在 → `missing`（采集没产出），不是 `error`。"""
    got = _fetched("from_mcu.raw", {},
                   head_rc={"from_mcu.raw": 1})

    assert got.state == "missing", got
    assert "不存在" in got.reason


def test_truncated_output_without_rc_line_is_error():
    """P1-3 场景 2：尾部没有 RC 行（远端中断）→ error。

    旧实现只看 stdout：SSH 半途断开时拿到半截 base64 照样当成功。
    """
    got = _fetched("from_mcu.raw", {"from_mcu.raw": _odom() * 50},
                   drop_trailer=True)

    assert got.state == "error", got
    assert got.data == b""
    assert "RC" in got.reason

    result = _run({"from_mcu.raw": _odom() * 50}, drop_trailer=True)
    assert result.status is Status.FAIL
    assert "取回失败" in result.summary


def test_truncated_base64_is_error_not_half_data():
    """P1-3 场景 3：截断的 base64 → error，不能返回半截 bytes。

    非严格解码下 `"AAAAAAA"[:-1]` 会被 padding 补齐后解出 3 字节，
    协议解析随后报「帧不完整」—— 真因是取回失败，却被归成固件问题。
    """
    full = base64.b64encode(_odom() * 3).decode()
    truncated = full[:-1]
    got = _fetched("from_mcu.raw", {"from_mcu.raw": _odom() * 3},
                   raw_b64={"from_mcu.raw": truncated})

    assert got.state == "error", f"截断数据被当成完整：{got.state} {got.data!r}"
    assert got.data == b""
    assert "base64" in got.reason


def test_truncation_on_a_base64_boundary_is_still_caught():
    """截断到 4 字符边界：**严格解码拓不到**，必须靠字节数核对。

    实测（本机 Python 3.12）：48 字节的 payload 编成 64 个 base64 字符，
    砍掉最后 4 个仍是完全合法的 base64，`validate=True` 照样解出 45 字节。
    只加 `validate=True` 的话，这个场景会把 3 字节的丢失静默掉。
    """
    payload = bytes(range(48))
    full = base64.b64encode(payload).decode()
    assert len(full) == 64
    cut = full[:-4]
    # 前提确认：严格解码确实拦不住它
    assert len(base64.b64decode(cut, validate=True)) == 45

    got = _fetched("from_mcu.raw", {"from_mcu.raw": payload},
                   raw_b64={"from_mcu.raw": cut})

    assert got.state == "error", f"边界截断被静默了：{got.state} {len(got.data)} 字节"
    assert got.data == b""
    assert "长度不符" in got.reason, got.reason


def test_illegal_base64_characters_are_error():
    """P1-3 场景 4：base64 含非法字符 → error（严格解码，不静默忽略）。"""
    good = base64.b64encode(_odom()).decode()
    dirty = good[:8] + "*" + good[8:]
    got = _fetched("from_mcu.raw", {"from_mcu.raw": _odom()},
                   raw_b64={"from_mcu.raw": dirty})

    assert got.state == "error", got
    assert got.data == b""


def test_empty_file_with_rc_zero_is_empty_not_error():
    """P1-3 场景 5：文件存在、`head` 成功但 0 字节 → `empty`。

    `empty`（产出了空文件）与 `missing`（没产出）排查方向完全不同，
    两个都不能报成 `error`，否则每次未采集都会变成一条假的传输故障。
    """
    got = _fetched("from_mcu.raw", {}, present_empty=("from_mcu.raw",))
    assert got.state == "empty", got

    result = _run({}, present_empty=("from_mcu.raw", "to_mcu.raw"))
    assert result.status is Status.SKIP
    assert "空文件" in result.summary, result.summary
    # 空文件不能报成取回失败
    assert "取回失败" not in result.summary


def test_missing_files_still_report_missing_not_empty():
    """P1-3 场景 5 的反面：文件根本不存在 → SKIP，且文案说「不存在」。"""
    result = _run({})
    assert result.status is Status.SKIP
    assert "没有数据" in result.summary
    assert "空文件" not in result.summary


def test_normal_data_round_trips_exactly():
    """P1-3 场景 6（回归）：正常数据 → ok，且解出的字节与输入逐一相同。"""
    payload = _odom() + _imu() + _voltage(11.71)
    got = _fetched("from_mcu.raw", {"from_mcu.raw": payload})

    assert got.state == "ok", got
    assert got.data == payload

    result = _run({"from_mcu.raw": payload, "to_mcu.raw": _odom()})
    assert result.status is Status.PASS
    assert _measure(result, "下行字节").value == str(len(payload))


def test_fetch_command_has_no_pipe_and_takes_rc_from_head():
    """新命令的形态：不靠管道退出码，rc 在 `head` 之后立刻取。"""
    cmd = check.fetch_command("/tmp/my tap/session-tok/from_mcu.raw", limit=1234)

    # 旧实现在这里就是致命伤：管道退出码是 base64 的。
    assert "| base64" not in cmd, cmd
    # rc 必须在 head 之后立刻捕获、且尾部有 RC 行。
    assert "head -c 1234 " in cmd, cmd
    assert "RC=$_tt_rc" in cmd, cmd
    assert "_tt_rc=$?" in cmd, cmd
    # 带空格的路径：head 与 [ -e ] 两处都必须引号。
    assert "head -c 1234 '/tmp/my tap/session-tok/from_mcu.raw'" in cmd, cmd
    assert "[ -e '/tmp/my tap/session-tok/from_mcu.raw' ]" in cmd, cmd
    # 字节数也要回传，否则边界截断拦不住（见 test_truncation_on_a_base64_boundary…）
    assert "N=$_tt_n" in cmd, cmd


# ---------------------------------------------------------------------------
# P1-3：本轮关联标识
# ---------------------------------------------------------------------------

def test_session_dir_is_what_gets_read():
    """有 token 时读的是 `<log_dir>/session-<token>`，不是父目录。"""
    ctx = _Ctx({"from_mcu.raw": _odom()}, log_dir="/tmp/tap",
               session_token="tok9")
    result = check.run(ctx)

    fetches = [c for c in ctx.remote.commands if "head -c" in c]
    assert fetches, "没发出取数命令"
    assert all("'/tmp/tap/session-tok9/" in c for c in fetches), fetches
    # 会话标签要跟着结果走，报告读者能对上是哪一轮
    assert _measure(result, "采集会话").value == "session-tok9"


def test_directory_from_another_session_is_refused():
    """P1-3 场景 7：目录不属于本轮 → 报归属不明，且**不读**。"""
    ctx = _Ctx({"from_mcu.raw": _odom()}, log_dir="/tmp/tap",
               session_token="thisround", cfg_token="lastround")
    result = check.run(ctx)

    assert result.status is Status.FAIL
    assert "归属不明" in result.summary, result.summary
    assert "链路正常" not in result.summary
    # 关键：一条取数命令都不能发 —— 不静默读别人的数据。
    assert not [c for c in ctx.remote.commands if "head -c" in c], \
        ctx.remote.commands


def test_suspicious_token_is_refused_as_ownership_unclear():
    """token 拼不出 `session-<token>` 形态 → 同样报归属不明。"""
    ctx = _Ctx({"from_mcu.raw": _odom()}, log_dir="/tmp/tap",
               session_token="a b")
    result = check.run(ctx)

    assert result.status is Status.FAIL
    assert "归属不明" in result.summary, result.summary
    assert not [c for c in ctx.remote.commands if "head -c" in c]


def test_attach_mode_labels_itself_as_not_a_session():
    """两边都没 token（attach）：读 log_dir 本身，但不能谎称是「本轮会话」。"""
    result = _run({"from_mcu.raw": _odom(), "to_mcu.raw": _odom()})

    label = _measure(result, "采集会话").value
    assert "attach" in label, label
    assert "session-" not in label, label


# ---------------------------------------------------------------------------
# P1-3：tools/tap_probe.py 的取回共用同一实现
# ---------------------------------------------------------------------------

def _tap_probe_module():
    import importlib.util
    from pathlib import Path

    source = Path(__file__).resolve().parent.parent / "tools" / "tap_probe.py"
    spec = importlib.util.spec_from_file_location("tap_probe_p13", source)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_tap_probe_shares_the_same_fetch_path():
    """手动工具必须复用 fetch_raw：两边各写一份会一边修一边没修。"""
    probe = _tap_probe_module()
    assert probe.fetch_raw is check.fetch_raw


class TestTapProbeDirGuard:
    """`--dir` 是手动给的，但它也会进 `rm -rf`。"""

    def test_capture_dirs_are_removable(self):
        probe = _tap_probe_module()
        for path in ("/tmp/tap", "/tmp/tap_v2", "/tmp/tap/session-abc123"):
            assert probe.removable_capture_dir(path), path

    def test_non_capture_dirs_are_not_removable(self):
        probe = _tap_probe_module()
        for path in ("/", "/home/sunrise", "/tmp", "/etc", ""):
            assert not probe.removable_capture_dir(path), path

    def test_env_exports_quote_values_with_spaces(self):
        """`export KEY=/tmp/my tap` 会把变量截成 `/tmp/my`。"""
        from tests._fixtures import get_profile

        probe = _tap_probe_module()
        prefix = probe.env_exports(get_profile(),
                                   {"TIANRACER_BASE_PORT": "/dev/pts/1"})
        assert "export TIANRACER_BASE_PORT='/dev/pts/1'" in prefix, prefix
        assert "export TIANRACER_BASE_PORT=/dev/pts/1" not in prefix, prefix


# ---------------------------------------------------------------------------
# 上行空白要报出来
# ---------------------------------------------------------------------------

def test_downlink_only_flags_missing_uplink():
    """下行有帧、上行完全空白：不能判 PASS，也不能报「链路正常」。

    2026-12-10 审查 P1-2：旧实现把「下行活着」直接当成「链路正常」并判
    PASS。但上行完全缺失时底盘节点可能根本没连到 pty —— 车不会动，
    这是只能靠上行才能发现的问题。现在降为 WARN 并明确「仅下行」。
    """
    result = _run({"from_mcu.raw": _odom() + _imu()})

    assert result.status is Status.WARN
    assert "上行告警" in _names(result)
    assert _measure(result, "链路方向").value == "仅下行"
    assert "链路正常" not in result.summary


def test_both_directions_healthy_has_no_uplink_warning():
    result = _run({"from_mcu.raw": _odom() + _imu(),
                   "to_mcu.raw": _odom()})

    assert result.status is Status.PASS
    assert "上行告警" not in _names(result)
    assert "上行无可解析帧" not in result.summary
    assert _measure(result, "链路方向").value == "双向"


# ---------------------------------------------------------------------------
# 报告可读性
# ---------------------------------------------------------------------------

def test_type_breakdown_is_compact_not_raw_dict():
    """类型分布要拼成短文本，不能把整个 dict 塑进 note。"""
    result = _run({"from_mcu.raw": _odom() + _imu() + _voltage(11.7)})
    note = _measure(result, "下行帧数").note

    assert "{" not in note and "'" not in note
    assert "ODOM_RESPONSE×" in note
    assert len(note) <= 80


# ---------------------------------------------------------------------------
# SKIP 文案必须指向真实存在的东西（Round 13 审查 R13-1）
# ---------------------------------------------------------------------------
#
# 曾经的缺陷：补丁从 `tianracer_core-serial-tap.patch` 改成
# `tianbot_core-01-raw-mode.patch` + `tianbot_core-02-serial-tap.patch`，
# 环境变量从 `TIANRACER_TAP_DIR` 改成 `TIANBOT_TAP_DIR`，但 SKIP 文案没跟上。
# 而这是**全仓唯一一处**告诉用户怎么开启第 20 项的地方 —— 用户照做
# `patch` 找不到文件、环境变量设了不生效，只能认为软件坏了。
#
# 当时 433 条测试没有一条覆盖这个方向，所以它能一直错下去。


class TestSkipHintIsActionable:
    """SKIP detail 里的每个具体指引都必须在仓库里成立。"""

    @staticmethod
    def _repo_root():
        from pathlib import Path
        return Path(__file__).resolve().parent.parent

    def test_patch_dir_has_numbered_patches_in_order(self):
        """补丁目录必须有 01、02 且按编号顺序，文案说的「01 → 02」才成立。"""
        d = self._repo_root() / check.TAP_PATCH_DIR
        assert d.is_dir(), f"{check.TAP_PATCH_DIR} 不存在"
        patches = sorted(p.name for p in d.glob("*.patch"))
        assert patches, f"{check.TAP_PATCH_DIR} 下没有补丁"
        # 文件名形如 tianbot_core-01-raw-mode.patch，编号在中间
        assert "-01-" in patches[0] or patches[0].startswith("01"), \
            f"首个补丁编号不是 01：{patches[0]}"
        if len(patches) > 1:
            assert "-02-" in patches[1] or patches[1].startswith("02"), \
                f"第二个补丁编号不是 02：{patches[1]}"

    def test_env_var_name_matches_patch_and_readme(self):
        """环境变量名要在补丁本体与 README 里一致。

        只改 Python 常量而没改车端补丁，用户设了变量也不会生效。
        """
        root = self._repo_root()
        var = check.TAP_ENV_VAR

        readme = (root / check.TAP_PATCH_DIR / "README.md").read_text(encoding="utf-8")
        assert var in readme, f"{check.TAP_PATCH_DIR}/README.md 没提到 {var}"

        # 车端补丁里应出现同一个名字（getenv 的参数）
        patched = False
        for p in (root / check.TAP_PATCH_DIR).glob("*.patch"):
            text = p.read_text(encoding="utf-8", errors="replace")
            if f'getenv("{var}")' in text:
                patched = True
                break
        assert patched, f"没有任何补丁读取 ${var}"

    def test_old_names_are_gone(self):
        """旧名不该残留在用户可见文案里。"""
        detail = _run({}, enabled=False).detail or ""
        assert "TIANRACER_TAP_DIR" not in detail, "文案还在用旧变量名"
        assert "tianracer_core-serial-tap" not in detail, "文案还在引用不存在的补丁"

    def test_skip_detail_mentions_correct_package(self):
        """必须说清补丁装在 tianbot_core，不是 tianracer_core。"""
        detail = _run({}, enabled=False).detail or ""
        assert "tianbot_core" in detail
        assert "-p1" in detail, "没提醒用 -p1，用户可能用 -p0 直接失败"

    def test_detail_survives_missing_patch_dir(self):
        """打包产物可能不带 docs/。文案生成不能因此抛异常。"""
        result = _run({}, enabled=False)
        assert result.status is Status.SKIP
        assert result.detail  # 非空


    def test_docs_do_not_present_old_var_name_as_current(self):
        """docs/ 下不得把旧变量名当现行用法写。

        只在明确的历史叙述（「以前 / 曾 / 改成 / 旧」）里允许出现。
        实测抓到过 ADR-0004:77 写「不设 `TIANRACER_TAP_DIR`」——
        用户读 ADR 会设错变量，而 SKIP 文案与 README 都已经改了。
        """
        root = self._repo_root()
        historical = ("以前", "曾", "改成", "旧", "历史", "原", "removed", "renamed")
        offenders = []
        for path in sorted((root / "docs").rglob("*.md")):
            for line_no, line in enumerate(
                    path.read_text(encoding="utf-8").splitlines(), 1):
                for stale in ("TIANRACER_TAP_DIR", "tianracer_core-serial-tap"):
                    if stale in line and not any(h in line for h in historical):
                        rel = str(path.relative_to(root)).replace("\\", "/")
                        offenders.append(f"{rel}:{line_no} 把 {stale} 写成现行用法")
        assert not offenders, "；".join(offenders)
