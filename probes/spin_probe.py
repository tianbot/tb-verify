#!/usr/bin/env python3
"""转向互校探针：闭环转一整圈，同时记录 odom 与 IMU 各自的航向累积。

用途
----
架空段只能验证「IMU / 里程计有数据、频率对、静止时不漂」，
证明不了**走起来以后数据准不准**。落地转一整圈才能：
  · 比对里程计推算的航向与陀螺仪测得的航向是否一致
  · 检查转完一圈是否回到起点附近（闭合误差）

方向控制用 **IMU**（直接测量，不打滑），里程计只作对照。
这样两者才是独立来源，互校才有意义。

用法
----
    spin_probe.py <speed> <steer> <target_yaw_deg> <max_seconds> <label>
                  [cmd_topic] [odom_topic] [imu_topic] [abort_token]

话题由上位机按产品配置传入，探针里不写死任何产品名。

`steer` 的符号决定方向：正数左转（yaw 增大），负数右转。

`abort_token` 是**本轮独有**的取消令牌，由上位机每轮生成；中止文件是
`/tmp/tt_spin_abort_<abort_token>`。不传时退回旧的固定路径 `/tmp/tt_spin_abort`，
只用于手工调试 —— 固定路径会被上一轮的残留文件误伤：新进程一启动就看到
「中止」，还没发指令就退出（PR5 审查 P1-7）。

安全设计（五重）
----------------
1. 脚本内硬性拒绝超限参数，命令行值只能更严格
2. 每圈检查中止文件，存在即立即停车退出
   —— 用户点「停止」时由上位机创建该文件。这是唯一能打断
      正在旋转的车的手段：另开连接发零速会被本进程 20 Hz 覆盖。
3. 反向保护：实测航向与指令方向相反超过 30° 立即判异常停车
   —— 舵机接线反 / 参数符号错是**结构性错误**，继续转只会扩大损失。
   判定与上报同样用**带符号**的航向变化（`covered_deg` 只负责幅度）。
4. 反馈看门狗：运动中连续 `FEEDBACK_TIMEOUT_SEC` 秒没有有效 IMU 或
   odom 样本，立即停发指令并停车 —— 盲转的车会一直转到超时。
5. |yaw| 超出目标 30% 立即判定异常并停车；finally 里无论如何都发零速

计时一律用 `time.monotonic()`：`time.time()` 会被 NTP 校时跳变，
跳一次就能让超时永久失效或立刻触发。

输出一行 `RESULT {json}`。
"""
import json
import math
import os
import sys
import time

import rospy
from ackermann_msgs.msg import AckermannDrive
from nav_msgs.msg import Odometry
from sensor_msgs.msg import Imu

# 默认值只在手工调试时用到；正式调用一律由上位机传参
DEFAULT_CMD_TOPIC = "/tianracer/ackermann_cmd"
DEFAULT_ODOM_TOPIC = "/tianracer/odom"
DEFAULT_IMU_TOPIC = "/tianracer/imu_raw"

# 中止标志的路径前缀。实际路径由 abort_path(token) 拼出，每轮一个。
ABORT_PREFIX = "/tmp/tt_spin_abort"

# 硬编码上限：转圈比直线危险得多，必须由脚本自己守死
HARD_MAX_SPEED = 0.25      # m/s，转圈时轮胎侧向受力大，普通测试用不到这么快
HARD_MAX_STEER = 0.5       # rad，约 29°
HARD_MAX_SECONDS = 120.0   # 单方向最长 2 分钟
HARD_MAX_TARGET = 400.0    # 允许略超一圈，但不允许无限转

# 启动前等两路数据的上限（秒）
PREFLIGHT_SEC = 8.0

# 反馈看门狗：连续这么久收不到有效 IMU 或 odom 样本就判反馈中断并停车。
# 2.0 s 在 50 Hz 下是 100 帧 —— 丢一两帧不会误判，节点挂掉一定会触发。
FEEDBACK_TIMEOUT_SEC = 2.0

# 反向判定的角度阈值：实测航向与指令方向相反且超过这个量，判结构性错误。
# 30° 足以排除静止抖动，又远小于一圈 360°，不会误伤正常过冲。
DIRECTION_REVERSE_DEG = 30.0

# 判定「有效样本」至少要收到几帧（起点快照需要一点余量）
MIN_PREFLIGHT_SAMPLES = 3


def abort_path(token: str) -> str:
    """本轮独有的中止标志路径。

    固定文件名 `/tmp/tt_spin_abort` 的问题是：上一轮留下的文件会让
    本轮一启动就以为「用户要停」，一次指令都不发（PR5 审查 P1-7）。
    """
    token = (token or "").strip()
    return f"{ABORT_PREFIX}_{token}" if token else ABORT_PREFIX


def finite_all(values) -> bool:
    """所有值都是有限数（非 nan / inf / None）。

    只数帧数是不够的：传感器节点活着但吐 nan 时，帧数照样涨，
    航向累积却全是 nan，判定永远不成立 —— 车会一直转到超时。
    """
    for value in values:
        try:
            if not math.isfinite(float(value)):
                return False
        except (TypeError, ValueError):
            return False
    return True


def direction_reversed(commanded_sign: float, travelled_deg: float,
                       threshold: float = DIRECTION_REVERSE_DEG) -> bool:
    """实测航向变化是否与指令方向相反且超过阈值。

    `travelled_deg` 必须是**带符号**的航向变化。指令 +360° 时实测
    −360°（完全反向）在这里判 True；实测 +358°（正常过冲）判 False。
    """
    if not commanded_sign:
        return False
    return travelled_deg * commanded_sign < -abs(threshold)


def sample_is_fresh(state: dict, now: float,
                    timeout: float = FEEDBACK_TIMEOUT_SEC) -> bool:
    """这一路最近一次有效样本是否还在 `timeout` 秒以内。"""
    last = state.get("last_mono")
    if state.get("valid", 0) <= 0 or last is None:
        return False
    return (now - last) < timeout


def feedback_lost_reason(now: float, odom_state: dict, imu_state: dict,
                         timeout: float = FEEDBACK_TIMEOUT_SEC) -> str:
    """运动中哪一路反馈断了；两路都新鲜时返回空串。

    两路缺一不可：IMU 是方向控制量，odom 是互校对照量。
    任何一路连续 `timeout` 秒没有有效样本，都不该继续盲转。
    """
    for state, label in ((odom_state, "里程计"), (imu_state, "IMU")):
        last = state.get("last_mono")
        if state.get("valid", 0) <= 0 or last is None:
            return f"{label}从未收到有效样本"
        gap = now - last
        if gap >= timeout:
            return f"{label}已 {gap:.1f} 秒没有有效样本"
    return ""


def wrap(angle: float) -> float:
    """把角度归一到 [-pi, pi]。"""
    return (angle + math.pi) % (2 * math.pi) - math.pi


def quat_to_yaw(x: float, y: float, z: float, w: float) -> float:
    return math.atan2(2 * (w * z + x * y), 1 - 2 * (y * y + z * z))


def covered_deg(total_rad: float, base_rad: float) -> float:
    """已转过的角度，**单位：度**。

    `YawTracker.total` 是弧度（`quat_to_yaw` 用 atan2，再累加 wrap 的弧度差），
    而目标角度与异常阈值来自命令行参数，是度。两者直接比会永远不成立：
    转满 360° 只累积 6.28，而阈值写着 360。

    曾经就是这样：探针一直不判 reached，车转到超时才停。
    实车表现为左右各转 91 秒、累积 600~900°、闭合误差 1.4 m。

    判定（`travelled >= stop_at`）与上报（`imu_yaw_deg`）都走这个函数，
    单位只在这里定一次。

    **这里只算幅度**。方向由上层用带符号的差值单独判
    （见 `direction_reversed`）—— 取绝对值后左右转向看起来一模一样，
    正是「方向完全相反仍判 PASS」的根因（PR5 审查 P1-6）。
    """
    return math.degrees(abs(total_rad - base_rad))


class YawTracker:
    """累积航向变化，正确处理 ±180° 跨越和超过一圈的情况。

    直接用「末值 - 初值」是错的：转一圈回到 0°，差值算出来是 0。
    """

    def __init__(self):
        self.total = 0.0
        self._prev = None
        self.samples = 0

    def update(self, yaw: float) -> float:
        if self._prev is None:
            self._prev = yaw
        else:
            self.total += wrap(yaw - self._prev)
            self._prev = yaw
            self.samples += 1
        return self.total

    @property
    def degrees(self) -> float:
        return math.degrees(self.total)


def publish(pub, speed, steer, times=6):
    msg = AckermannDrive()
    msg.speed = float(speed)
    msg.steering_angle = float(steer)
    for _ in range(times):
        pub.publish(msg)
        rospy.sleep(0.02)


def main():
    speed = float(sys.argv[1]) if len(sys.argv) > 1 else 0.12
    steer = float(sys.argv[2]) if len(sys.argv) > 2 else 0.35
    target = float(sys.argv[3]) if len(sys.argv) > 3 else 360.0
    max_seconds = float(sys.argv[4]) if len(sys.argv) > 4 else 90.0
    label = sys.argv[5] if len(sys.argv) > 5 else "spin"
    cmd_topic = sys.argv[6] if len(sys.argv) > 6 else DEFAULT_CMD_TOPIC
    odom_topic = sys.argv[7] if len(sys.argv) > 7 else DEFAULT_ODOM_TOPIC
    imu_topic = sys.argv[8] if len(sys.argv) > 8 else DEFAULT_IMU_TOPIC
    abort_token = sys.argv[9] if len(sys.argv) > 9 else ""
    abort_file = abort_path(abort_token)

    # 参数只能收紧，不能放宽硬上限
    if abs(speed) > HARD_MAX_SPEED:
        print("RESULT " + json.dumps({
            "ok": False, "reason": "safety_limit",
            "detail": f"speed={speed} 超过硬上限 {HARD_MAX_SPEED} m/s"}))
        return
    if abs(steer) > HARD_MAX_STEER:
        print("RESULT " + json.dumps({
            "ok": False, "reason": "safety_limit",
            "detail": f"steer={steer} 超过硬上限 {HARD_MAX_STEER} rad"}))
        return
    if abs(target) > HARD_MAX_TARGET:
        print("RESULT " + json.dumps({
            "ok": False, "reason": "safety_limit",
            "detail": f"target={target} 超过硬上限 {HARD_MAX_TARGET}°"}))
        return
    if max_seconds <= 0 or max_seconds > HARD_MAX_SECONDS:
        print("RESULT " + json.dumps({
            "ok": False, "reason": "safety_limit",
            "detail": f"max_seconds={max_seconds} 超过硬上限 {HARD_MAX_SECONDS}s"}))
        return

    # 只清本轮自己的中止标志。
    # 别人的（上一轮的）标志不归本进程管 —— 用固定路径时正是它们让本轮一启动就退。
    try:
        os.remove(abort_file)
    except OSError:
        pass

    rospy.init_node("tt_spin_probe", anonymous=True, disable_signals=True)
    pub = rospy.Publisher(cmd_topic, AckermannDrive, queue_size=10)

    deadline = time.monotonic() + 10
    while pub.get_num_connections() == 0 and time.monotonic() < deadline:
        rospy.sleep(0.2)
    if pub.get_num_connections() == 0:
        print("RESULT " + json.dumps({"ok": False, "reason": "no_subscriber"}))
        return

    odom_tracker = YawTracker()
    imu_tracker = YawTracker()
    start_pos = {"x": None, "y": None}
    end_pos = {"x": None, "y": None}
    # 每一路的「有效样本」状态：帧数、被丢弃的坏帧数、最后一帧的时间戳（单调时钟）
    odom_state = {"valid": 0, "bad": 0, "last_mono": None}
    imu_state = {"valid": 0, "bad": 0, "last_mono": None}

    def on_odom(msg):
        p = msg.pose.pose.position
        q = msg.pose.pose.orientation
        if not finite_all((p.x, p.y, q.x, q.y, q.z, q.w)):
            odom_state["bad"] += 1
            return
        yaw = quat_to_yaw(q.x, q.y, q.z, q.w)
        if not math.isfinite(yaw):
            odom_state["bad"] += 1
            return
        if start_pos["x"] is None:
            start_pos["x"], start_pos["y"] = p.x, p.y
        end_pos["x"], end_pos["y"] = p.x, p.y
        odom_tracker.update(yaw)
        odom_state["valid"] = odom_tracker.samples
        odom_state["last_mono"] = time.monotonic()

    def on_imu(msg):
        q = msg.orientation
        # orientation 无效时两种表现：全零四元数，或 nan/inf。
        # 两种都不算有效样本 —— 旧版只判全零，nan 会被当成真数据累加，
        # 于是 travelled 永远是 nan，判定永不成立（PR5 审查 P1-7）。
        if not finite_all((q.x, q.y, q.z, q.w)):
            imu_state["bad"] += 1
            return
        if q.w == 0.0 and q.x == 0.0 and q.y == 0.0 and q.z == 0.0:
            imu_state["bad"] += 1
            return
        yaw = quat_to_yaw(q.x, q.y, q.z, q.w)
        if not math.isfinite(yaw):
            imu_state["bad"] += 1
            return
        imu_tracker.update(yaw)
        imu_state["valid"] = imu_tracker.samples
        imu_state["last_mono"] = time.monotonic()

    rospy.Subscriber(odom_topic, Odometry, on_odom, queue_size=50)
    rospy.Subscriber(imu_topic, Imu, on_imu, queue_size=50)

    # 等两路数据都到，否则起点位置和初始 yaw 会漏
    wait_until = time.monotonic() + PREFLIGHT_SEC
    while time.monotonic() < wait_until:
        if (odom_state["valid"] >= MIN_PREFLIGHT_SAMPLES
                and imu_state["valid"] >= MIN_PREFLIGHT_SAMPLES):
            break
        rospy.sleep(0.1)

    # ---- 运动前：两路都要「新鲜且有限」的样本，否则不发车 ----
    # 旧版只检查 odom 帧数，IMU 一帧没有也照样发指令，车盲转到超时。
    now = time.monotonic()
    problems = []
    if odom_state["valid"] < MIN_PREFLIGHT_SAMPLES:
        problems.append((
            "no_odom",
            f"{PREFLIGHT_SEC:.0f} 秒内只收到 {odom_state['valid']} 帧有效里程计"
            f"（丢弃 {odom_state['bad']} 帧 nan/inf）"))
    elif not sample_is_fresh(odom_state, now):
        problems.append((
            "no_odom",
            f"里程计最后一帧有效样本在 {now - odom_state['last_mono']:.1f} 秒前，"
            "不是新鲜数据"))
    if imu_state["valid"] < MIN_PREFLIGHT_SAMPLES:
        problems.append((
            "no_imu",
            f"{PREFLIGHT_SEC:.0f} 秒内只收到 {imu_state['valid']} 帧有效 IMU 姿态"
            f"（丢弃 {imu_state['bad']} 帧 nan/inf 或全零四元数）"))
    elif not sample_is_fresh(imu_state, now):
        problems.append((
            "no_imu",
            f"IMU 最后一帧有效姿态在 {now - imu_state['last_mono']:.1f} 秒前，"
            "不是新鲜数据"))
    if problems:
        reason = problems[0][0]
        print("RESULT " + json.dumps({
            "ok": False, "reason": reason,
            "detail": "；".join(text for _r, text in problems),
            "odom_samples": odom_state["valid"],
            "imu_samples": imu_state["valid"],
            "odom_bad_samples": odom_state["bad"],
            "imu_bad_samples": imu_state["bad"],
            "abort_token": abort_token,
        }, ensure_ascii=False))
        return

    # 记录起始位置快照（等数据稳定后再取）
    p0 = dict(start_pos)
    odom0 = odom_tracker.total
    imu0 = imu_tracker.total

    sign = 1.0 if target >= 0 else -1.0
    stop_at = abs(target)
    anomaly_at = stop_at * 1.3

    cmd = AckermannDrive()
    cmd.speed = speed
    cmd.steering_angle = steer
    rate = rospy.Rate(20)
    t0 = time.monotonic()
    aborted = False
    anomaly = ""
    reached = False
    reason = ""                 # user_abort / feedback_lost / direction_reversed / timeout / overshoot
    feedback_lost = False
    reversed_direction = False

    try:
        while not rospy.is_shutdown():
            now = time.monotonic()
            if now - t0 > max_seconds:
                reason = "timeout"
                anomaly = f"超时 {max_seconds:.0f}s 未达到 {stop_at:.0f}°"
                break

            # 用户点停止：上位机会创建本轮专属的中止文件
            if os.path.exists(abort_file):
                aborted = True
                reason = "user_abort"
                break

            # 反馈中断：任一路连续 FEEDBACK_TIMEOUT_SEC 秒没有有效样本
            stale = feedback_lost_reason(
                now, odom_state, imu_state, FEEDBACK_TIMEOUT_SEC)
            if stale:
                aborted = True
                feedback_lost = True
                reason = "feedback_lost"
                anomaly = f"反馈中断（{stale}），已停车"
                break

            # 方向保护必须排在 reached 之前：反着转 360° 时幅度同样到 360，
            # 先判幅度就会把「完全反向」当成功（PR5 审查 P1-6）。
            signed_travelled = math.degrees(imu_tracker.total - imu0)
            if direction_reversed(sign, signed_travelled):
                aborted = True
                reversed_direction = True
                reason = "direction_reversed"
                anomaly = (f"转向方向相反：指令 {sign:+.0f} 方向，"
                           f"实测航向变化 {signed_travelled:+.0f}°")
                break

            # 单位统一由 covered_deg() 负责（弧度 → 度）。
            # `stop_at` / `anomaly_at` 是度，这里必须是度才能比较。
            travelled = covered_deg(imu_tracker.total, imu0)
            if travelled >= anomaly_at:
                reason = "overshoot"
                anomaly = (f"已转过 {travelled:.0f}°，"
                           f"超出目标 {stop_at:.0f}° 的 30%，判定异常")
                break
            if travelled >= stop_at:
                reached = True
                break

            pub.publish(cmd)
            rate.sleep()
    finally:
        try:
            publish(pub, 0.0, 0.0)
        except Exception:
            pass

    # 停车后再采一小段，让最后一帧数据落地
    rospy.sleep(1.2)

    imu_total = math.degrees(imu_tracker.total - imu0)
    odom_total = math.degrees(odom_tracker.total - odom0)
    duration = time.monotonic() - t0

    closure = None
    if None not in (p0.get("x"), p0.get("y"), end_pos.get("x"), end_pos.get("y")):
        closure = math.hypot(end_pos["x"] - p0["x"], end_pos["y"] - p0["y"])

    print("RESULT " + json.dumps({
        "ok": True,
        "label": label,
        "aborted": aborted,
        "reached": reached,
        "anomaly": anomaly,
        "reason": reason,
        "feedback_lost": feedback_lost,
        "direction_reversed": reversed_direction,
        "target_deg": target,
        "imu_yaw_deg": round(imu_total, 2),
        "odom_yaw_deg": round(odom_total, 2),
        "yaw_diff_deg": round(abs(imu_total - odom_total), 2),
        "closure_m": round(closure, 4) if closure is not None else None,
        "duration": round(duration, 2),
        "samples": odom_tracker.samples,
        "imu_samples": imu_tracker.samples,
        "odom_bad_samples": odom_state["bad"],
        "imu_bad_samples": imu_state["bad"],
        "imu_source": "orientation",
        "abort_token": abort_token,
        "speed_cmd": speed,
        "steer_cmd": steer,
    }, ensure_ascii=False))


if __name__ == "__main__":
    main()
