"""下位机协议解析 —— 纯函数，无 IO，可单测。

协议来自 `tianbot_core`：

    struct protocol_pack {
        uint16_t head;       // 0xAA55，线上字节 55 AA
        uint16_t len;        // data len + 2（pack_type 占 2 字节）
        uint16_t pack_type;
        uint8_t  data[];     // 末字节是 bcc
    };

建帧逻辑见 `protocol.cpp:buildCmd`：

    head(2) + len(2) + pack_type(2) + payload(len-2) + bcc(1)

    总帧长 = 5 + len
    bcc    = XOR(pack_type 低字节, 高字节, payload...)   —— 不含 head 与 len

⚠️ 帧长公式 `5 + len` 是从 buildCmd 的写入顺序推出来的，尚未用真实
串口帧验证过。第一次上真车抓包时必须核对：如果 bcc 校验大面积失败，
优先怀疑这里差一个字节。核对方法见 `tests/test_protocol.py` 里的
`test_frame_length_matches_buildcmd`。

本模块不依赖 rospy、不依赖 pyserial，只吃 bytes。这样上位机可以在
离线状态下解析从车上取回的日志。

坏帧不按声明长度整段消费（2026-12-10 审查 P1-1）
---------------------------------------------
`len` 字段本身也可能被破坏。若 bcc 校验失败就直接 `del buf[:total]`，一条
「长度被改大但仍合法」的坏帧会把紧邻其后的好帧一起吞掉；在离线窗口里更糟：
残帧会一直留在缓冲里，后面的完整帧永远不出现。现在的规则是：

  - bcc 失败 → 只丢 1 字节重新对齐，由后续扫描重新找帧头；
  - 坏候选仍然记进 `ParseStats`（`bcc_errors` / `by_type`），不静默消失；
  - 半帧**不往载荷里找帧头** —— 正常半包的 payload 里完全可能正好有
    `55 AA`，把它当新帧会把半包撕碎。只有「帧头 + 长度合法 + 整帧可用」
    三条同时成立才去校验 bcc；
  - 离线场景必须调用 `FrameParser.finalize()` 收尾（见下）。

EOF 收尾
--------
实时串口不需要 EOF —— 数据还会来。离线日志不同：`head -c` 截断、进程被 kill、
文件本身不完整，都会让缓冲里留下一条「声明长度大于实际字节数」的残帧。
`finalize()` 是显式收尾入口：放弃凑不齐的残帧（记 `truncated_frames`），
继续找它后面**已经完整**的帧，最后把连包头都不够的尾巴记进 `trailing_bytes`。
离线窗口用完缓冲后必须调用，否则尾部帧永远不出现。
"""
from __future__ import annotations

import struct
from dataclasses import dataclass, field
from typing import Dict, Iterator, List, Optional

# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------

HEAD_LO = 0x55
HEAD_HI = 0xAA
HEAD = bytes((HEAD_LO, HEAD_HI))
# 单个 0x55：流末尾可能只来了半个包头，留着等下一块
HEAD_LO_BYTES = bytes((HEAD_LO,))

# 固定头长度：head(2) + len(2) + pack_type(2)
HEADER_LEN = 6
# len 字段到总帧长的偏移：总长 = 5 + len
LEN_TO_TOTAL = 5
# len 最小值：pack_type(2) + 至少 0 字节 payload
LEN_MIN = 2
# len 上限。防止一个错乱的长度字段让我们去分配 GB 级内存。
# 当前固件实测见到的最大帧是 47 字节（ODOM/IMU，len=42）；
# 按 _FLOAT_COUNTS 表定义，ODOM_V2_RESPONSE 是 payload 48 → len=50 → 总长 55，
# 给足余量到 4096 足够，超出的直接判为坏帧。
LEN_MAX = 4096

# 不需要额外的缓冲区上限。
#
# 2026-11-06 审查：原先写过 BUF_MAX = 4 * (LEN_TO_TOTAL + LEN_MAX)，
# 但那个分支**永远不可达** —— `_scan()` 每次都会把能消费的帧全部消费掉，
# 缓冲区里最多只留一个不完整帧，其长度被 LEN_MAX 约束在
# LEN_TO_TOTAL + LEN_MAX - 1 = 4100 字节内，远小于 BUF_MAX。
# 实测（反复喂伪帧头）：峰值 4098，从未超过 4100。
# 留着它只会给人「已经有兵仓」的错觉，已移除。

# 包类型 → 名称。值来自 protocol.h 的枚举顺序（0x4000/0x8000/0xC000 显式给定）
PACK_TYPES: Dict[int, str] = {
    0x0000: "HEART_BEAT",
    0x0001: "CMD_VEL",
    0x0002: "ACKMAN_VEL",
    0x0003: "SET_ROVER_MOTION_MODE",
    0x4000: "DEBUG",
    0x8000: "ODOM_RESPONSE",
    0x8001: "UWB_RESPONSE",
    0x8002: "HEART_BEAT_RESPONSE",
    0x8003: "IMU_REPONSE",
    0x8004: "ODOM_V2_RESPONSE",
    0xC000: "DEBUG_RESPONSE",
    0xC001: "Voltage_RESPONSE",
}

# payload 里的 float 个数（权威来源）。按 protocol.h 的结构体定义数出来：
#   voltage     { float Battery_voltage }                        → 1
#   ackermann_cmd { float steering_angle; float speed }           → 2
#   imu_feedback { quaternion(4); vector3(3); vector3(3) }        → 10
#   odom        { pose{vector3(3), yaw(1)}; twist(6) }            → 10
#   odom_v2     { pose_v2{vector3(3), rpy(3)}; twist(6) }         → 12
#   uwb         { float x_m; float y_m; float yaw }               → 3
_FLOAT_COUNTS: Dict[str, int] = {
    "Voltage_RESPONSE": 1,
    "ACKMAN_VEL": 2,
    "IMU_REPONSE": 10,      # quat(4) + linear_acc(3) + angular_vel(3)
    "ODOM_RESPONSE": 10,    # pose(4) + twist(6)
    "ODOM_V2_RESPONSE": 12, # pose_v2(6) + twist(6)
    "UWB_RESPONSE": 3,
}


def pack_type_name(value: int) -> str:
    """包类型值 → 可读名。未知值返回 `UNKNOWN_0xNNNN`，不抛异常。"""
    return PACK_TYPES.get(value, f"UNKNOWN_0x{value:04X}")


def compute_bcc(pack_type: int, payload: bytes) -> int:
    """按 protocol.cpp 的算法算 bcc。

    C 侧从 buf[4] 开始 XOR，buf[4:6] 正是 pack_type 的小端两字节。
    所以等价于 XOR(pack_type_lo, pack_type_hi, payload...)。
    """
    bcc = (pack_type & 0xFF) ^ ((pack_type >> 8) & 0xFF)
    for byte in payload:
        bcc ^= byte
    return bcc & 0xFF


@dataclass
class Frame:
    """一帧解析结果。raw 保留原始字节，便于日志回放与排查。"""

    pack_type: int
    payload: bytes
    bcc: int
    bcc_ok: bool
    raw: bytes
    offset: int = 0

    @property
    def name(self) -> str:
        return pack_type_name(self.pack_type)

    def decode(self) -> Optional[dict]:
        """按已知结构体解包 payload。

        未知类型或长度不符时返回 None —— 调用方据此区分
        「收到了但解不开」和「压根没收到」。
        """
        count = _FLOAT_COUNTS.get(self.name)
        if count is not None:
            need = 4 * count
            if len(self.payload) != need:
                return None
            return {"values": list(struct.unpack(f"<{count}f", self.payload))}
        if self.name == "SET_ROVER_MOTION_MODE":
            if len(self.payload) != 4:
                return None
            return {"mode": struct.unpack("<I", self.payload)[0]}
        return None

    def voltage(self) -> Optional[float]:
        """电压帧专用取值。非电压帧或结构不符返回 None。"""
        if self.name != "Voltage_RESPONSE" or len(self.payload) != 4:
            return None
        return struct.unpack("<f", self.payload)[0]


@dataclass
class ParseStats:
    """解析过程的健康度统计。

    这张表是「为什么没数据」的诊断依据：
      - 只有 tx 没有 rx        → 下位机没回
      - 某类型 rx 计数为 0      → 该功能下位机不支持
      - bcc_errors 高          → 线路噪声或帧长公式不对
      - unknown_types 高       → 固件版本比软件新，包类型表要更新

    **有效样本与诊断统计是两回事**（2026-12-10 审查 P1-2）：

      - `by_type_ok` 只统计 `bcc_ok=True` 的帧 —— 它是「有效样本」的唯一
        来源。电压等数值判定只能用它（或直接用 Frame.bcc_ok 过滤后的帧）；
      - `by_type` / `bcc_errors` 是诊断 —— 包含 bcc 校验失败的坏候选，
        用来解释「为什么没拿到有效样本」，不能拿来当数据用。

    两者都放在这里，是为了让调用方**没得选**：要数值就得显式去取带 `_ok`
    的那张表，不会顺手把坏帧算进去。
    """

    frames: int = 0            # 完整候选帧数，含 bcc 校验失败的（诊断）
    bcc_ok: int = 0            # 通过 bcc 的帧数 = 有效样本数
    bcc_errors: int = 0        # bcc 校验失败的候选数（重同步可能放大，见 FrameParser）
    length_errors: int = 0     # len 字段非法（<LEN_MIN 或 >LEN_MAX）的候选数
    unknown_types: int = 0
    bytes_in: int = 0
    dropped_bytes: int = 0     # 帧同步/重同步/EOF 收尾时丢弃的字节总数
    truncated_frames: int = 0  # EOF 收尾时因「声明长度凑不齐」被放弃的候选数
    trailing_bytes: int = 0    # EOF 收尾时丢弃的残余字节总数（含重同步丢弃，不静默）
    by_type: Dict[str, int] = field(default_factory=dict)      # 全部候选（含坏帧）
    by_type_ok: Dict[str, int] = field(default_factory=dict)   # 只有有效帧

    def record(self, frame: Frame) -> None:
        self.frames += 1
        name = frame.name
        self.by_type[name] = self.by_type.get(name, 0) + 1
        if frame.bcc_ok:
            self.bcc_ok += 1
            self.by_type_ok[name] = self.by_type_ok.get(name, 0) + 1
        else:
            self.bcc_errors += 1
        if frame.pack_type not in PACK_TYPES:
            self.unknown_types += 1

    def as_dict(self) -> dict:
        return {
            "frames": self.frames,
            "bcc_ok": self.bcc_ok,
            "bcc_errors": self.bcc_errors,
            "length_errors": self.length_errors,
            "unknown_types": self.unknown_types,
            "bytes_in": self.bytes_in,
            "dropped_bytes": self.dropped_bytes,
            "truncated_frames": self.truncated_frames,
            "trailing_bytes": self.trailing_bytes,
            "by_type": dict(sorted(self.by_type.items())),
            "by_type_ok": dict(sorted(self.by_type_ok.items())),
        }


class FrameParser:
    """流式帧解析器。喂任意长度的 bytes，吐出完整的 Frame。

    设计要点：
      - 半帧留在缓冲里等下一次 feed，不会丢
      - 找不到包头时逐字节前移，并把丢弃量记进 stats
      - bcc 错帧仍然吐出（bcc_ok=False），由调用方决定是否计数使用
        —— 不静默丢弃，否则「线路噪声」这个信息就消失了
      - **bcc 错的候选不按声明长度整段消费**：

        声明长度本身也可能被破坏。旧实现无论 bcc 真假都 `del buf[:total]`，
        于是「坏 bcc + 被改大的合法 len」会把紧随其后的好帧一起吞掉；
        何况它还是个假帧头时，更不该按它的声明长度跳。
        现实现只丢 1 字节重新对齐，让后续扫描重新找帧头。

        同一个坏候选会因逐字节重扫而被反复命中（它的载荷里可能还有
        `55 AA`），所以用一个「已报坏区间」`_bad_span_until` 去重：
        区间内再校验失败的候选不重复计数；一旦某个候选 bcc 通过，
        说明已重新同步，区间作废。

      - **半帧不往载荷里找帧头**：正常半包的 payload 里完全可以正好有
        `55 AA`（float 的字节、位姿数据都可能命中）。所以只有
        「帧头 + 长度合法 + 整帧字节已到齐」三条同时成立才去校验 bcc；
        凑不齐就返回 None 等数据，不在半包内部扫候选。
        只有 EOF 收尾（`finalize()`）才放弃这个假设。
    """

    def __init__(self, stats: Optional[ParseStats] = None):
        self._buf = bytearray()
        self.stats = stats if stats is not None else ParseStats()
        # 已从缓冲区离开的字节数（消费 + 丢弃）。它同时是「缓冲区首字节
        # 在输入流里的绝对偏移」，Frame.offset 与坏区间去重都用它。
        self._consumed = 0
        # 已报过坏候选的声明区间末端（流绝对偏移）。落在它之前的失败候选
        # 视为同一个坏帧被重复命中，不再计数。重新同步（bcc 通过）后清零。
        self._bad_span_until = 0

    def feed(self, chunk: bytes) -> List[Frame]:
        self.stats.bytes_in += len(chunk)
        self._buf.extend(chunk)
        out: List[Frame] = []
        while True:
            frame = self._scan(final=False)
            if frame is None:
                break
            out.append(frame)
        # 不设额外上限：见文件头关于「不需要缓冲区上限」的注释。
        # 单个不完整帧已被 LEN_MAX 约束在 4101 字节内。
        return out

    def finalize(self) -> List[Frame]:
        """EOF 收尾 —— 离线窗口用完缓冲后**必须**调用。

        实时串口没有 EOF 概念，所以 `feed()` 永远不会放弃一段凑不齐的候选；
        但离线日志会：`head -c` 截断、进程被 kill、文件本身不完整。

        不收尾的后果是“静默丢弃”：声明长度大于实际字节数的残帧会一直
        压在缓冲里，它后面**已经完整**的帧永远不出现（审查 P1-1 复现过）。

        规则（全部记进 stats，不静默）：
          1. 头部完整、长度合法、但整帧字节不够 → 放弃这个帧头（1 字节），
             `truncated_frames += 1`，继续往后扫；后面的完整帧照常返回。
          2. 结构上不可能成帧的尾巴（连 6 字节包头都不够）→ 全部丢弃，
             字节数记入 `trailing_bytes`（同时计入 `dropped_bytes`）。
          3. 结束时缓冲区必为空，`pending == 0`。

        幂等：缓冲区空时再调一次返回 `[]`。
        """
        out: List[Frame] = []
        while True:
            frame = self._scan(final=True)
            if frame is None:
                break
            out.append(frame)
        return out

    def _drop(self, count: int, eof: bool = False) -> None:
        """从缓冲头部丢弃 count 字节并记账。

        `eof=True` 表示丢弃发生在 `finalize()` 里，额外计入 `trailing_bytes`。
        """
        if count <= 0:
            return
        del self._buf[:count]
        self.stats.dropped_bytes += count
        self._consumed += count
        if eof:
            self.stats.trailing_bytes += count

    def _scan(self, final: bool) -> Optional[Frame]:
        """扫描并取出下一帧。

        `final=False`（实时 feed）：数据还会来，凑不齐就等。
        `final=True`（EOF）：放弃凑不齐的候选，把后面完整的帧吐完。

        返回 None 只表示「现在没有可吐的帧」。
        关键点：丢弃伪包头之后必须**继续尝试**，不能直接返回 None，
        否则一段「垃圾 + 完整帧」的输入要等下一次 feed 才能对齐，
        iter_frames 这种一次性解析会直接把好帧漏掉（测试抓过这个 bug）。
        """
        buf = self._buf
        while True:
            # 1. 对齐到包头
            start = buf.find(HEAD)
            if start < 0:
                # 只剩半个包头（单个 0x55）时留着等下一块，其余全丢。
                # EOF 时连那半个包头也不等了 —— 它已经不可能再成帧。
                keep = 0 if final else (1 if buf.endswith(HEAD_LO_BYTES) else 0)
                self._drop(len(buf) - keep, eof=final)
                return None
            if start > 0:
                self._drop(start, eof=final)

            # 2. 头部够不够
            if len(buf) < HEADER_LEN:
                if final:
                    # 连 6 字节包头都凑不齐：不可能成帧，明确丢弃并记账。
                    self._drop(len(buf), eof=True)
                return None

            total_len_le = int.from_bytes(buf[2:4], "little")
            pack_type = int.from_bytes(buf[4:6], "little")

            # 3. 长度非法时只丢第一个字节重新对齐，然后**继续尝试**，
            #    因为这个 0x55AA 很可能是 payload 里的伪包头。
            if total_len_le < LEN_MIN or total_len_le > LEN_MAX:
                self.stats.length_errors += 1
                self._drop(1, eof=final)
                continue

            total = LEN_TO_TOTAL + total_len_le
            if len(buf) < total:
                if not final:
                    return None   # 半帧，等更多数据
                # EOF：声明长度大于实际字节数。可能是文件被截断，
                # 也可能是 len 字段本身坏了。无论哪种，都不能让这条残帧
                # 把后面的完整帧永远埋在缓冲里。
                self.stats.truncated_frames += 1
                self._drop(1, eof=True)
                continue

            # 4. 长度字段与缓冲可用性都确认过了（整帧到齐），才校验 bcc。
            raw = bytes(buf[:total])
            payload_len = total_len_le - LEN_MIN
            payload = raw[HEADER_LEN:HEADER_LEN + payload_len]
            bcc = raw[HEADER_LEN + payload_len]
            expect = compute_bcc(pack_type, payload)
            start_pos = self._consumed

            if bcc == expect:
                frame = Frame(
                    pack_type=pack_type,
                    payload=payload,
                    bcc=bcc,
                    bcc_ok=True,
                    raw=raw,
                    offset=start_pos,
                )
                self._consumed += total
                del buf[:total]
                # 校验通过 = 已重新同步，之前那个坏区间不再用于去重。
                self._bad_span_until = 0
                self.stats.record(frame)
                return frame

            # 5. bcc 失败：坏候选只丢 1 字节，绝不按它声明的长度消费整段。
            duplicate = start_pos < self._bad_span_until
            frame = Frame(
                pack_type=pack_type,
                payload=payload,
                bcc=bcc,
                bcc_ok=False,
                raw=raw,
                offset=start_pos,
            )
            if not duplicate:
                self._bad_span_until = start_pos + total
                self.stats.record(frame)
            # 至少丢 1 字节：后面的扫描才有机会在下一个偏移重新找到帧头。
            # 若那里就藏着一条真正的好帧（长度被改大的情形），它会被吐出来。
            self._drop(1, eof=final)
            if not duplicate:
                return frame
            # 同一个坏候选被逐字节重扫命中，不再计数，继续往后找。

    @property
    def pending(self) -> int:
        """缓冲里还没凑成完整帧的字节数。"""
        return len(self._buf)


def iter_frames(data: bytes, stats: Optional[ParseStats] = None) -> Iterator[Frame]:
    """一次性解析整块数据。日志回放用。

    整块给完就是 EOF，所以内部会调 `finalize()` 收尾：
    尾部凑不齐的残帧被明确记进 stats（truncated_frames / trailing_bytes），
    而不是静默留在已经没人再用的缓冲里。
    """
    parser = FrameParser(stats)
    for frame in parser.feed(data):
        yield frame
    for frame in parser.finalize():
        yield frame


def build_frame(pack_type: int, payload: bytes = b"") -> bytes:
    """按 protocol.cpp 的规则造一帧。测试与回放用。

    与 C 侧 buildCmd 逐字节对齐：
        len = 2 + len(payload)
        帧 = 55 AA | len(LE) | pack_type(LE) | payload | bcc
    """
    total_len_le = LEN_MIN + len(payload)
    body = bytearray(HEAD)
    body.extend(total_len_le.to_bytes(2, "little"))
    body.extend((pack_type & 0xFFFF).to_bytes(2, "little"))
    body.extend(payload)
    body.append(compute_bcc(pack_type, payload))
    return bytes(body)
