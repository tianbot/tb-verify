"""协议层解析测试。

核心目的不是「证明代码能跑」，而是「证明帧长公式与 C 侧 buildCmd 一致」。
其他地方写错还能改，帧长差一个字节就是全线解析失败。

⚠️ 自洽测试（build_frame → FrameParser）只能证明本模块内部一致，
   不能证明与真实下位机一致。真实一致性要靠实车抓包，见
   test_frame_length_matches_buildcmd 的注释。
"""
import struct

import pytest

from core.protocol import (
    HEAD,
    HEADER_LEN,
    LEN_TO_TOTAL,
    FrameParser,
    ParseStats,
    build_frame,
    compute_bcc,
    iter_frames,
    pack_type_name,
)

VOLTAGE = 0xC001
HEART_BEAT = 0x0000
IMU = 0x8003
ODOM = 0x8000


# ---------------------------------------------------------------------------
# 帧长公式 —— 与 C 侧 buildCmd 对照
# ---------------------------------------------------------------------------

def test_frame_length_matches_buildcmd():
    """逐字节展开 protocol.cpp:buildCmd，与 build_frame 对比。

    C 侧对 payload=b"\\x00\\x00\\x80\\x3f"（float 1.0）、cmd=0xC001：

        buf[0] = 0xAA55 & 0xFF        = 0x55
        buf[1] = (0xAA55 >> 8) & 0xFF = 0xAA
        len    = 2 + 4                = 6
        buf[2] = 6 & 0xFF             = 0x06
        buf[3] = 6 >> 8               = 0x00
        buf[4] = 0xC001 & 0xFF        = 0x01
        buf[5] = 0xC001 >> 8          = 0xC0
        buf[6..9]  = payload
        buf[10]    = bcc = XOR(buf[4..9])

    总长 11 字节，而 len 字段是 6 → 总长 = len + 5。这就是 LEN_TO_TOTAL。

    如果将来实车抓包发现 bcc 大面积校验失败，优先回来改 LEN_TO_TOTAL。
    """
    payload = struct.pack("<f", 1.0)
    expected = bytes([0x55, 0xAA, 0x06, 0x00, 0x01, 0xC0]) + payload
    bcc = 0x01 ^ 0xC0
    for byte in payload:
        bcc ^= byte
    expected += bytes([bcc & 0xFF])

    assert build_frame(VOLTAGE, payload) == expected
    assert len(expected) == 11
    assert LEN_TO_TOTAL + 6 == 11


def test_bcc_excludes_head_and_len():
    """bcc 只覆盖 pack_type 与 payload —— C 侧从 buf[4] 开始 XOR。"""
    payload = b"\x01\x02\x03"
    # 手工算：0x0001 低字节 ^ 高字节 ^ 01 ^ 02 ^ 03
    assert compute_bcc(0x0001, payload) == (0x01 ^ 0x00 ^ 0x01 ^ 0x02 ^ 0x03)
    # 换 pack_type 高字节应该改变 bcc
    assert compute_bcc(0x0101, payload) != compute_bcc(0x0001, payload)


# ---------------------------------------------------------------------------
# 基本解析
# ---------------------------------------------------------------------------

def test_single_frame_roundtrip():
    payload = struct.pack("<f", 12.34)
    data = build_frame(VOLTAGE, payload)
    frames = list(iter_frames(data))

    assert len(frames) == 1
    f = frames[0]
    assert f.pack_type == VOLTAGE
    assert f.name == "Voltage_RESPONSE"
    assert f.payload == payload
    assert f.bcc_ok is True
    assert f.raw == data
    assert f.voltage() == pytest.approx(12.34, abs=1e-4)


def test_multiple_frames_in_one_chunk():
    parts = [build_frame(HEART_BEAT), build_frame(VOLTAGE, struct.pack("<f", 11.5))]
    frames = list(iter_frames(b"".join(parts)))
    assert [f.name for f in frames] == ["HEART_BEAT", "Voltage_RESPONSE"]
    assert frames[1].voltage() == pytest.approx(11.5)


def test_half_frame_waits_for_rest():
    """半帧不能被丢掉，也不能提前吐出来。"""
    data = build_frame(VOLTAGE, struct.pack("<f", 12.0))
    parser = FrameParser()

    first = parser.feed(data[:5])
    assert first == []
    assert parser.pending == 5

    rest = parser.feed(data[5:])
    assert len(rest) == 1
    assert rest[0].bcc_ok is True
    assert parser.pending == 0


def test_byte_by_byte_feed():
    """逐字节喂也要能拼出来 —— 串口读到的不保证是整帧。"""
    data = build_frame(VOLTAGE, struct.pack("<f", 9.9))
    parser = FrameParser()
    got = []
    for i in range(len(data)):
        got.extend(parser.feed(data[i:i + 1]))
    assert len(got) == 1
    assert got[0].voltage() == pytest.approx(9.9, abs=1e-4)


# ---------------------------------------------------------------------------
# 错误场景 —— 这些才是真实串口会遇到的情况
# ---------------------------------------------------------------------------

def test_bcc_error_is_reported_not_dropped():
    """bcc 错的帧要吐出来并标记，不能静默丢弃。

    静默丢弃会让「线路噪声」这个诊断信息消失，
    最后只剩一句「没收到数据」。
    """
    data = bytearray(build_frame(VOLTAGE, struct.pack("<f", 12.0)))
    data[-1] ^= 0xFF          # 破坏 bcc
    frames = list(iter_frames(bytes(data)))

    assert len(frames) == 1
    assert frames[0].bcc_ok is False
    assert frames[0].name == "Voltage_RESPONSE"


def test_garbage_prefix_is_dropped():
    stats = ParseStats()
    data = b"\xde\xad\xbe\xef" + build_frame(VOLTAGE, struct.pack("<f", 12.0))
    frames = list(iter_frames(data, stats))

    assert len(frames) == 1
    assert frames[0].bcc_ok is True
    assert stats.dropped_bytes == 4


def test_oversized_length_is_rejected():
    """畸形 len 不能让解析器去分配巨量内存。"""
    stats = ParseStats()
    # len = 0xFFFF，合法头部但长度离谱
    bad = HEAD + b"\xff\xff" + b"\x01\xc0" + b"\x00" * 8
    frames = list(iter_frames(bad, stats))

    assert frames == []
    assert stats.length_errors >= 1


def test_tiny_length_is_rejected():
    """len < 2 的帧在物理上不可能，属于伪包头。"""
    stats = ParseStats()
    bad = HEAD + b"\x00\x00" + b"\x00\x00" + b"\x00" * 4
    frames = list(iter_frames(bad, stats))
    assert frames == []
    assert stats.length_errors >= 1


def test_fake_head_inside_payload_resyncs():
    """payload 里恰好出现 55 AA 时，若前面的帧头被破坏，需要能重新对齐。

    这里构造：一个坏帧头 + 一个完整好帧。解析器丢字节后应能找到好帧。
    """
    good = build_frame(VOLTAGE, struct.pack("<f", 8.8))
    # 前面塞一个看起来像包头但长度非法的片段
    noise = bytes([0x55, 0xAA, 0xFF, 0xFF])
    frames = list(iter_frames(noise + good))

    ok_frames = [f for f in frames if f.bcc_ok]
    assert len(ok_frames) == 1
    assert ok_frames[0].voltage() == pytest.approx(8.8, abs=1e-4)


# ---------------------------------------------------------------------------
# 解码
# ---------------------------------------------------------------------------

def test_voltage_decode():
    frames = list(iter_frames(build_frame(VOLTAGE, struct.pack("<f", 12.1))))
    assert frames[0].decode()["values"][0] == pytest.approx(12.1, abs=1e-4)


def test_voltage_wrong_payload_length_returns_none():
    """payload 长度不对时 voltage() 返回 None，不能瞎解。"""
    frames = list(iter_frames(build_frame(VOLTAGE, b"\x00\x00")))
    assert frames[0].voltage() is None
    assert frames[0].decode() is None


def test_odom_decode():
    payload = struct.pack("<10f", *[float(i) for i in range(10)])
    frames = list(iter_frames(build_frame(ODOM, payload)))
    values = frames[0].decode()["values"]
    assert values[0] == 0.0
    assert values[9] == 9.0


def test_imu_decode():
    payload = struct.pack("<10f", *[0.5] * 10)
    frames = list(iter_frames(build_frame(IMU, payload)))
    assert len(frames[0].decode()["values"]) == 10


def test_heartbeat_has_no_decoder():
    """心跳没有独立结构体，decode 返回 None 但不报错。"""
    frames = list(iter_frames(build_frame(HEART_BEAT)))
    assert frames[0].name == "HEART_BEAT"
    assert frames[0].decode() is None


# ---------------------------------------------------------------------------
# 统计与诊断
# ---------------------------------------------------------------------------

def test_stats_counts_by_type():
    stats = ParseStats()
    data = (
        build_frame(HEART_BEAT)
        + build_frame(HEART_BEAT)
        + build_frame(VOLTAGE, struct.pack("<f", 12.0))
    )
    list(iter_frames(data, stats))
    d = stats.as_dict()

    assert d["frames"] == 3
    assert d["bcc_ok"] == 3
    assert d["by_type"]["HEART_BEAT"] == 2
    assert d["by_type"]["Voltage_RESPONSE"] == 1


def test_unknown_type_is_counted_not_crashed():
    """固件比软件新时会出现未知包类型，不能崩。"""
    stats = ParseStats()
    frames = list(iter_frames(build_frame(0x7777, b"\x01\x02"), stats))

    assert len(frames) == 1
    assert frames[0].name == "UNKNOWN_0x7777"
    assert stats.unknown_types == 1


def test_pack_type_name_known():
    assert pack_type_name(0xC001) == "Voltage_RESPONSE"
    assert pack_type_name(0x8003) == "IMU_REPONSE"
    assert pack_type_name(0x1234) == "UNKNOWN_0x1234"


def test_stats_survives_truncated_stream():
    """日志被截断（比如进程被 kill）时不能抛异常。

    2026-12-10 审查 P1-1：旧实现把截断的尾巴**静默留在缓冲里**（没人再读，
    等于丢了）。现在 iter_frames 会 EOF 收尾，残余字节记进 trailing_bytes。
    """
    data = build_frame(VOLTAGE, struct.pack("<f", 12.0)) + b"\x55\xAA\x06"
    stats = ParseStats()
    frames = list(iter_frames(data, stats))
    # 完整帧解析出来，截断的尾巴被明确丢弃并计数
    assert len(frames) == 1
    assert stats.frames == 1
    # `55 AA 06` 只有 3 字节，连 6 字节包头都不够：记为 trailing_bytes
    assert stats.trailing_bytes == 3
    assert stats.dropped_bytes >= 3


def test_buffer_is_bounded_by_single_frame():
    """缓冲区天然有界：最多留一个不完整帧，长度受 LEN_MAX 约束。

    2026-11-06 审查：这里原本有一条显式的 BUF_MAX 兵仓，
    但实测永远不会触发（`_scan()` 会把能消费的帧全部消费掉）。
    兵仓已删，改成验证这个真实上界。
    """
    from core.protocol import LEN_MAX, LEN_TO_TOTAL

    max_single = LEN_TO_TOTAL + LEN_MAX - 1      # = 4100
    stats = ParseStats()
    parser = FrameParser(stats)
    head = bytes((0x55, 0xAA, 0xFF, 0x0F, 0x00, 0x80))   # 声明 len=4095
    peak = 0
    for _ in range(4000):
        parser.feed(head)
        peak = max(peak, len(parser._buf))
        assert len(parser._buf) <= max_single, (
            f"缓冲 {len(parser._buf)} 超过单帧最大 {max_single}"
        )
    # 确认真的能涨到接近上界，而不是测试本身没跑到
    assert peak > max_single // 2, f"峰值只到 {peak}，用例可能没覆盖到"


def test_large_chunk_is_consumed_immediately():
    """一次喂 200KB 垃圾：必须当场消费完，不留缓冲。"""
    stats = ParseStats()
    parser = FrameParser(stats)
    parser.feed(b"z" * 200000)

    assert len(parser._buf) == 0
    assert stats.dropped_bytes == 200000


# ---------------------------------------------------------------------------
# P1-1（2026-12-10 审查）：bcc 失败不能按收到的长度整段消费
# ---------------------------------------------------------------------------
#
# 旧实现无论 bcc 真假都 `del buf[:total]`。`len` 字段本身也可能被破坏，
# 于是一条「bcc 坏 + 长度被改大但仍合法」的帧会把紧邻其后的好帧一起吞掉；
# 在离线窗口里更糟：残帧压在缓冲里，后面的完整帧永远不出现。
# 下面每条用例都对应审查要求的一个具体场景。


def _corrupt_bcc(frame: bytes) -> bytes:
    """破坏 bcc 字节，其余字节保持原样。"""
    out = bytearray(frame)
    out[-1] ^= 0xFF
    return bytes(out)


def test_good_frame_after_bad_bcc_is_still_extracted():
    """场景 1：坏 bcc 帧后紧跟一个完整好帧 —— 好帧必须被提取出来。"""
    stats = ParseStats()
    parser = FrameParser(stats)

    bad = _corrupt_bcc(build_frame(ODOM, struct.pack("<10f", *([1.0] * 10))))
    good = build_frame(VOLTAGE, struct.pack("<f", 11.70))

    frames = parser.feed(bad + good)

    assert [f.name for f in frames] == ["ODOM_RESPONSE", "Voltage_RESPONSE"]
    assert frames[0].bcc_ok is False
    assert frames[1].bcc_ok is True
    assert frames[1].voltage() == pytest.approx(11.70, abs=1e-4)
    # 坏候选仍然进统计（不是静默丢弃），且不进有效样本
    assert stats.bcc_errors == 1
    assert stats.bcc_ok == 1
    assert stats.by_type["ODOM_RESPONSE"] == 1
    assert "ODOM_RESPONSE" not in stats.by_type_ok
    assert stats.by_type_ok["Voltage_RESPONSE"] == 1
    assert parser.pending == 0


def test_bad_bcc_does_not_consume_declared_length():
    """bcc 失败时只丢最少字节（至少 1），不能按声明长度跳。

    直接证据是下一帧的偏移：旧实现把好帧当成坏帧的尾部一起消费，
    好帧根本不会出现；新实现逐字节重同步，好帧的 offset 正好是
    坏帧的起头位置。
    """
    bad = _corrupt_bcc(build_frame(ODOM, struct.pack("<10f", *([1.0] * 10))))
    good = build_frame(VOLTAGE, struct.pack("<f", 12.0))

    parser = FrameParser(ParseStats())
    frames = parser.feed(bad + good)

    assert len(frames) == 2
    assert frames[1].bcc_ok is True
    assert frames[1].offset == len(bad), (
        f"好帧偏移 {frames[1].offset}，应在 {len(bad)}（坏帧之后）"
    )
    # 字节账必须合上：**有效帧**消费的字节 + 丢弃 + 未成帧 == 输入。
    # 坏候选的 raw 是诊断剖面（供日志回放），它那些字节最终仍被重同步丢弃，
    # 所以不能把坏帧 raw 也算进「已消费」。
    consumed = sum(len(f.raw) for f in frames if f.bcc_ok)
    assert (consumed + parser.stats.dropped_bytes
            + parser.pending) == parser.stats.bytes_in


def test_embedded_head_in_payload_is_not_a_frame_head():
    """场景 2：payload 里含 `0x55 0xAA` 时不能被误当帧头。

    内外层都完整时，只应得到外层那一帧，payload 原样保留。
    """
    payload = b"\x55\xAA" + struct.pack("<8f", *([1.5] * 8))   # 2 + 32 = 34
    data = build_frame(ODOM, payload)
    stats = ParseStats()
    frames = list(iter_frames(data, stats))

    assert len(frames) == 1
    assert frames[0].bcc_ok is True
    assert frames[0].payload == payload
    assert stats.bcc_errors == 0
    assert stats.dropped_bytes == 0


def test_half_frame_payload_containing_head_is_not_split():
    """场景 2（关键）：半包里的载荷不能当新帧头。

    构造一个载荷里就藏着一条「完整好帧」字节的帧，并**只喂一半**。
    若解析器在半包里找帧头，就会提前吐出内层帧，把外层帧撕碎。
    """
    inner = build_frame(VOLTAGE, struct.pack("<f", 11.9))
    # 外层载荷 = 内层完整帧 + 补一字节
    payload = inner + b"\x00"
    outer = build_frame(ODOM, payload)
    # 总长 = 5 + len字段 = 5 + (2 + payload)
    assert len(outer) == LEN_TO_TOTAL + 2 + len(payload)

    parser = FrameParser()
    # 切在载荷中间：内层帧已经完整到齐，但外层还没喂完
    cut = len(outer) - 2
    assert parser.feed(outer[:cut]) == [], "半包里的载荷被误当帧提取了"
    assert parser.pending == cut

    frames = parser.feed(outer[cut:])
    assert len(frames) == 1
    assert frames[0].name == "ODOM_RESPONSE"
    assert frames[0].bcc_ok is True
    assert frames[0].payload == payload


def test_frame_spanning_two_feeds_is_parsed():
    """场景 3：跨块 —— 帧跨在 feed 边界上仍能解析。"""
    data = build_frame(VOLTAGE, struct.pack("<f", 12.34))
    parser = FrameParser()
    got = []

    for cut in range(1, len(data)):
        parser = FrameParser()
        got = parser.feed(data[:cut]) + parser.feed(data[cut:])
        assert len(got) == 1, f"在偏移 {cut} 切块后解析到 {len(got)} 帧"
        assert got[0].bcc_ok is True
        assert got[0].voltage() == pytest.approx(12.34, abs=1e-4)
        assert parser.pending == 0


def test_two_frames_glued_in_one_feed():
    """场景 4：粘连 —— 两帧连在一起一次 feed 能出两帧。"""
    first = build_frame(ODOM, struct.pack("<10f", *([2.0] * 10)))
    second = build_frame(VOLTAGE, struct.pack("<f", 11.2))
    parser = FrameParser()

    frames = parser.feed(first + second)

    assert [f.name for f in frames] == ["ODOM_RESPONSE", "Voltage_RESPONSE"]
    assert all(f.bcc_ok for f in frames)
    assert frames[1].voltage() == pytest.approx(11.2, abs=1e-4)
    assert parser.pending == 0


def test_corrupted_length_field_does_not_swallow_next_frame():
    """场景 5：长度字段被破坏（但仍在合法范围内）时不吞掉后一帧。"""
    odom = bytearray(build_frame(ODOM, struct.pack("<10f", *([1.0] * 10))))
    assert len(odom) == 47
    odom[2] = 0x34             # len 42 -> 52（合法），声明总长 57
    good = build_frame(VOLTAGE, struct.pack("<f", 11.8))

    stats = ParseStats()
    parser = FrameParser(stats)
    frames = parser.feed(bytes(odom) + good)

    good_frames = [f for f in frames if f.bcc_ok]
    assert len(good_frames) == 1, f"好帧被吞掉了：{[(f.name, f.bcc_ok) for f in frames]}"
    assert good_frames[0].name == "Voltage_RESPONSE"
    assert good_frames[0].voltage() == pytest.approx(11.8, abs=1e-4)
    assert stats.bcc_errors >= 1
    assert stats.by_type_ok == {"Voltage_RESPONSE": 1}


def test_corrupted_length_shrunk_still_finds_next_frame():
    """长度被改小（仍合法）时同理：后面的好帧必须还能找到。"""
    odom = bytearray(build_frame(ODOM, struct.pack("<10f", *([1.0] * 10))))
    odom[2] = 0x06             # len 42 -> 6，声明总长 11（只覆盖头部）
    good = build_frame(VOLTAGE, struct.pack("<f", 12.2))

    stats = ParseStats()
    frames = list(iter_frames(bytes(odom) + good, stats))

    good_frames = [f for f in frames if f.bcc_ok]
    assert len(good_frames) == 1
    assert good_frames[0].voltage() == pytest.approx(12.2, abs=1e-4)
    assert stats.bcc_errors >= 1


def test_finalize_reports_truncated_half_frame():
    """场景 6：EOF 收尾 —— 半帧残余被明确记录，而非静默丢弃。"""
    full = build_frame(VOLTAGE, struct.pack("<f", 12.0))
    half = full[:6]            # 只到包头，声明总长 11

    stats = ParseStats()
    parser = FrameParser(stats)
    assert parser.feed(half) == []
    assert parser.pending == 6

    rest = parser.finalize()

    assert rest == []
    assert parser.pending == 0, "收尾后不应再留缓冲"
    assert stats.truncated_frames == 1, "截断的候选没被记录"
    assert stats.trailing_bytes == 6, "残余字节没被记录"
    assert stats.dropped_bytes == 6
    # 幂等：再收一次不会重复计数
    assert parser.finalize() == []
    assert stats.truncated_frames == 1


def test_finalize_recovers_frame_buried_by_bad_length():
    """EOF 收尾的关键后果：被残帧“压住”的完整帧必须被救出。

    审查方报的就是这个：离线窗口结束时，后面完整帧永远留在缓冲。
    """
    odom = bytearray(build_frame(ODOM, struct.pack("<10f", *([1.0] * 10))))
    odom[2] = 0xF0             # 声明 len=240 -> 总长 245，远大于实际 47
    good = build_frame(VOLTAGE, struct.pack("<f", 11.65))

    stats = ParseStats()
    parser = FrameParser(stats)
    assert parser.feed(bytes(odom) + good) == []   # 实时视角：还在等 245 字节
    assert parser.pending == len(odom) + len(good)

    frames = parser.finalize()

    assert len(frames) == 1, f"收尾后仍未提取出被埋的好帧：{frames}"
    assert frames[0].bcc_ok is True
    assert frames[0].voltage() == pytest.approx(11.65, abs=1e-4)
    assert stats.truncated_frames == 1
    assert stats.trailing_bytes > 0
    assert parser.pending == 0


def test_iter_frames_finalizes_so_tail_is_not_silently_lost():
    """iter_frames（日志回放）必须自带 EOF 收尾。"""
    odom = bytearray(build_frame(ODOM, struct.pack("<10f", *([1.0] * 10))))
    odom[2] = 0xF0
    good = build_frame(VOLTAGE, struct.pack("<f", 11.9))
    stats = ParseStats()

    frames = list(iter_frames(bytes(odom) + good, stats))

    assert [f.name for f in frames] == ["Voltage_RESPONSE"]
    assert stats.truncated_frames == 1


def test_length_errors_and_bad_candidates_are_counted_separately():
    """统计口径：长度非法 vs bcc 失败是两种诊断，不能混算。"""
    stats = ParseStats()
    # 长度非法（> LEN_MAX）的伪包头：逐字节重扫后丢弃
    data = bytes([0x55, 0xAA, 0xFF, 0xFF]) + _corrupt_bcc(
        build_frame(ODOM, struct.pack("<10f", *([1.0] * 10))))
    frames = list(iter_frames(data, stats))

    assert [f.bcc_ok for f in frames] == [False]
    assert stats.length_errors >= 1
    assert stats.bcc_errors == 1
    assert stats.dropped_bytes > 0
