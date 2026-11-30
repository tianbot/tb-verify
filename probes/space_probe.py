#!/usr/bin/env python3
"""用激光雷达判断：以某个转角转某段弧，车会不会碰到东西。

为什么需要
----------
2026-11-10 第一次转向标定撞了车。根因不是「场地小」，而是**没有先测就开跑**：
按角度升序跑，而角度越小半径越大（R = L/tan δ），
0.10 rad 需要 5 米见方，实测右侧只有 1.0 米。

事后看，雷达一直在扫，只是没人问它。这个探针把「够不够」从估计变成测量。

怎么算才准
----------
车不是质点。阿克曼转弯时回转中心在车身侧面，车体绕它画出一个**圆环**
（内半径 = 最近车身点到中心，外半径 = 最远角点）。

简化成「半径 R 的圆」会低估 25% 左右 —— 外侧前角扫得比轴心远。
本探针按圆环算，并把雷达点重新投影到回转中心坐标系里逐点判定。

用法
----
    space_probe.py [scan_topic] [samples] [steer_rad] [speed] [seconds]

给了 steer/speed/seconds 就额外判定这一次动作是否安全：

    sweep.verdict      "safe" / "unsafe" / "unknown"
    sweep.worst_m      扫掠区内障碍到环边缘的最小裕量（负数=压线）
    sweep.annulus      内/外半径与扫过角度

不给就只报告空间本身（clearance_m / max_circle_m）。
"""

from __future__ import annotations

import json
import math
import sys
import time
from threading import Lock

DEFAULT_SCAN_TOPIC = "/tianracer/scan"

# ---- 车体几何（T110）。转圈判定用，宁可保守 ----
WHEELBASE = 0.255        # 轴距，2026-11-10 实测
HALF_WIDTH = 0.115       # 半车宽
FRONT_OVERHANG = 0.16    # 前轴到车头
REAR_OVERHANG = 0.10     # 后轴到车尾
SAFETY_MARGIN = 0.15     # 判定时额外留的余量

# 打滑导致的**终点位置漂移**（米），仅作提示，不进扫掠判定。
#
# 2026-11-10 实测：转满一圈后车偏离起点 1.12 m（左）/ 1.27 m（右）。
# 但同一测试在最近障碍 1.48 m 的场地完成且未碰撞 —— 说明漂移发生在
# 扫掠范围之内（打滑让轨迹内缩成螺旋，不向外扩）。
#
# 所以**不能**把漂移量直接加到扫掠外环上：那会把 2.5 m 的场地判成
# unsafe，而实测 1.5 m 就能转。仅作为报告提示，提醒操作者留出返程空间。
SLIP_DRIFT_NOTE_M = 1.30

# 扫掠判定是否加打滑余量。默认 False —— 几何扫掠才是碰撞判据。
# 若某天发现轨迹确实外扩（例如打滑方向相反），再打开并重新标定数值。
SLIP_INFLATE = False

MIN_VALID_FRAMES = 3
MAX_SCAN_AGE = 0.5
MAX_BEAM_GAP = math.radians(3)

SECTORS = [
    ("front", -22.5, 22.5),
    ("front_left", 22.5, 67.5),
    ("left", 67.5, 112.5),
    ("rear_left", 112.5, 157.5),
    ("rear", 157.5, 180.0),
    ("rear", -180.0, -157.5),
    ("rear_right", -157.5, -112.5),
    ("right", -112.5, -67.5),
    ("front_right", -67.5, -22.5),
]


def valid_beams(scan):
    start, step = scan.angle_min, scan.angle_increment
    low, high = getattr(scan, "range_min", None), getattr(scan, "range_max", None)
    if (low is None or high is None or
            not all(map(math.isfinite, (start, step, low, high))) or
            not 0 < abs(step) <= MAX_BEAM_GAP or not 0 <= low < high):
        return []
    return [((start + index * step) % math.tau, value)
            for index, value in enumerate(scan.ranges)
            if value is not None and math.isfinite(value) and low <= value <= high
            and value > 0]


def has_coverage(beams):
    if len(beams) < 2:
        return False
    angles = sorted(angle for angle, _ in beams)
    return all(
        end - start <= MAX_BEAM_GAP
        for start, end in zip(angles, angles[1:] + [angles[0] + math.tau])
    )


def fresh_stamp(stamp, now):
    return math.isfinite(stamp) and stamp > 0 and 0 <= now - stamp <= MAX_SCAN_AGE


def sector_min(beams, lo_deg, hi_deg):
    return min((distance for angle, distance in beams
                if lo_deg <= (math.degrees(angle) + 180) % 360 - 180 <= hi_deg),
               default=None)


def car_points():
    """车体矩形的四个角（后轴为原点，x 向前，y 向左）。"""
    return [
        (FRONT_OVERHANG + WHEELBASE, HALF_WIDTH),
        (FRONT_OVERHANG + WHEELBASE, -HALF_WIDTH),
        (-REAR_OVERHANG, HALF_WIDTH),
        (-REAR_OVERHANG, -HALF_WIDTH),
    ]


def annulus(turn_radius: float):
    """绕回转中心转整圈时，车体扫过的圆环内/外半径。"""
    inner = max(0.0, turn_radius - HALF_WIDTH)
    outer = 0.0
    for x, y in car_points():
        d = math.hypot(x, y - turn_radius)
        outer = max(outer, d)
    return inner, outer


def swept_check(scan, steer_rad, speed, seconds, wheelbase=WHEELBASE):
    """判定按给定参数跑 seconds 秒是否会碰。

    把每个雷达点从「车体坐标系」变换到「回转中心坐标系」，
    看它是否落在「扫过的扇形环」里。落入即视为会碰。
    """
    if (not all(map(math.isfinite, (steer_rad, speed, seconds, wheelbase))) or
            not 1e-3 <= abs(steer_rad) < math.pi / 2 or speed == 0 or
            seconds <= 0 or wheelbase <= 0):
        return {"verdict": "unknown", "reason": "无效或不支持的运动参数"}

    turn_radius = wheelbase / math.tan(abs(steer_rad))
    inner, outer = annulus(turn_radius)
    inner = max(0.0, inner - SAFETY_MARGIN)
    outer += SAFETY_MARGIN

    omega = abs(speed) / turn_radius                    # rad/s
    sweep_deg = math.degrees(omega * seconds)           # 扫过角度

    # 默认不加打滑余量：实测表明漂移在扫掠范围之内，不是向外扩。
    # 打开 SLIP_INFLATE 会把保守度提高，但也可能把可行场地误判为不可行。
    slip_allow = (SLIP_DRIFT_NOTE_M * min(1.0, sweep_deg / 360.0)
                  if SLIP_INFLATE else 0.0)

    sign = 1.0 if steer_rad > 0 else -1.0
    cy = sign * turn_radius                             # 回转中心（车体坐标）

    # ---- 区分两类危险 ----
    # 之前的 `worst_m` 把「真的落在环内（会撞）」与「环外但余量不够」
    # 混成一个数，现场看不出差在哪。现在分开算：
    #   conflict_m  落在 [inner, outer] 内的最近点 → 负值表示车内会扫到
    #   margin_m    环外障碍到环边缘的距离，越小越紧（仅作参考）
    conflict = None      # 最近的点离环中线的距离，负数=在环内
    margin = None        # 环外最近障碍到环边缘的距离
    hits = 0
    beams = valid_beams(scan)
    coverage = has_coverage(beams) and scan.range_max >= turn_radius + outer + slip_allow
    corner_radius = max(math.hypot(x, y) for x, y in car_points()) + SAFETY_MARGIN
    corner_margin = (math.degrees(math.asin(corner_radius / turn_radius))
                     if corner_radius < turn_radius else 180.0)
    turn_sign = sign if speed > 0 else -sign
    for angle, r in beams:
        # 雷达点（车体坐标；忽略雷达自身 0.175 m 前移，偏保守）
        px = r * math.cos(angle)
        py = r * math.sin(angle)
        vx, vy = px, py - cy
        dist = math.hypot(vx, vy)
        point_ang = math.degrees(math.atan2(vy, vx))
        start = -90.0 * sign
        delta = ((point_ang - start) * turn_sign + corner_margin) % 360.0
        if delta > sweep_deg + 2 * corner_margin:
            continue

        outer_with_slip = outer + slip_allow
        if inner <= dist <= outer_with_slip:
            # 在扫掠环内（含打滑漂移余量）—— 车会碰上
            hits += 1
            near = min(dist - inner, outer_with_slip - dist)
            conflict = near if conflict is None else min(conflict, near)
        else:
            gap = min(abs(dist - inner), abs(dist - outer_with_slip))
            margin = gap if margin is None else min(margin, gap)

    verdict = "unsafe" if hits else "safe" if coverage else "unknown"
    return {
        "verdict": verdict,
        "coverage": coverage,
        "conflict_m": round(conflict, 3) if conflict is not None else None,
        "margin_m": round(margin, 3) if margin is not None else None,
        "points_in_sweep": hits,
        "annulus": {
            "inner_m": round(inner, 3),
            "outer_m": round(outer, 3),
            "outer_with_slip_m": round(outer + slip_allow, 3),
            "slip_allowance_m": round(slip_allow, 3),
            "turn_radius_m": round(turn_radius, 3),
            "sweep_deg": round(sweep_deg, 1),
        },
        # 提示项：整圈跑完车会偏离起点多少（实测值，非判定依据）
        "slip_drift_note_m": (round(SLIP_DRIFT_NOTE_M, 2)
                              if abs(sweep_deg) >= 300 else None),
    }


def analyse(scan, steer=None, speed=None, seconds=None):
    beams = valid_beams(scan)
    sectors = {}
    for name, lo, hi in SECTORS:
        d = sector_min(beams, lo, hi)
        if name in sectors and sectors[name] is not None and d is not None:
            sectors[name] = min(sectors[name], d)
        elif name not in sectors or sectors[name] is None:
            sectors[name] = d

    rear_names = [n for n, _, _ in SECTORS if n.startswith("rear")]
    rear_blind = any(sectors.get(n) is None for n in rear_names)
    observed = [d for d in sectors.values() if d is not None]
    clearance = min(observed) if observed else None
    max_circle = max(0.0, clearance - HALF_WIDTH) if clearance else None

    out = {
        "clearance_m": round(clearance, 3) if clearance is not None else None,
        "max_circle_m": round(max_circle, 3) if max_circle is not None else None,
        "rear_blind": rear_blind,
        "sectors": {k: (round(v, 3) if v is not None else None)
                    for k, v in sectors.items()},
        "geometry": {
            "wheelbase_m": WHEELBASE,
            "half_width_m": HALF_WIDTH,
            "front_overhang_m": FRONT_OVERHANG,
            "rear_overhang_m": REAR_OVERHANG,
            "safety_margin_m": SAFETY_MARGIN,
        },
    }
    if None not in (steer, speed, seconds):
        out["sweep"] = swept_check(scan, steer, speed, seconds)
    return out


def main():
    try:
        import rospy
        from sensor_msgs.msg import LaserScan
    except Exception as exc:
        print("RESULT " + json.dumps({"ok": False, "reason": "no_ros",
                                      "detail": str(exc)}))
        return

    topic = sys.argv[1] if len(sys.argv) > 1 else DEFAULT_SCAN_TOPIC
    samples = max(MIN_VALID_FRAMES, int(sys.argv[2])) if len(sys.argv) > 2 else 10
    steer = float(sys.argv[3]) if len(sys.argv) > 3 else None
    speed = float(sys.argv[4]) if len(sys.argv) > 4 else None
    seconds = float(sys.argv[5]) if len(sys.argv) > 5 else None

    rospy.init_node("tt_space_probe", anonymous=True, disable_signals=True)

    worst = None
    frames = 0
    last_stamp = 0.0
    blocked = False
    lock = Lock()

    def on_scan(msg):
        nonlocal worst, frames, last_stamp, blocked
        stamp = msg.header.stamp.to_sec()
        with lock:
            if blocked or stamp <= last_stamp or not fresh_stamp(stamp, rospy.get_time()):
                return
            if last_stamp and not fresh_stamp(last_stamp, stamp):
                frames = 0
                worst = None
            last_stamp = stamp
            info = analyse(msg, steer, speed, seconds)
            sweep = info.get("sweep", {})
            if sweep.get("verdict") == "unsafe":
                worst, blocked = info, True
                return
            coverage = sweep.get("coverage") if sweep else has_coverage(valid_beams(msg))
            if not coverage or (sweep and sweep.get("verdict") != "safe"):
                frames = 0
                worst = None
                return
            if worst is None or info["clearance_m"] < worst["clearance_m"]:
                worst = info
            frames += 1

    subscription = rospy.Subscriber(topic, LaserScan, on_scan, queue_size=1)

    deadline = time.monotonic() + 10
    while time.monotonic() < deadline and not rospy.is_shutdown():
        with lock:
            if blocked or frames >= samples:
                break
        time.sleep(0.05)
    subscription.unregister()

    with lock:
        fresh = fresh_stamp(last_stamp, rospy.get_time())
        if not blocked and (worst is None or frames < samples or not fresh
                            or rospy.is_shutdown()):
            print("RESULT " + json.dumps({"ok": False, "frames": frames,
                                          "reason": "insufficient_fresh_coverage"}))
            return
        worst.update({"ok": True, "frames": frames, "fresh": fresh, "topic": topic})
        print("RESULT " + json.dumps(worst, ensure_ascii=False))


if __name__ == "__main__":
    main()
