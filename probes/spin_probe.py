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
                  [cmd_topic] [odom_topic] [imu_topic] [abort_file]

话题由上位机按产品配置传入，探针里不写死任何产品名。

`steer` 的符号决定方向：正数左转（yaw 增大），负数右转。

安全设计（四重）
----------------
1. 脚本内硬性拒绝超限参数，命令行值只能更严格
2. 循环中检查本轮中止文件，存在即停车退出
   —— 用户点「停止」时由上位机创建该文件。这是唯一能打断
      正在旋转的车的手段：另开连接发零速会被本进程 20 Hz 覆盖。
3. |yaw| 超出目标 30% 立即判定异常并停车
4. finally 里无论如何都发零速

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
ABORT_FILE = "/tmp/tt_spin_abort"

# 硬编码上限：转圈比直线危险得多，必须由脚本自己守死
HARD_MAX_SPEED = 0.25      # m/s，转圈时轮胎侧向受力大，普通测试用不到这么快
HARD_MAX_STEER = 0.5       # rad，约 29°
HARD_MAX_SECONDS = 120.0   # 单方向最长 2 分钟
HARD_MAX_TARGET = 400.0    # 允许略超一圈，但不允许无限转
MAX_FEEDBACK_AGE = 0.5
REVERSE_TOLERANCE_DEG = 5.0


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
    """
    return math.degrees(total_rad - base_rad)


class YawTracker:
    """累积航向变化，正确处理 ±180° 跨越和超过一圈的情况。

    直接用「末值 - 初值」是错的：转一圈回到 0°，差值算出来是 0。
    """

    def __init__(self):
        self.total = 0.0
        self._prev = None
        self.samples = 0
        self.received_at = -math.inf
        self.stamp = 0.0

    def update(self, yaw: float) -> float:
        if self._prev is None:
            self._prev = yaw
        else:
            self.total += wrap(yaw - self._prev)
            self._prev = yaw
            self.samples += 1
        return self.total

    def accept(self, message, orientation):
        values = (orientation.x, orientation.y, orientation.z, orientation.w)
        norm = math.hypot(*values)
        stamp = message.header.stamp.to_sec()
        if (not math.isfinite(norm) or not 0.5 <= norm <= 1.5
                or stamp <= self.stamp or not 0 <= rospy.get_time() - stamp <= MAX_FEEDBACK_AGE):
            return False
        self.update(quat_to_yaw(*(value / norm for value in values)))
        self.stamp = stamp
        self.received_at = time.monotonic()
        return True

    def fresh(self, now):
        return self.samples >= 3 and now - self.received_at <= MAX_FEEDBACK_AGE

    @property
    def degrees(self) -> float:
        return math.degrees(self.total)


def publish(pub, speed, steer, times=6):
    msg = AckermannDrive()
    msg.speed = float(speed)
    msg.steering_angle = float(steer)
    for _ in range(times):
        pub.publish(msg)
        time.sleep(0.02)


def main():
    speed = float(sys.argv[1]) if len(sys.argv) > 1 else 0.12
    steer = float(sys.argv[2]) if len(sys.argv) > 2 else 0.35
    target = float(sys.argv[3]) if len(sys.argv) > 3 else 360.0
    max_seconds = float(sys.argv[4]) if len(sys.argv) > 4 else 90.0
    label = sys.argv[5] if len(sys.argv) > 5 else "spin"
    cmd_topic = sys.argv[6] if len(sys.argv) > 6 else DEFAULT_CMD_TOPIC
    odom_topic = sys.argv[7] if len(sys.argv) > 7 else DEFAULT_ODOM_TOPIC
    imu_topic = sys.argv[8] if len(sys.argv) > 8 else DEFAULT_IMU_TOPIC
    abort_file = sys.argv[9] if len(sys.argv) > 9 else ABORT_FILE

    # 参数只能收紧，不能放宽硬上限
    if (not all(map(math.isfinite, (speed, steer, target, max_seconds)))
            or speed * steer * target <= 0):
        print('RESULT {"ok": false, "reason": "invalid_spin_parameters"}')
        return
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

    rospy.init_node("tt_spin_probe", anonymous=True, disable_signals=True)
    pub = rospy.Publisher(cmd_topic, AckermannDrive, queue_size=10)

    deadline = time.monotonic() + 10
    while pub.get_num_connections() == 0 and time.monotonic() < deadline:
        if os.path.exists(abort_file) or rospy.is_shutdown():
            print('RESULT {"ok": true, "aborted": true}')
            return
        time.sleep(0.1)
    if pub.get_num_connections() == 0:
        print("RESULT " + json.dumps({"ok": False, "reason": "no_subscriber"}))
        return

    odom_tracker = YawTracker()
    imu_tracker = YawTracker()
    end_pos = {"x": None, "y": None}
    def on_odom(msg):
        p = msg.pose.pose.position
        if (not all(map(math.isfinite, (p.x, p.y)))
                or not odom_tracker.accept(msg, msg.pose.pose.orientation)):
            return
        end_pos["x"], end_pos["y"] = p.x, p.y

    def on_imu(msg):
        if msg.orientation_covariance[0] != -1:
            imu_tracker.accept(msg, msg.orientation)

    rospy.Subscriber(odom_topic, Odometry, on_odom, queue_size=50)
    rospy.Subscriber(imu_topic, Imu, on_imu, queue_size=50)

    # 等两路数据都到，否则起点位置和初始 yaw 会漏
    wait_until = time.monotonic() + 8
    while time.monotonic() < wait_until:
        if os.path.exists(abort_file) or rospy.is_shutdown():
            print('RESULT {"ok": true, "aborted": true}')
            return
        now = time.monotonic()
        if odom_tracker.fresh(now) and imu_tracker.fresh(now):
            break
        time.sleep(0.05)

    now = time.monotonic()
    if not (odom_tracker.fresh(now) and imu_tracker.fresh(now)):
        print("RESULT " + json.dumps({
            "ok": False, "reason": "missing_heading_feedback",
            "detail": f"有效反馈不足：IMU {imu_tracker.samples}，odom {odom_tracker.samples}"}))
        return

    # 记录起始位置快照（等数据稳定后再取）
    p0 = dict(end_pos)
    odom0 = odom_tracker.total
    imu0 = imu_tracker.total

    sign = 1.0 if target >= 0 else -1.0
    stop_at = abs(target)
    anomaly_at = stop_at * 1.3

    cmd = AckermannDrive()
    cmd.speed = speed
    cmd.steering_angle = steer
    t0 = time.monotonic()
    aborted = False
    anomaly = ""
    reached = False

    safety_failure = False
    try:
        while not rospy.is_shutdown():
            now = time.monotonic()
            elapsed = now - t0
            if elapsed > max_seconds:
                anomaly = f"超时 {max_seconds:.0f}s 未达到 {stop_at:.0f}°"
                break

            # 用户点停止：上位机会创建这个文件
            if os.path.exists(abort_file):
                aborted = True
                break
            if not (odom_tracker.fresh(now) and imu_tracker.fresh(now)):
                safety_failure, anomaly = True, "航向反馈中断"
                break

            # 单位统一由 covered_deg() 负责（弧度 → 度）。
            # `stop_at` / `anomaly_at` 是度，这里必须是度才能比较。
            travelled = covered_deg(imu_tracker.total, imu0) * sign
            odom_travelled = covered_deg(odom_tracker.total, odom0) * sign
            if min(travelled, odom_travelled) < -REVERSE_TOLERANCE_DEG:
                safety_failure, anomaly = True, "航向反馈与目标方向相反"
                break
            if travelled >= anomaly_at:
                anomaly = (f"已转过 {travelled:.0f}°，"
                           f"超出目标 {stop_at:.0f}° 的 30%，判定异常")
                safety_failure = True
                break
            if travelled >= stop_at:
                reached = True
                break

            pub.publish(cmd)
            time.sleep(0.05)
    finally:
        try:
            publish(pub, 0.0, 0.0)
        except Exception:
            safety_failure, anomaly = True, "未能发送零速指令"

    # 停车后再采一小段，让最后一帧数据落地
    time.sleep(1.2)

    imu_total = covered_deg(imu_tracker.total, imu0)
    odom_total = covered_deg(odom_tracker.total, odom0)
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
        "safety_failure": safety_failure,
        "target_deg": target,
        "imu_yaw_deg": round(imu_total, 2),
        "odom_yaw_deg": round(odom_total, 2),
        "yaw_diff_deg": round(abs(imu_total - odom_total), 2),
        "closure_m": round(closure, 4) if closure is not None else None,
        "duration": round(duration, 2),
        "samples": odom_tracker.samples,
        "imu_source": "orientation",
        "speed_cmd": speed,
        "steer_cmd": steer,
    }))


if __name__ == "__main__":
    main()
