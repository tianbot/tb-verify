"""PR5 审查 P0-2：雷达「没有数据」不能判成「空间安全」。

背景
----
`probes/space_probe.py` 是开车前的最后一道空间校验：判断「按这个转角
转这么多秒，车会不会撞」。结论直接决定 `tools/steer_calib.py` 是否开跑。

原实现是两态：

    verdict = "unsafe" if hits else "safe"

而 `hits` 只在「有效量程点落进扫掠环」时累加。于是雷达一帧全是
NaN / inf（话题有消息但没测距，或驱动异常）时 `hits=0`，直接得出
`safe` —— **把「看不见」当成「没有障碍」**。

这条很危险，因为它给的是「可以开」这个方向的错误结论。正确行为是
三态：没测到 = `unknown`，让调用方停下来。

本文件守四件事：
  1. 全无有效点 → unknown（不是 safe，也不是 unsafe）；
  2. 真的没障碍 → 仍是 safe（不能因为收紧就把正常场地判成不可跑）；
  3. 真有障碍 → 仍是 unsafe；
  4. 「部分点无效」不算没数据 —— 只要还有一个有效点，就按它判。
"""

import math
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from probes import space_probe as sp  # noqa: E402

# 与 tools/steer_calib.py 的默认预检参数一致（T110 打滑标定那次）
STEER = 0.35
SPEED = 0.12
SECONDS = 30.0


class _Stamp:
    """LaserScan.header.stamp 的替身（rosgraph_msgs/Time）。"""

    def __init__(self, secs=0.0):
        self.secs = int(secs)
        self.nsecs = int(round((secs - int(secs)) * 1e9))


class _Header:
    def __init__(self, stamp):
        self.stamp = stamp


class FakeScan:
    """最小 LaserScan 替身：只需要 analyse/swept_check 用到的字段。"""

    def __init__(self, ranges, angle_min=-math.pi, stamp=None):
        self.ranges = list(ranges)
        self.angle_min = angle_min
        # 空 ranges 时不能除以零。真实 LaserScan 也有空帧的极端情况，
        # 这里给一个不影响结果的默认增量，保住「空帧也不得判 safe」这条。
        self.angle_increment = (2 * math.pi / len(self.ranges)
                                if self.ranges else 0.0)
        self.range_min = 0.05
        self.range_max = 30.0
        # stamp=None 表示「不关心新鲜度」；给数字时才进新鲜度判定。
        self.header = _Header(_Stamp(stamp) if stamp is not None else _Stamp(0.0))


def nan_scan(n=360):
    return FakeScan([float("nan")] * n)


def inf_scan(n=360):
    return FakeScan([float("inf")] * n)


def out_of_range_scan(n=360):
    """全部 >= FAR_M(30)。有效量程之外，与「没测到」等价。"""
    return FakeScan([999.0] * n)


def zeros_scan(n=360):
    """0 是驱动的常见无效值（0 < value 不成立）。"""
    return FakeScan([0.0] * n)


def empty_scan():
    return FakeScan([])


def distant_scan(n=360, r=8.0, stamp=None):
    """四周 8 米都有回波：环外，安全。"""
    return FakeScan([r] * n, stamp=stamp)


def close_scan(n=360, r=1.0):
    """四周 1 米都是障碍：必然落进扫掠环。"""
    return FakeScan([r] * n)


def sweep_of(scan):
    return sp.analyse(scan, steer=STEER, speed=SPEED, seconds=SECONDS)["sweep"]


class TestNoValidPointsIsUnknown:
    """核心：没测到 ≠ 没障碍。"""

    @pytest.mark.parametrize("make_scan", [
        nan_scan, inf_scan, out_of_range_scan, zeros_scan, empty_scan,
    ], ids=["all-nan", "all-inf", "all-out-of-range", "all-zero", "empty"])
    def test_unmeasurable_scan_is_unknown_not_safe(self, make_scan):
        sw = sweep_of(make_scan())
        assert sw["verdict"] == "unknown", (
            f"雷达没有任何有效测距点却判 {sw['verdict']!r} —— "
            f"这会让车带着未知环境开跑"
        )

    @pytest.mark.parametrize("make_scan", [nan_scan, inf_scan, empty_scan],
                             ids=["all-nan", "all-inf", "empty"])
    def test_unknown_carries_a_reason(self, make_scan):
        """报告里要能看出是「没数据」而不是「有问题」，否则现场无从下手。"""
        sw = sweep_of(make_scan())
        assert sw["valid_points"] == 0
        assert sw["reason"], "unknown 必须带原因，不能只给一个状态值"
        assert "有效测距点" in sw["reason"]

    def test_safe_verdict_has_no_reason(self):
        """有数据且安全时不该挂一条「没测到」的说明。"""
        sw = sweep_of(distant_scan())
        assert sw["verdict"] == "safe"
        assert sw["reason"] == ""


class TestMeasurableScansStillDecide:
    """收紧不能把正常判定改坏。"""

    def test_clear_field_is_still_safe(self):
        sw = sweep_of(distant_scan())
        assert sw["verdict"] == "safe"
        assert sw["valid_points"] == 360

    def test_obstacle_in_sweep_is_still_unsafe(self):
        sw = sweep_of(close_scan())
        assert sw["verdict"] == "unsafe"
        assert sw["points_in_sweep"] > 0

    def test_partially_invalid_scan_uses_the_valid_points(self):
        """一半 NaN、一半近处障碍 —— 有有效点就该判 unsafe，不能算 unknown。"""
        ranges = [float("nan")] * 180 + [1.0] * 180
        sw = sweep_of(FakeScan(ranges))
        assert sw["valid_points"] == 180
        assert sw["verdict"] == "unsafe"

    def test_too_few_valid_beams_is_unknown(self):
        """只有 1 束有效（共 360 束）→ unknown，不是 safe。

        PR5 审查 P0-2 要求「最低有效帧数」。只判 `== 0` 时，
        360 束里回来 1 束也算「有数据」—— 而那 1 束可能在另一侧，
        等于用 0.3% 的视野宣布整圈安全。
        """
        ranges = [float("nan")] * 359 + [8.0]
        sw = sweep_of(FakeScan(ranges))
        assert sw["valid_points"] == 1
        assert sw["verdict"] == "unknown", sw
        assert "低于最低要求" in sw["reason"]
        assert str(sp.MIN_VALID_BEAMS) in sw["reason"]

    def test_enough_valid_beams_can_still_decide(self):
        """有效束数达到门槛时仍能正常判定（不能一刀切成 unknown）。"""
        ranges = [float("nan")] * (360 - sp.MIN_VALID_BEAMS) + \
                 [8.0] * sp.MIN_VALID_BEAMS
        sw = sweep_of(FakeScan(ranges))
        assert sw["valid_points"] == sp.MIN_VALID_BEAMS
        assert sw["verdict"] in ("safe", "unsafe"), sw

    def test_stale_scan_is_unknown(self):
        """数据过期（雷达停发/话题卡住）→ unknown，不能拿旧帧判安全。"""
        scan = distant_scan(stamp=1000.0)
        out = sp.swept_check(scan, 0.35, SPEED, SECONDS,
                             now=1000.0 + sp.MAX_SCAN_AGE_SEC + 5)
        assert out["verdict"] == "unknown"
        assert "过期" in out["reason"]

    def test_fresh_scan_is_still_decided(self):
        """新鲜的数据不受影响（回归）。"""
        scan = distant_scan(stamp=1000.0)
        out = sp.swept_check(scan, 0.35, SPEED, SECONDS, now=1000.5)
        assert out["verdict"] != "unknown", out

    def test_zero_timestamp_is_unknown(self):
        """header.stamp 未填充（全 0）时无法确认新鲜度 → unknown。"""
        scan = distant_scan(stamp=0.0)
        out = sp.swept_check(scan, 0.35, SPEED, SECONDS, now=1000.0)
        assert out["verdict"] == "unknown"
        assert "时间戳" in out["reason"]

    def test_straight_line_still_unknown(self):
        """转角为 0 是「这不是一次转弯」，原来就返回 unknown，别改坏。"""
        out = sp.swept_check(distant_scan(), 0.0, SPEED, SECONDS)
        assert out["verdict"] == "unknown"
        assert "直线" in out["reason"]


class TestValidRangeBoundary:
    """valid_range 的边界值，unknown 的判定完全依赖它。"""

    @pytest.mark.parametrize("value,expected", [
        (0.0, False),            # 常见无效值
        (-1.0, False),
        (0.001, True),           # 大于 0 即有效
        (sp.FAR_M - 0.001, True),
        (sp.FAR_M, False),       # 量程上界本身排除
        (float("nan"), False),
        (float("inf"), False),
        (float("-inf"), False),
        (None, False),
    ])
    def test_boundaries(self, value, expected):
        assert sp.valid_range(value) is expected


class TestMainLoopAggregation:
    """多帧聚合时 unknown 不能被前一轮的 safe 盖掉（main 里的 worst 逻辑）。"""

    def test_unknown_does_not_beat_unsafe(self):
        """unsafe 优先于 unknown：知道会撞比不知道更该拦。"""
        unsafe = sweep_of(close_scan())
        unknown = sweep_of(nan_scan())
        # 复刻 main() 里的选择规则
        prev, cur = unsafe, unknown
        if prev.get("verdict") == "unsafe" or cur.get("verdict") == "unsafe":
            chosen = cur if cur.get("verdict") == "unsafe" else prev
        else:
            chosen = cur
        assert chosen["verdict"] == "unsafe"
