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
本探针按「圆环 × 角向扇区」算，并修掉四类会漏判的几何错误（PR5 审查 P1-8）：

  * 雷达点先从**雷达光心**平移到车体原点（雷达装在 LIDAR_OFFSET_X 处，
    旧实现把它当原点，等于把整个世界沿 x 挪了 0.175 m）；
  * 判定带在车体扫掠带两侧各外扩 SAFETY_MARGIN（0.15 m）——
    障碍离车体再留 15 cm 才算 safe；
  * 扇区按车体**四角的极角**展开，不是一条射线
    （0.35 rad 时前角比后轴射线超前约 35°，旧实现只给 5° 余量）；
  * 倒车（speed < 0）时旋向相反，扇区随之翻转。

几何是**保守包络**而不是精确多边形：圆环 + 扇区都比车体真实扫过的
区域大一些，误差只往「更严」的方向偏。

用法
----
    space_probe.py [scan_topic] [samples] [steer_rad] [speed] [seconds]

给了 steer/speed/seconds 就额外判定这一次动作是否安全：

    sweep.verdict      "safe" / "unsafe" / "unknown"
    sweep.conflict_m   判定带内最近障碍到带边的距离（越小越危险）
    sweep.margin_m     带外最近障碍到带边的距离（越大越宽裕）
    sweep.annulus      内/外半径、判定带、扫过角度与角向扇区

不给就只报告空间本身（clearance_m / max_circle_m）。
"""

from __future__ import annotations

import json
import math
import sys

DEFAULT_SCAN_TOPIC = "/tianracer/scan"

# ---- 车体几何（T110）。转圈判定用，宁可保守 ----
WHEELBASE = 0.255        # 轴距，2026-11-10 实测
HALF_WIDTH = 0.115       # 半车宽
FRONT_OVERHANG = 0.16    # 前轴到车头
REAR_OVERHANG = 0.10     # 后轴到车尾
# 判定时额外留的余量（米）。**两侧都外扩**：判定带 = [内半径-0.15, 外半径+0.15]。
# 语义是「障碍离车体还留 15 cm 才算 safe」。旧实现定义了它却没用 —— 余量形同虚设。
SAFETY_MARGIN = 0.15

# ---- 雷达安装位置（PR5 审查 P1-8）----
# 雷达光心不在后轴原点，而在车体坐标 (+LIDAR_OFFSET_X, 0)：后轴前方 0.175 m。
#
# 数值来源：本文件 2026-11-10 版注释里记下的「雷达自身 0.175 m 前移」，
# 是当初按 T110 实车安装位置写下的值。**本仓库没有 TF/URDF 佐证**
# （车的 description 在车上，不在仓库里），所以标记为「未独立核实」。
# 要坐实，在车上跑：
#     rosrun tf tf_echo tianracer/base_link tianracer/laser
# 读 Translation.x，改这里并把 LIDAR_OFFSET_VERIFIED 置 True。
#
# 为什么必须修：旧实现忽略这 0.175 m，等于把所有回波沿车体 x 轴反向平移
# 0.175 m。误差方向取决于点在车的哪一侧，**不是保守方向** —— 后面的点会被
# 算近、前面的点会被算远，两种都会漏判（见 swept_check 里的注释）。
LIDAR_OFFSET_X = 0.175
LIDAR_OFFSET_VERIFIED = False   # 未用 TF 核实过，报告里会如实标注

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

# ---- 空间判定的数据充分性门槛（PR5 审查 P0-2）----
#
# 审查意见："空扫描或全为无效量程时，`hits` 仍为零并返回 `safe` ……
# 要求最低有效帧数，任何缺失或未知结果都阻止发车。"
#
# 只判 `valid_points == 0` 是不够的：360 束里只回来 1 束也算"有数据"，
# 而那 1 束恰好在另一侧 —— 等于用 0.3% 的视野宣布整圈安全。
# 取 30 束（360 束的 8.3%）：低到能容下正常遮挡，高到不至于被
# 几束回波忽悠。
MIN_VALID_BEAMS = 30

# 扫描时间戳的最大允许年龄（秒）。雷达停发、话题卡住、数据被缓存重发，
# 都会表现为"有一帧" —— 但那一帧可能来自几分钟前。拿旧帧判安全后发车，
# 等于拿历史快照看当下的障碍。
MAX_SCAN_AGE_SEC = 2.0

FAR_M = 30.0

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


def valid_range(value) -> bool:
    return value is not None and math.isfinite(value) and 0.0 < value < FAR_M


def sector_min(scan, lo_deg, hi_deg):
    best = None
    angle = scan.angle_min
    for r in scan.ranges:
        deg = math.degrees(angle)
        in_sector = (lo_deg <= deg <= hi_deg) if lo_deg <= hi_deg else \
                    (deg >= lo_deg or deg <= hi_deg)
        if in_sector and valid_range(r):
            best = r if best is None else min(best, r)
        angle += scan.angle_increment
    return best


def car_points():
    """车体矩形的四个角（后轴为原点，x 向前，y 向左）。"""
    return [
        (FRONT_OVERHANG + WHEELBASE, HALF_WIDTH),
        (FRONT_OVERHANG + WHEELBASE, -HALF_WIDTH),
        (-REAR_OVERHANG, HALF_WIDTH),
        (-REAR_OVERHANG, -HALF_WIDTH),
    ]


def annulus(turn_radius: float):
    """绕回转中心转整圈时，车体扫过的圆环内/外半径。

    两个值对矩形车身都是**精确**的，不是保守估值：

    * 内半径 = 近侧车身（y=±HALF_WIDTH）到圆心的最近距离。圆弧上最近点在
      x=0（后轴正横），所以是 R - HALF_WIDTH；R 小于半车宽时圆心落在车身里，
      此时内半径取 0 而不是 |R-W/2|（旧写法会凭空放出中间的环，更松）。
    * 外半径 = 四个**角点**里最远的那个。角点带 ±HALF_WIDTH 与
      FRONT_OVERHANG + WHEELBASE / -REAR_OVERHANG，所以前后悬自然包在内。

    旧实现的内环也是 R-HALF_WIDTH，但角向只当一条射线（见 swept_check），
    两者叠在一起才漏判 —— 只修半径不修角度是不够的。
    """
    inner = max(0.0, turn_radius - HALF_WIDTH)
    outer = 0.0
    for x, y in car_points():
        d = math.hypot(x, y - turn_radius)
        outer = max(outer, d)
    return inner, outer


def rel_angle(deg: float, ref_deg: float) -> float:
    """把绝对极角折算到相对角 (-180, 180]，便于跨 ±180° 比较。"""
    return ((deg - ref_deg + 180.0) % 360.0) - 180.0


def turn_ref_deg(cy: float) -> float:
    """回转中心指向后轴原点的方向角（左转 -90°，右转 +90°）。

    用它当相对角的 0 点：它落在车身的角向跨度**中间**（只要圆心不在车里），
    于是四角的相对角不会跨 ±180°，min/max 才有意义。
    """
    return math.degrees(math.atan2(-cy, 0.0))


def body_rel_span(cy: float):
    """车体四角在回转中心坐标系里的相对角跨度 (rel_min, rel_max)，单位度。

    这是 P1-8 的第三条：车体不是一个点、也不是一条射线。前角
    (FRONT_OVERHANG + WHEELBASE, ±HALF_WIDTH) 与前轮较远，在回转中心看来
    比后轴射线**超前**；后角 REAR_OVERHANG 则落后。0.35 rad 时左转的跨度约
    是 -9.7° ~ +35.4° —— 旧实现只给 5° 余量，前角那 30° 全靠运气。

    镜像对称：右转时 cy 取负，四角集合不变，符号整体翻转。
    """
    ref = turn_ref_deg(cy)
    rels = [rel_angle(math.degrees(math.atan2(y - cy, x)), ref)
            for x, y in car_points()]
    return min(rels), max(rels)


def in_arc(rel_deg: float, lo_deg: float, hi_deg: float) -> bool:
    """rel_deg 是否落在模 360 的扇区 [lo, hi] 内（已是相对角）。"""
    width = hi_deg - lo_deg
    if width >= 360.0:      # 扫满一圈（大转角 + 长时间）→ 全向都算
        return True
    return ((rel_deg - lo_deg) % 360.0) <= width


def swept_check(scan, steer_rad, speed, seconds, wheelbase=WHEELBASE,
                now=None):
    """判定按给定参数跑 seconds 秒是否会碰。

    把每个雷达点从「雷达坐标系」平移到「车体坐标系」、再变换到「回转中心
    坐标系」，看它是否落在「车体扫过的扇形环 + SAFETY_MARGIN 外扩」里。
    落入即视为会碰。

    几何口径（P1-8）：
      * 雷达平移 LIDAR_OFFSET_X（不是原点）；
      * 判定带 = [inner - 0.15, outer + 0.15]，余量**两侧都外扩**；
      * 角向 = 车体四角的相对角跨度再各向展开 sweep_deg，两端还加一个
        由 0.15 m 换算来的角向余量；
      * speed < 0 时旋向反过来（左转前进 CCW / 左转倒车 CW）。

    `now` 是当前时刻（epoch 秒）。传入时才会校验扫描时间戳的新鲜度：
    时间戳缺失、为 0（未填充）或龄期超过 `MAX_SCAN_AGE_SEC` 都判 `unknown`。
    `now=None`（默认）表示不检查 —— 只有单测会这样用，
    真实探针 `main()` 必须传，否则等于没有这道检查。
    """
    if abs(steer_rad) < 1e-3:
        return {"verdict": "unknown", "reason": "转角为 0，是直线"}

    # ---- 数据新鲜度（PR5 审查 P0-2）----
    # 只在调用方给了 `now` 时检查。拿旧帧判安全后发车，等于拿历史快照
    # 看当下的障碍 —— 雷达停发、话题卡住、缓存重发都表现为「有一帧」。
    if now is not None:
        stamp = getattr(getattr(scan, "header", None), "stamp", None)
        stamp_sec = (getattr(stamp, "secs", 0) or 0) + \
                    (getattr(stamp, "nsecs", 0) or 0) / 1e9
        if not stamp_sec:
            return {"verdict": "unknown",
                    "reason": "扫描时间戳为 0（未填充），无法确认数据新鲜度"}
        age = now - stamp_sec
        if age > MAX_SCAN_AGE_SEC:
            return {"verdict": "unknown",
                    "reason": f"扫描数据过期：龄期 {age:.1f}s 超过 "
                              f"{MAX_SCAN_AGE_SEC:.1f}s，雷达可能已停发"}
        # 时间戳来自未来同样可疑（时钟跳变 / 伪造帧）
        if age < -MAX_SCAN_AGE_SEC:
            return {"verdict": "unknown",
                    "reason": f"扫描时间戳晚于当前时刻 {-age:.1f}s，时钟可能不一致"}

    turn_radius = wheelbase / math.tan(abs(steer_rad))
    inner, outer = annulus(turn_radius)

    omega = abs(speed) / turn_radius                    # rad/s
    sweep_deg = math.degrees(omega * seconds)           # 扫过角度（正值）

    # ---- 判定带：SAFETY_MARGIN 真正生效（P1-8 第二条）----
    # inner/outer 是「车体扫掠范围」的边界。障碍贴在外沿/内沿上就是会擦到，
    # 所以判定要在**两侧**各外扩 0.15 m：带内的才算 unsafe，带外才算留够了余量。
    #   inner_check 取 max(0, ...)：内环塌到 0 时不能变成负数（那会把
    #   「车身边上」也算成安全区）。
    inner_check = max(0.0, inner - SAFETY_MARGIN)
    outer_check = outer + SAFETY_MARGIN

    # 默认不加打滑余量：实测表明漂移在扫掠范围之内，不是向外扩。
    # 打开 SLIP_INFLATE 会把保守度提高，但也可能把可行场地误判为不可行。
    slip_allow = (SLIP_DRIFT_NOTE_M * min(1.0, sweep_deg / 360.0)
                  if SLIP_INFLATE else 0.0)

    sign = 1.0 if steer_rad > 0 else -1.0
    cy = sign * turn_radius                             # 回转中心（车体坐标）
    ref = turn_ref_deg(cy)

    # ---- 车体角向跨度（P1-8 第三条：车不是一条射线）----
    # 车体四角在回转中心看来有几十度的张角（0.35 rad 左转：-9.7° ~ +35.4°）。
    # 旧实现只拿后轴射线 + 5° 当扇区，前角超前的那 ~30° 根本没算，
    # 于是停在车头前方的障碍会被当成弧外放过。
    body_lo, body_hi = body_rel_span(cy)
    if body_hi - body_lo > 180.0:
        # 圆心落在车身里（R <= 半车宽）时车体包住圆心，角向等于整圈。
        # 保守：全向都算扫到（宁可报不安全，不能报漏）。
        body_lo, body_hi = 0.0, 360.0

    # ---- 扫掠方向（P1-8 第四条：倒车）----
    # 左转前进 = 绕回转中心逆时针（CCW）；右转前进 = 顺时针（CW）；
    # 倒车时两两互换（ω = v/R 带 speed 符号）。旧实现只看 steer 不看 speed，
    # 倒车时把扇区算到相反的一侧 —— 车尾撞上去了，判定还说「弧外没事」。
    ccw = (steer_rad > 0) == (speed >= 0)
    if ccw:
        win_lo, win_hi = body_lo, body_hi + sweep_deg
    else:
        win_lo, win_hi = body_lo - sweep_deg, body_hi

    outer_band = outer_check + slip_allow

    # ---- 区分两类危险 ----
    # 之前的 `worst_m` 把「真的落在带内（会撞）」与「带外但余量不够」
    # 混成一个数，现场看不出差在哪。现在分开算：
    #   conflict_m  落在 [inner_check, outer_band] 内的最近点（越小越危险）
    #   margin_m    带外障碍到带边缘的距离，越小越紧（仅作参考）
    conflict = None      # 带内最近点离带边的距离（始终 >= 0，0 = 贴着带边）
    margin = None        # 带外最近障碍到带边缘的距离
    hits = 0
    valid_points = 0     # 全量程内有效点的总数（不限扇区）
    angle = scan.angle_min
    for r in scan.ranges:
        deg = math.degrees(angle)
        angle += scan.angle_increment
        if not valid_range(r):
            continue
        valid_points += 1
        # ---- 雷达点 → 车体坐标（P1-8 第一条）----
        # 回波是自**雷达光心**量出去的，光心在 (+LIDAR_OFFSET_X, 0)。
        # 旧实现直接从原点算，等于把整车沿 x 反向挪了 0.175 m：
        # 车后方的点被算近 0.175 m（漏判），车前方的点被算远 0.175 m（也漏判），
        # 所以旧注释「忽略前移偏保守」是错的 —— 误差方向取决于点在车哪一侧。
        rad = math.radians(deg)
        px = LIDAR_OFFSET_X + r * math.cos(rad)
        py = r * math.sin(rad)
        dx, dy = px, py - cy
        dist = math.hypot(dx, dy)
        rel = rel_angle(math.degrees(math.atan2(dy, dx)), ref)

        # 安全余量的**角向**部分：0.15 m 的圆盘在该点处张开的半角。
        # 点离回转中心越近，同样的 0.15 m 张开的角度越大（asin 给出准确值）；
        # 近到 d <= 0.15 时直接给 90°——该点几乎贴着回转中心，任何方向都算。
        tol = (90.0 if dist <= SAFETY_MARGIN
               else math.degrees(math.asin(SAFETY_MARGIN / dist)))
        if not in_arc(rel, win_lo - tol, win_hi + tol):
            continue                     # 弧外的不算（已含 0.15 m 角向余量）

        if inner_check <= dist <= outer_band:
            # 在判定带内（车体扫掠带 + 0.15 m 余量）—— 车会碰上
            hits += 1
            near = min(dist - inner_check, outer_band - dist)
            conflict = near if conflict is None else min(conflict, near)
        else:
            gap = min(abs(dist - inner_check), abs(dist - outer_band))
            margin = gap if margin is None else min(margin, gap)

    # 三态，不是两态。
    #
    # 曾经是 `"unsafe" if hits else "safe"`：hits 只在有效量程点落环时累加，
    # 于是全 NaN 的帧也得出「安全」。PR5 审查 P0-2 用 360 个 NaN 复现。
    #
    # 只判 `== 0` 仍然不够：360 束里回来 1 束也算「有数据」，
    # 而那 1 束可能在另一侧 —— 等于用 0.3% 的视野宣布整圈安全。
    # 所以要有最低帧数。
    short = valid_points < MIN_VALID_BEAMS
    if short:
        verdict = "unknown"
    else:
        verdict = "unsafe" if hits else "safe"
    return {
        "verdict": verdict,
        "conflict_m": round(conflict, 3) if conflict is not None else None,
        "margin_m": round(margin, 3) if margin is not None else None,
        "points_in_sweep": hits,
        "valid_points": valid_points,
        "min_valid_beams": MIN_VALID_BEAMS,
        "reason": (f"有效测距点 {valid_points} 束，低于最低要求 "
                   f"{MIN_VALID_BEAMS} 束，无法判断空间是否安全 "
                   f"（其余为 nan/inf 或超量程）") if short else "",
        # 几何口径全量落盘：现场报告要能看出这次判定用的是哪个包络。
        # `safe_*` 字段带 SAFETY_MARGIN，判 unsafe 看的就是这两个值 ——
        # 不带余量的 `inner_m` / `outer_m` 只是车体本身的范围，仅供对照。
        "annulus": {
            "inner_m": round(inner, 3),
            "outer_m": round(outer, 3),
            "inner_safe_m": round(inner_check, 3),
            "outer_safe_m": round(outer_check, 3),
            "outer_with_slip_m": round(outer_band, 3),
            "safety_margin_m": SAFETY_MARGIN,
            "slip_allowance_m": round(slip_allow, 3),
            "turn_radius_m": round(turn_radius, 3),
            "sweep_deg": round(sweep_deg, 1),
            # 角向扇区：车体四角张角 + 已扫过的角度（相对回转中心指向后轴的方向）
            "body_deg": [round(body_lo, 1), round(body_hi, 1)],
            "arc_deg": [round(win_lo, 1), round(win_hi, 1)],
            "direction": "ccw" if ccw else "cw",
            "reversing": speed < 0,
        },
        # 雷达安装偏移是**未经 TF 核实**的常量。写进报告而不是默默用掉：
        # 如果实车是 0.15 或 0.20，这里的判定就会系统偏移几厘米。
        "lidar_offset": {
            "x_m": LIDAR_OFFSET_X,
            "verified": LIDAR_OFFSET_VERIFIED,
            "note": ("雷达前移量未经 TF 核实"
                     if not LIDAR_OFFSET_VERIFIED else "已核实"),
        },
        # 提示项：整圈跑完车会偏离起点多少（实测值，非判定依据）
        "slip_drift_note_m": (round(SLIP_DRIFT_NOTE_M, 2)
                              if abs(sweep_deg) >= 300 else None),
    }


def analyse(scan, steer=None, speed=None, seconds=None, now=None):
    sectors = {}
    for name, lo, hi in SECTORS:
        d = sector_min(scan, lo, hi)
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
            "lidar_offset_x_m": LIDAR_OFFSET_X,
            "lidar_offset_verified": LIDAR_OFFSET_VERIFIED,
        },
    }
    if None not in (steer, speed, seconds):
        out["sweep"] = swept_check(scan, steer, speed, seconds, now=now)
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
    samples = int(sys.argv[2]) if len(sys.argv) > 2 else 10
    steer = float(sys.argv[3]) if len(sys.argv) > 3 else None
    speed = float(sys.argv[4]) if len(sys.argv) > 4 else None
    seconds = float(sys.argv[5]) if len(sys.argv) > 5 else None

    rospy.init_node("tt_space_probe", anonymous=True, disable_signals=True)

    worst = None
    frames = [0]

    def on_scan(msg):
        nonlocal worst
        info = analyse(msg, steer, speed, seconds,
                       now=rospy.Time.now().to_sec() if rospy else None)
        if worst is None:
            worst = info
        else:
            if info["clearance_m"] is not None and (
                    worst["clearance_m"] is None
                    or info["clearance_m"] < worst["clearance_m"]):
                worst["clearance_m"] = info["clearance_m"]
                worst["max_circle_m"] = info["max_circle_m"]
                worst["sectors"] = info["sectors"]
            if "sweep" in info:
                prev = worst.get("sweep") or {}
                cur = info["sweep"]
                if prev.get("verdict") == "unsafe" or cur.get("verdict") == "unsafe":
                    worst["sweep"] = cur if cur.get("verdict") == "unsafe" else prev
                elif prev.get("margin_m") is None or (
                        cur.get("margin_m") is not None
                        and cur["margin_m"] < prev["margin_m"]):
                    worst["sweep"] = cur
        frames[0] += 1

    rospy.Subscriber(topic, LaserScan, on_scan, queue_size=5)

    deadline = rospy.Time.now().to_sec() + 10
    while rospy.Time.now().to_sec() < deadline and frames[0] < samples:
        if rospy.is_shutdown():
            break
        rospy.sleep(0.1)

    if worst is None:
        print("RESULT " + json.dumps({"ok": False, "reason": "no_scan",
                                      "detail": f"10 秒内没收到 {topic}"}))
        return

    worst.update({"ok": True, "frames": frames[0], "topic": topic})
    print("RESULT " + json.dumps(worst, ensure_ascii=False))


if __name__ == "__main__":
    main()
