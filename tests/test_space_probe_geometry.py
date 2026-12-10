"""PR5 审查 P1-8：扫掠几何忽略了关键变换 —— 纯数学的离线几何用例。

审查原文
--------
"即使有有效雷达回波，计算仍忽略雷达至车体原点的平移、声明的安全余量和
车体前后角的角向延伸，倒车也沿前进方向计算扇区。因而有覆盖的场景仍可漏掉
实际在车身轨迹上的障碍。"

本文件守四件事（全部不需要 ROS，只喂 `FakeScan`）：

  1. **雷达安装偏移**：回波是从雷达光心 (+LIDAR_OFFSET_X, 0) 量出去的，
     旧实现当它是车体原点，把所有点沿 x 反向挪了 0.175 m。
     误差方向取决于点在车的哪一侧，**不是保守方向** —— 两边都会漏判。
  2. **SAFETY_MARGIN 真正生效**：旧实现定义了 0.15 m 却没用，
     障碍贴在环外沿上仍报 safe。判定带改成 [inner-0.15, outer+0.15]。
  3. **车体角向延伸**：旧实现把车当一条射线（后轴方向）+5°，
     而 0.35 rad 时车体四角在回转中心看来张开 −9.7°~+35.4°，
     前角超前 35° 的那一段全是盲区。
  4. **倒车扇区**：旧实现只看 `steer_rad`，不看 `speed` 的符号，
     倒车时把扇区算到前进方向 —— 车尾撞上去了还报「弧外没事」。

以及两条不能被削弱的门槛（P0-2）：`MIN_VALID_BEAMS` 与数据新鲜度。

数值基准（T110，steer=0.35 rad）
--------------------------------
    WHEELBASE = 0.255          → R = 0.255/tan(0.35) = 0.6986 m
    HALF_WIDTH = 0.115         → inner = R - 0.115        = 0.5836 m
    FRONT_OVERHANG + WHEELBASE = 0.415
    → 前角半径 = hypot(0.415, 0.115-0.6986) = 0.7161 m
    → outer（最远角点）= 0.9133 m
    → 判定带 = [0.4336, 1.0633] m

下面每个用例的 docstring 都记了「改前」的结果，便于对照。
"""

import inspect
import math
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from probes import space_probe as sp  # noqa: E402

# 与 tools/steer_calib.py 的默认预检参数一致（T110 打滑标定那次）
STEER = 0.35
SPEED = 0.12

# ---- 由模块常量现算的几何基准（不写死，改常量时用例跟着动）----
TURN_R = sp.WHEELBASE / math.tan(STEER)                  # 0.6986 m
INNER, OUTER = sp.annulus(TURN_R)                        # 0.5836 / 0.9133
INNER_BAND = max(0.0, INNER - sp.SAFETY_MARGIN)          # 0.4336
OUTER_BAND = OUTER + sp.SAFETY_MARGIN                    # 1.0633

FRONT_X = sp.FRONT_OVERHANG + sp.WHEELBASE               # 0.415
REAR_X = -sp.REAR_OVERHANG                               # -0.10
FRONT_LEFT_R = math.hypot(FRONT_X, sp.HALF_WIDTH - TURN_R)   # 0.7161
REAR_LEFT_R = math.hypot(REAR_X, sp.HALF_WIDTH - TURN_R)     # 0.5921

# 左转时回转中心（ICC）在车体坐标的 (0, +R)，车绕它逆时针转。
ICC = (0.0, TURN_R)
REF_DEG = -90.0     # ICC → 后轴原点的方向（相对角的 0 点）


class _Stamp:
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
        self.angle_increment = (2 * math.pi / len(self.ranges)
                                if self.ranges else 0.0)
        self.range_min = 0.05
        self.range_max = 30.0
        self.header = _Header(_Stamp(stamp if stamp is not None else 0.0))


def scan_with_points(points, far=8.0, n=720):
    """把若干「车体坐标点」放进一圈 8 m 的底噪里。

    先按 P1-8 的正确变换求回波：(r, θ) 是**从雷达光心**量的，
    所以 θ = atan2(y, x - LIDAR_OFFSET_X)、r = 该点的距离。
    720 束 = 0.5°/束；底噪 8 m 远在判定带外，只贡献 margin、不贡献 hits，
    同时保证 valid_points = 720，不会被 MIN_VALID_BEAMS 拦成 unknown。
    """
    ranges = [far] * n
    step = 360.0 / n
    for x, y in points:
        dx = x - sp.LIDAR_OFFSET_X
        dy = y
        deg = math.degrees(math.atan2(dy, dx))
        idx = int(round(((deg + 180.0) % 360.0) / step)) % n
        ranges[idx] = math.hypot(dx, dy)
    return FakeScan(ranges)


def icc_polar(d, rel_deg, steer=STEER):
    """「离 ICC 距离 d、相对角 rel」的点 → 车体坐标（左转/右转通用）。"""
    r = sp.WHEELBASE / math.tan(abs(steer))
    cy = r if steer > 0 else -r
    ref = -90.0 if steer > 0 else 90.0
    a = math.radians(ref + rel_deg)
    return (d * math.cos(a), cy + d * math.sin(a))


def rel_of(point, steer=STEER):
    """车体坐标点 → 相对 ICC 的方向角（与实现里的相对角同口径）。"""
    r = sp.WHEELBASE / math.tan(abs(steer))
    cy = r if steer > 0 else -r
    ref = -90.0 if steer > 0 else 90.0
    return ((math.degrees(math.atan2(point[1] - cy, point[0]))
             - ref + 180.0) % 360.0) - 180.0


def rot_about_icc(point, psi_deg):
    """车体点绕 ICC 转 psi_deg（正 = 逆时针 = 左转前进的方向）。"""
    a = math.radians(psi_deg)
    dx, dy = point[0] - ICC[0], point[1] - ICC[1]
    return (ICC[0] + dx * math.cos(a) - dy * math.sin(a),
            ICC[1] + dx * math.sin(a) + dy * math.cos(a))


def sweep(scan, speed=SPEED, seconds=30.0, steer=STEER):
    return sp.swept_check(scan, steer, speed, seconds)


def sweep_deg_of(seconds, speed=SPEED):
    """跑 seconds 秒扫过的角度（度）。"""
    return math.degrees(abs(speed) / TURN_R * seconds)


# 运行期自检：下面的用例全部建立在「这些基准没被改过」之上。
# 有人调了常量却没想到这几条几何，应该在这里就炸，而不是悄悄放过。
assert 0.69 < TURN_R < 0.71, TURN_R
assert 0.58 < INNER < 0.59, INNER
assert 0.91 < OUTER < 0.92, OUTER


# ---------------------------------------------------------------------------
# 1. 边缘障碍：SAFETY_MARGIN 必须真的生效
# ---------------------------------------------------------------------------

class TestSafetyMarginIsEnforced:
    """0.15 m 余量要落在**判定**里，而不只是写在文件头。"""

    def test_obstacle_just_outside_outer_ring_is_unsafe(self):
        """环外 7.5 cm（仍在余量内）→ unsafe。

        改前：判定里根本没有 SAFETY_MARGIN，外沿只有 0.9133 m；
        这个点离 ICC 0.9883 m，比外沿远 7.5 cm，旧实现直接放过（safe）。
        改后：判定带外沿 1.0633 m，0.9883 落在带内 → unsafe。
        """
        d = OUTER + sp.SAFETY_MARGIN / 2.0        # outer + 7.5 cm
        point = icc_polar(d, 0.0)
        assert math.isclose(math.hypot(point[0], point[1] - TURN_R), d,
                            rel_tol=1e-9)
        assert OUTER < d <= OUTER_BAND            # 只在余量里，不在车体环里

        out = sweep(scan_with_points([point]), seconds=30.0)
        assert out["verdict"] == "unsafe", (
            f"障碍在车体外沿 {d - OUTER:.3f} m 处、余量 {sp.SAFETY_MARGIN} m "
            f"之内，却判 {out['verdict']!r} —— 安全余量没生效"
        )
        assert out["points_in_sweep"] == 1
        # conflict_m = 到带边的距离，应约等于 0.15 - 0.075 = 0.075 m
        assert out["conflict_m"] == pytest.approx(0.075, abs=0.01)

    def test_margin_is_also_enforced_on_the_inner_side(self):
        """内沿再往内 7.5 cm 也必须 unsafe（余量是两侧外扩，不是单侧）。

        改前：内沿 0.5836 m。这个点 0.5086 m，旧实现算在环内 → safe。
        改后：内判定沿 0.4336 m，0.5086 落入带内 → unsafe。
        """
        d = INNER - sp.SAFETY_MARGIN / 2.0        # inner - 7.5 cm
        assert INNER_BAND < d < INNER
        out = sweep(scan_with_points([icc_polar(d, 0.0)]), seconds=30.0)
        assert out["verdict"] == "unsafe", out
        assert out["conflict_m"] == pytest.approx(0.075, abs=0.01)

    def test_obstacle_beyond_the_margin_is_still_safe(self):
        """环外 0.20 m（比余量还远 5 cm）→ 仍应为 safe。

        收紧不能变成「什么都不敢开」：这条是边缘用例的反面对照。
        """
        d = OUTER + sp.SAFETY_MARGIN + 0.05
        out = sweep(scan_with_points([icc_polar(d, 0.0)]), seconds=30.0)
        assert out["verdict"] == "safe", out
        assert out["margin_m"] == pytest.approx(0.05, abs=0.01)

    def test_annulus_reports_the_band_actually_used(self):
        """报告里的判定带必须就是判定用的带，不能各说各话。"""
        out = sweep(scan_with_points([icc_polar(OUTER + 0.075, 0.0)]))
        ann = out["annulus"]
        assert ann["inner_m"] == pytest.approx(round(INNER, 3), abs=1e-3)
        assert ann["outer_m"] == pytest.approx(round(OUTER, 3), abs=1e-3)
        assert ann["inner_safe_m"] == pytest.approx(round(INNER_BAND, 3),
                                                    abs=1e-3)
        assert ann["outer_safe_m"] == pytest.approx(round(OUTER_BAND, 3),
                                                    abs=1e-3)
        # 判定带必须比车体环**更宽**（否则余量的方向反了）
        assert ann["inner_safe_m"] < ann["inner_m"]
        assert ann["outer_safe_m"] > ann["outer_m"]
        assert ann["safety_margin_m"] == sp.SAFETY_MARGIN


# ---------------------------------------------------------------------------
# 2. 雷达安装偏移
# ---------------------------------------------------------------------------

class TestLidarMountOffset:
    """回波以雷达光心为原点，光心在车体 (+0.175, 0)，不是原点。"""

    def test_point_inside_band_only_after_offset_is_unsafe(self):
        """只在加上 0.175 m 前移后才落进带内的点 → unsafe。

        构造：车体坐标 (-0.95, +R) —— 正后方的障碍，离 ICC 恰好 0.950 m。
          * 正确变换：r = hypot(1.125, 0.699) = 1.324 m，
            θ = 148.2°，还原出 (-0.95, 0.699) → 离 ICC 0.950 m
            ≤ 1.0633 m → 带内 → unsafe。
          * 旧变换（当雷达在原点）：同一个 r/θ 还原成 (-1.125, 0.699)，
            离 ICC 1.125 m > 1.0633 m → 带外 → safe。**漏判。**

        注意这不是「保守地少算一点」：点在车后时被算远（漏判），
        点在车前时被算近（把空地判成障碍），两边都不对。
        """
        point = (-0.95, TURN_R)
        d_true = math.hypot(point[0], point[1] - TURN_R)
        assert d_true == pytest.approx(0.95)
        assert INNER_BAND <= d_true <= OUTER_BAND

        scan = scan_with_points([point])
        out = sweep(scan, seconds=30.0)
        assert out["verdict"] == "unsafe", (
            f"车后 0.95 m 有障碍却判 {out['verdict']!r} —— "
            f"雷达 0.175 m 前移没算进去"
        )

        # 同一帧、同样的 r/θ，只是把偏移抹掉：旧实现的算法。
        # 用它证明「差异确实来自这个平移」，而不是别的收紧。
        r = math.hypot(point[0] - sp.LIDAR_OFFSET_X, point[1])
        deg = math.degrees(math.atan2(point[1],
                                      point[0] - sp.LIDAR_OFFSET_X))
        d_naive = math.hypot(r * math.cos(math.radians(deg)),
                             r * math.sin(math.radians(deg)) - TURN_R)
        assert d_naive > OUTER_BAND, (
            f"旧变换给出 {d_naive:.3f} m，落在带内 —— 这个用例不再能区分新旧")
        assert out["valid_points"] == 720     # 不是被 unknown 挡下的

    def test_offset_never_moves_a_point_into_the_band_when_far_away(self):
        """0.175 m 的平移不会把 8 m 外的底噪拉进 0.13 m 的带里（防过度收紧）。"""
        out = sweep(FakeScan([8.0] * 720), seconds=30.0)
        assert out["verdict"] == "safe", out

    def test_offset_value_is_declared_as_unverified(self):
        """0.175 m 没有 TF 佐证 —— 必须在结果里如实标注，不能假装精确。"""
        assert sp.LIDAR_OFFSET_X == pytest.approx(0.175)
        out = sweep(FakeScan([8.0] * 720), seconds=30.0)
        meta = out["lidar_offset"]
        assert meta["x_m"] == pytest.approx(0.175)
        assert meta["verified"] is False, (
            "仓库里没有 URDF/TF 佐证这个安装量，不能标成已核实")
        assert "未经" in meta["note"]

    def test_analyse_exposes_offset_for_the_report(self):
        """analyse() 的 geometry 段也要能看出偏移量与其核实状态。"""
        info = sp.analyse(FakeScan([8.0] * 720), steer=STEER, speed=SPEED,
                          seconds=30.0)
        geo = info["geometry"]
        assert geo["lidar_offset_x_m"] == pytest.approx(sp.LIDAR_OFFSET_X)
        assert geo["lidar_offset_verified"] is False
        assert geo["safety_margin_m"] == sp.SAFETY_MARGIN


# ---------------------------------------------------------------------------
# 3. 倒车扇区
# ---------------------------------------------------------------------------

class TestReverseSweepDirection:
    """speed < 0 时绕 ICC 顺时针转 —— 扇区要翻到另一侧。"""

    def test_front_corner_path_is_unsafe_forward_but_safe_reversing(self):
        """车头侧的点：前进该拦，倒车不该拦。

        构造：前左角 (0.415, 0.115) 绕 ICC 前进 30° 后的位置 ——
        离 ICC 0.7161 m、相对角 +65.4°。
          * 前进 6 s（扫过 59.1°）：窗口 [-9.7°, 35.4°+59.1°] → 在内 → unsafe
          * 倒车 6 s：窗口 [-9.7°-59.1°, 35.4°] → 65.4° 在车头前方，
            倒车根本扫不到 → safe
        改前：两种情况都按前进算，6 s 时 delta=65.4° > 59.1°+5° → 都判 safe
        （前方这个点漏判；后方那个点见下一个用例）。
        """
        point = rot_about_icc((FRONT_X, sp.HALF_WIDTH), 30.0)
        assert rel_of(point) == pytest.approx(65.4, abs=0.2)
        assert math.hypot(point[0], point[1] - TURN_R) == \
            pytest.approx(FRONT_LEFT_R, rel=1e-6)

        forward = sweep(scan_with_points([point]), speed=SPEED, seconds=6.0)
        reverse = sweep(scan_with_points([point]), speed=-SPEED, seconds=6.0)

        assert forward["verdict"] == "unsafe", forward
        assert reverse["verdict"] == "safe", (
            f"车头侧的点在倒车时被拦下了：{reverse} —— 扇区没随方向翻转")

    def test_rear_corner_path_is_unsafe_reversing_but_safe_forward(self):
        """车尾侧的点：倒车该拦，前进不该拦（与上一个用例镜像）。

        构造：后左角 (-0.10, 0.115) 绕 ICC **顺时针** 30°（即倒车方向）
        后的位置 —— 离 ICC 0.5921 m、相对角 −39.7°。
          * 倒车 6 s：窗口 [-9.7°-59.1°, 35.4°] = [-68.8°, 35.4°] → 在内 → unsafe
          * 前进 6 s：窗口 [-9.7°, 94.5°] → −39.7° 在车尾后方，扫不到 → safe
        改前：倒车仍按前进算，delta=320.3° 远超 64.1° → safe。**漏判。**
        """
        point = rot_about_icc((REAR_X, sp.HALF_WIDTH), -30.0)
        assert rel_of(point) == pytest.approx(-39.7, abs=0.2)
        assert math.hypot(point[0], point[1] - TURN_R) == \
            pytest.approx(REAR_LEFT_R, rel=1e-6)

        reverse = sweep(scan_with_points([point]), speed=-SPEED, seconds=6.0)
        forward = sweep(scan_with_points([point]), speed=SPEED, seconds=6.0)

        assert reverse["verdict"] == "unsafe", (
            f"倒车时车尾轨迹上有障碍却判 {reverse['verdict']!r}")
        assert forward["verdict"] == "safe", forward

    def test_reverse_flips_the_arc_but_keeps_the_same_length(self):
        """扇区是镜像，不是「倒车就全向都算」。"""
        fwd = sweep(FakeScan([8.0] * 360), speed=SPEED, seconds=6.0)["annulus"]
        rev = sweep(FakeScan([8.0] * 360), speed=-SPEED, seconds=6.0)["annulus"]
        assert fwd["direction"] == "ccw"
        assert rev["direction"] == "cw"
        assert fwd["reversing"] is False
        assert rev["reversing"] is True
        fwd_width = fwd["arc_deg"][1] - fwd["arc_deg"][0]
        rev_width = rev["arc_deg"][1] - rev["arc_deg"][0]
        assert fwd_width == pytest.approx(rev_width, abs=0.2)
        assert rev["sweep_deg"] == pytest.approx(fwd["sweep_deg"])

    def test_right_turn_reverse_is_mirror_symmetric(self):
        """右转倒车的扇区 = 左转倒车关于 x 轴的镜像（不能只修一半）。

        镜像之下左转 ↔ 右转、CCW ↔ CW：左转倒车是 CW，镜像后就是
        右转倒车（CCW）。所以「左转倒车扫到的车尾侧点」镜像到右侧，
        必须同样被右转倒车拦下。
        """
        rear_left = rot_about_icc((REAR_X, sp.HALF_WIDTH), -30.0)
        mirrored = (rear_left[0], -rear_left[1])      # 关于车体 x 轴镜像

        left_rev = sweep(scan_with_points([rear_left]), speed=-SPEED,
                         seconds=6.0, steer=STEER)
        right_rev = sweep(scan_with_points([mirrored]), speed=-SPEED,
                          seconds=6.0, steer=-STEER)
        assert left_rev["verdict"] == "unsafe", left_rev
        assert right_rev["verdict"] == "unsafe", (
            f"镜像点没被右转倒车拦下：{right_rev} —— 倒车扇区只修了一个方向")
        # 两条路径的半径必须一样（镜像不改变到 ICC 的距离）
        assert math.hypot(mirrored[0], mirrored[1] + TURN_R) == \
            pytest.approx(REAR_LEFT_R, rel=1e-6)

        # 同一个镜像点，右转**前进**时车尾扫不到 → safe
        right_fwd = sweep(scan_with_points([mirrored]), speed=SPEED,
                          seconds=6.0, steer=-STEER)
        assert right_fwd["verdict"] == "safe", right_fwd


# ---------------------------------------------------------------------------
# 4. 车体前后角的角向延伸
# ---------------------------------------------------------------------------

class TestBodyCornerExtension:
    """车不是一个点、也不是一条射线：前角比后轴射线超前约 35°。"""

    def test_outer_radius_comes_from_the_front_corner_not_the_axle(self):
        """外环必须包含前悬 + 半车宽，不能退回「半径 R 的圆」。

        左转时最远的是**远侧**前角 (0.415, -0.115)，到 ICC 的半径
        hypot(0.415, 0.115+0.6986) = 0.9133 m —— 比轴心圆 R=0.6986 大 31%。
        """
        assert OUTER > TURN_R * 1.3, (
            f"outer={OUTER:.4f} 太接近轴心圆 {TURN_R:.4f} —— 前后角没算进去")
        far_front_corner = math.hypot(FRONT_X, sp.HALF_WIDTH + TURN_R)
        assert OUTER == pytest.approx(far_front_corner, rel=1e-9)
        # 外环就是「四角到 ICC 的最大距离」，不额外膨胀、也不漏角
        assert OUTER == pytest.approx(max(math.hypot(x, y - TURN_R)
                                          for x, y in sp.car_points()),
                                      rel=1e-9)
        # 前悬真的参与：把前悬去掉（车身只到前轴）外环会小 6 cm
        no_overhang = math.hypot(sp.WHEELBASE, sp.HALF_WIDTH + TURN_R)
        assert OUTER > no_overhang + 0.05, (
            f"outer={OUTER:.4f} vs 无前悬 {no_overhang:.4f} —— 前悬没计入外环")

    def test_rear_overhang_extends_the_angular_span(self):
        """后悬在角向也留下痕迹：跨度下界 −9.7° 正是后角的方向。

        去掉 REAR_OVERHANG（后角挪到后轴正横）时，后角相对角会变成 0°，
        跨度就少了下半截 —— 证明 `body_rel_span` 真的用了后角。
        """
        lo, _hi = sp.body_rel_span(TURN_R)
        rear_corner_rel = rel_of((REAR_X, sp.HALF_WIDTH))
        assert lo == pytest.approx(rear_corner_rel, abs=1e-9)
        assert lo < -5.0, (
            f"后角只有 {lo:.1f}° 的角向延伸，后悬似乎没参与")
        # 对照：后角放在后轴正横时相对角是 0°
        assert rel_of((0.0, sp.HALF_WIDTH)) == pytest.approx(0.0, abs=1e-9)

    def test_inner_radius_uses_the_car_side_not_a_corner(self):
        """内环是车身侧面贴圆心的那一段（R − 半车宽），与角点无关。"""
        assert INNER == pytest.approx(TURN_R - sp.HALF_WIDTH, rel=1e-9)
        # 圆心落在车身里（R < 半车宽）时内环取 0，**不能**用 |R−W/2|
        # ——旧写法 |0.115−0.2| = 0.085 会凭空放出一个「安全」的内圈。
        tiny = sp.annulus(0.05)
        assert tiny[0] == 0.0, tiny
        assert sp.annulus(0.2)[0] == pytest.approx(0.085, rel=1e-9)

    def test_body_span_is_wide_not_a_single_ray(self):
        """车体四角的相对角跨度 ≈ [-9.7°, +35.4°]，不是 0°。"""
        lo, hi = sp.body_rel_span(TURN_R)
        assert lo == pytest.approx(-9.7, abs=0.2)
        assert hi == pytest.approx(35.4, abs=0.2)
        assert hi - lo > 40.0, (
            "旧实现只给后轴射线 +5°；四角张角必须显著大于 5°")

    def test_corner_span_is_mirrored_for_right_turn(self):
        """右转时跨度镜像：[-35.4°, +9.7°]。"""
        lo, hi = sp.body_rel_span(-TURN_R)
        assert lo == pytest.approx(-35.4, abs=0.2)
        assert hi == pytest.approx(9.7, abs=0.2)

    def test_obstacle_on_front_corner_path_outside_axle_arc_is_unsafe(self):
        """圆环内、但在「后轴射线 + 扫过角」之外的前角轨迹 → unsafe。

        构造：前左角 (0.415, 0.115) 绕 ICC 前进 15° → 离 ICC 0.7161 m
        （环内，半径判定帮不上忙），相对角 +50.4°。
        跑 2 s 只扫过 19.7°：
          * 旧窗口 = 后轴射线 [0°, 19.7°+5°] → 50.4° 在弧外 → safe。**漏判。**
          * 新窗口 = 车体跨度 [−9.7°, 35.4°+19.7°] = [−9.7°, 55.1°]
            → 50.4° 在内 → unsafe。
        差别全在角向：半径一直是环内的，旧实现只因为「车是一根线」而放过。
        """
        point = rot_about_icc((FRONT_X, sp.HALF_WIDTH), 15.0)
        d = math.hypot(point[0], point[1] - TURN_R)
        rel = rel_of(point)
        assert d == pytest.approx(FRONT_LEFT_R, rel=1e-6)
        assert INNER < d < OUTER, "这个用例要落在车体环**内**，靠角向区分"
        assert rel > sweep_deg_of(2.0) + 5.0, (
            f"rel={rel:.1f}° 没超出旧窗口 {sweep_deg_of(2.0) + 5.0:.1f}°，"
            f"这个用例不再能区分新旧")
        assert rel <= sp.body_rel_span(TURN_R)[1] + sweep_deg_of(2.0)

        out = sweep(scan_with_points([point]), seconds=2.0)
        assert out["verdict"] == "unsafe", (
            f"障碍在前角扫过的轨迹上却判 {out['verdict']!r}")

    def test_obstacle_truly_outside_the_arc_is_still_safe(self):
        """车尾侧 70°、半径 1.0 m（带内！）：角向在外面 → safe。

        这条保证「按方向展开」没有退化成「全向都算」。
        """
        point = icc_polar(1.0, -70.0)
        out = sweep(scan_with_points([point]), seconds=2.0)
        assert INNER_BAND <= 1.0 <= OUTER_BAND
        assert out["verdict"] == "safe", out

    def test_full_revolution_covers_every_direction(self):
        """扫满一圈（≥360°）时角向不该再有缺口。"""
        out = sweep(scan_with_points([icc_polar(1.0, -150.0)]), seconds=60.0)
        assert sweep_deg_of(60.0) > 360.0
        assert out["verdict"] == "unsafe", out


# ---------------------------------------------------------------------------
# 5. 回归：收紧之后，开阔场地仍是 safe
# ---------------------------------------------------------------------------

class TestOpenFieldStillSafe:
    """把「已经能跑」的场地判成 unsafe，和漏判一样是故障。"""

    @pytest.mark.parametrize("radius", [8.0, 6.0, 4.0, 3.0])
    def test_expanding_ring_is_safe(self, radius):
        out = sweep(FakeScan([radius] * 360), seconds=30.0)
        assert out["verdict"] == "safe", (
            f"四周 {radius} m 全空却判 {out['verdict']!r}：{out}")
        assert out["valid_points"] == 360
        assert out["margin_m"] > 0

    def test_safe_verdict_has_no_reason(self):
        out = sweep(FakeScan([5.0] * 360), seconds=30.0)
        assert out["verdict"] == "safe"
        assert out["reason"] == ""

    @pytest.mark.parametrize("seconds", [1.0, 2.0, 6.0, 30.0])
    def test_open_field_safe_for_every_duration(self, seconds):
        out = sweep(FakeScan([8.0] * 360), seconds=seconds)
        assert out["verdict"] == "safe", out

    def test_open_field_safe_for_both_directions_and_sides(self):
        for steer in (STEER, -STEER):
            for speed in (SPEED, -SPEED):
                out = sweep(FakeScan([8.0] * 360), speed=speed, seconds=30.0,
                            steer=steer)
                assert out["verdict"] == "safe", (steer, speed, out)

    def test_close_field_is_still_unsafe(self):
        """1 m 一圈真的不够 —— 收紧不能把这条也弄丢。"""
        out = sweep(FakeScan([1.0] * 360), seconds=30.0)
        assert out["verdict"] == "unsafe", out
        assert out["points_in_sweep"] > 0


# ---------------------------------------------------------------------------
# 6. P0-2 的两条门槛不能被削弱
# ---------------------------------------------------------------------------

class TestEarlierGatesStayIntact:
    """P1-8 是在 MIN_VALID_BEAMS 与新鲜度**之上**叠加的，不是替换。"""

    def test_min_valid_beams_is_not_weakened(self):
        assert sp.MIN_VALID_BEAMS >= 30, (
            f"MIN_VALID_BEAMS 被降到 {sp.MIN_VALID_BEAMS}，P0-2 的门槛后退了")
        # 29 束有效 → unknown（哪怕其中一束正落在判定带里）
        point = icc_polar(OUTER + 0.075, 0.0)
        few = scan_with_points([point], n=29)
        assert len([r for r in few.ranges if sp.valid_range(r)]) == 29
        assert sweep(few)["verdict"] == "unknown"
        # 30 束有效 → 照常判定，且判定带里的那束仍算数
        enough = scan_with_points([point], n=sp.MIN_VALID_BEAMS)
        out = sweep(enough)
        assert out["valid_points"] == sp.MIN_VALID_BEAMS
        assert out["verdict"] == "unsafe", out

    def test_freshness_gate_is_not_weakened(self):
        assert sp.MAX_SCAN_AGE_SEC <= 2.0, (
            f"MAX_SCAN_AGE_SEC 被放宽到 {sp.MAX_SCAN_AGE_SEC}s")
        # now 参数必须还在（main() 靠它拿到当前时刻）
        assert "now" in inspect.signature(sp.swept_check).parameters
        scan = FakeScan([8.0] * 360, stamp=1000.0)
        stale = sp.swept_check(scan, STEER, SPEED, 30.0,
                               now=1000.0 + sp.MAX_SCAN_AGE_SEC + 1.0)
        assert stale["verdict"] == "unknown"
        assert "过期" in stale["reason"]
        fresh = sp.swept_check(scan, STEER, SPEED, 30.0,
                               now=1000.0 + sp.MAX_SCAN_AGE_SEC / 2.0)
        assert fresh["verdict"] == "safe", fresh
        zero = sp.swept_check(FakeScan([8.0] * 360, stamp=0.0), STEER, SPEED,
                              30.0, now=1000.0)
        assert zero["verdict"] == "unknown"
        assert "时间戳" in zero["reason"]

    def test_unknown_wins_over_unsafe_when_data_is_missing(self):
        """没有任何有效点时仍是 unknown（几何收紧不能改变这一点）。"""
        assert sweep(FakeScan([float("nan")] * 360))["verdict"] == "unknown"
        assert sweep(FakeScan([float("inf")] * 360))["verdict"] == "unknown"
        assert sweep(FakeScan([]))["verdict"] == "unknown"
