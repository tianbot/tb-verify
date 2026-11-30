import concurrent.futures
import json
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import threading
import time


def read(path, limit=4096):
    try:
        with Path(path).open("rb") as stream:
            return stream.read(limit).decode("utf-8", "replace").replace("\0", " ").strip()
    except OSError:
        return ""


def command(args, timeout=3, extra_env=None):
    env = dict(os.environ)
    env.update(extra_env or {})
    try:
        result = subprocess.run(args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL, timeout=timeout, env=env, check=False)
        return result.returncode, result.stdout[:16384].decode("utf-8", "replace").strip()
    except (OSError, subprocess.TimeoutExpired):
        return -1, ""


def source(name, override=None):
    directory = Path.home() / "tianracer_ros1_ws" / "src" / name
    env = {
        "GIT_OPTIONAL_LOCKS": "0", "GIT_TERMINAL_PROMPT": "0", "GIT_ALLOW_PROTOCOL": "https:ssh",
        "GIT_SSH_COMMAND": "ssh -oBatchMode=yes -oStrictHostKeyChecking=yes -oUpdateHostKeys=no",
    }

    def git(*args, timeout=3):
        return command(["git", "--no-optional-locks", "-c", "credential.helper=", "-c", "core.fsmonitor=false",
                        "-C", str(directory), *args], timeout, env)

    branch_code, branch = git("rev-parse", "--abbrev-ref", "HEAD")
    head_code, head = git("rev-parse", "HEAD")
    status_code, status = git("status", "--porcelain")
    out = {"state": "unreadable"}
    if branch_code or head_code or status_code or not re.fullmatch(r"[0-9a-f]{40,64}", head):
        return out
    out.update(branch=branch, head=head, dirty=len(status.splitlines()))
    if branch == "HEAD":
        out["state"] = "detached"
        return out
    _, upstream = git("rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{upstream}")
    remote, separator, ref = upstream.partition("/")
    if not separator:
        remote, ref = "origin", branch
    ref = "refs/heads/" + (override or ref)
    out.update(ref=ref, guessed=not separator and not override)
    if git("check-ref-format", ref)[0] or not re.fullmatch(r"[a-zA-Z0-9_.-]+", remote) or remote.startswith("-"):
        return out
    if git("remote", "get-url", remote)[0]:
        out["state"] = "no-remote"
        return out
    code, text = git("ls-remote", "--exit-code", "--heads", "--", remote, ref, timeout=6)
    if code:
        out["state"] = "unpushed" if code == 2 else "unreachable"
        return out
    hits = [line.split("\t")[0] for line in text.splitlines() if line.endswith("\t" + ref)]
    if len(hits) != 1 or not re.fullmatch(r"[0-9a-f]{40,64}", hits[0]):
        return out
    head_remote = hits[0]
    out["remoteHead"] = head_remote
    if head == head_remote:
        out["state"] = "sync"
        return out
    out["state"] = "different"
    if git("cat-file", "-e", head_remote + "^{commit}")[0] == 0:
        local_code, local = git("rev-list", "--max-count=65", head_remote + ".." + head)
        upstream_code, upstream = git("rev-list", "--max-count=65", head + ".." + head_remote)
        if not local_code and not upstream_code:
            out.update(localCommits=local.splitlines(), remoteCommits=upstream.splitlines())
    return out


def ros_sample():
    sys.path.insert(0, "/opt/ros/noetic/lib/python3/dist-packages")
    sys.path.append("/usr/lib/python3/dist-packages")
    out = {"state": "unavailable"}
    try:
        from rosgraph import Master
        import rospy
        from sensor_msgs.msg import Image, Imu, LaserScan
        from nav_msgs.msg import MapMetaData, Odometry
        from std_msgs.msg import Float32, Float64
        from tf2_msgs.msg import TFMessage
        master = Master("/tb_verify_pilot")
        groups = master.getSystemState()
        topics = dict(master.getTopicTypes())
        out["baseNode"] = any("/tianracer/tianracer" in nodes for group in groups for _, nodes in group)
        rospy.init_node("tb_verify_readonly", anonymous=True, disable_rosout=True, disable_rostime=True)
    except Exception:
        return out

    lock = threading.Lock()
    samples = {}

    def record(key, value_fn):
        def receiver(msg):
            try:
                value = value_fn(msg)
                with lock:
                    series = samples.setdefault(key, [])
                    if len(series) < 1600:
                        series.append((time.monotonic(), value))
            except (ValueError, OverflowError):
                pass
        return receiver

    def scan(msg):
        return [len(msg.ranges), math.degrees(msg.angle_min), math.degrees(msg.angle_max),
                sum(math.isfinite(value) and msg.range_min <= value <= msg.range_max for value in msg.ranges)
                / max(1, len(msg.ranges))]

    def imu(msg):
        q = msg.orientation
        roll = math.atan2(2*(q.w*q.x+q.y*q.z), 1-2*(q.x*q.x+q.y*q.y))
        pitch = math.asin(max(-1, min(1, 2*(q.w*q.y-q.z*q.x))))
        return [msg.linear_acceleration.z, max(abs(msg.angular_velocity.x), abs(msg.angular_velocity.y),
                                               abs(msg.angular_velocity.z)), math.degrees(max(abs(roll), abs(pitch)))]

    specs = [
        ("scan", "/tianracer/scan", LaserScan, scan),
        ("camera", "/tianracer/camera/image_raw", Image, lambda msg: [msg.width, msg.height, msg.encoding]),
        ("imu", "/tianracer/imu_raw", Imu, imu),
        ("odom", "/tianracer/odom", Odometry, lambda msg: [msg.pose.pose.position.x, msg.pose.pose.position.y]),
        ("map", "/tianracer/map/info", MapMetaData, lambda msg: [msg.resolution, msg.width, msg.height]),
        ("tf", "/tf", TFMessage, lambda msg: [[item.header.frame_id, item.child_frame_id] for item in msg.transforms[:64]]),
        ("tf", "/tf_static", TFMessage, lambda msg: [[item.header.frame_id, item.child_frame_id] for item in msg.transforms[:64]]),
    ]
    voltage_topic = "/tianracer/voltage/data"
    voltage_type = {"std_msgs/Float32": Float32, "std_msgs/Float64": Float64}.get(topics.get(voltage_topic), Float32)
    specs.append(("voltage", voltage_topic, voltage_type, lambda msg: msg.data))
    subscriptions = []
    try:
        for label, topic, kind, transform in specs:
            subscriptions.append(rospy.Subscriber(topic, kind, record(label, transform), queue_size=1))
        time.sleep(8)
    finally:
        for subscription in subscriptions:
            subscription.unregister()
        rospy.signal_shutdown("T110 observation complete")
    out["state"] = "observed"
    for key, series in samples.items():
        values = [value for _, value in series]
        rate = (len(series)-1) / max(.0001, series[-1][0] - series[0][0]) if len(series) > 1 else None
        if key == "voltage":
            fresh = [value for value in values if math.isfinite(value) and 6 <= value <= 16]
            if fresh:
                out[key] = fresh[-1]
        elif key == "tf":
            out[key] = sorted({tuple(edge) for frame in values for edge in frame})[:128]
        elif key == "odom":
            out[key] = {"hz": rate, "drift": max(math.hypot(x-values[0][0], y-values[0][1]) for x, y in values),
                        "seconds": series[-1][0] - series[0][0]}
        elif key == "imu":
            out[key] = {"hz": rate, "accelZ": sum(value[0] for value in values)/len(values),
                        "gyroMax": max(value[1] for value in values), "tilt": max(value[2] for value in values)}
        else:
            out[key] = {"hz": rate, "shape": values[-1]}
    return out


def finite(value):
    if isinstance(value, float) and not math.isfinite(value):
        return None
    if isinstance(value, dict):
        return {key: finite(child) for key, child in value.items()}
    if isinstance(value, (list, tuple)):
        return [finite(child) for child in value]
    return value


def host_health():
    disk = shutil.disk_usage("/")
    temperatures = [read(path, 32) for path in Path("/sys/class/thermal").glob("thermal_zone*/temp")]
    temperatures = [float(value) / 1000 for value in temperatures if re.fullmatch(r"-?\d+", value)]
    memory = re.search(r"^MemAvailable:\s+(\d+)\s+kB$", read("/proc/meminfo"), re.MULTILINE)
    return {"diskPct": 100 * disk.used / disk.total, "temp": max(temperatures, default=None),
            "memGiB": int(memory[1]) / 1024**2 if memory else None, "load": os.getloadavg()[0]}


def lidar_network():
    code, addresses = command(["ip", "-4", "-o", "addr", "show", "dev", "eth0"])
    if code < 0:
        return {}
    out = {"subnet": bool(re.search(r"\binet 192\.168\.198\.\d+/", addresses))}
    if out["subnet"]:
        _, ping = command(["ping", "-n", "-c", "3", "-W", "1", "192.168.198.2"], timeout=5,
                          extra_env={"LC_ALL": "C"})
        loss = re.search(r"(\d+(?:\.\d+)?)% packet loss", ping)
        rtt = re.search(r"= [\d.]+/([\d.]+)/[\d.]+/[\d.]+ ms", ping)
        if loss:
            out["loss"] = float(loss[1])
        if rtt:
            out["rtt"] = float(rtt[1])
    return out


def traces():
    home = Path.home()
    log_dir = home / ".ros" / "log"
    history = home / ".bash_history"
    size_code, size = command(["du", "-sm", "--", str(log_dir)])
    history_code, lines = command(["wc", "-l", "--", str(history)])
    return {"logMiB": int(size.split()[0]) if not size_code and size.split()[0].isdigit() else None,
            "historyLines": int(lines.split()[0]) if not history_code and lines.split()[0].isdigit() else None,
            "viminfo": (home / ".viminfo").is_file()}


def main():
    def wait(job, default):
        try:
            return job.result()
        except Exception:
            return default

    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
        repos = {name: pool.submit(source, name, override) for name, override in [
            ("tianracer", None), ("tianbot_core", "dev"), ("webrtc_ros_bridge", None)]}
        packages = pool.submit(command, ["systemctl", "is-active", "rustdesk"])
        network = pool.submit(lidar_network)
        usage = pool.submit(traces)
        try:
            ros = ros_sample()
        except Exception:
            ros = {"state": "unavailable"}
        output = {
            "mode": "readonly", "ssh": True, "model": read("/proc/device-tree/model", 256),
            "compatible": read("/proc/device-tree/compatible", 512),
            "serial": read("/proc/device-tree/serial-number", 128),
            "hostname": read("/etc/hostname", 128), "os": read("/etc/os-release", 2048),
            "kernel": os.uname().release, "noetic": Path("/opt/ros/noetic/setup.bash").is_file(),
            "rustdesk": wait(packages, (-1, ""))[1],
            "deviceNodes": [path for path in ("/dev/ttyUSB0", "/dev/tianbot_base", "/dev/video0") if Path(path).exists()],
            "health": host_health(), "lidarNetwork": wait(network, {}), "traces": wait(usage, {}),
            "source": {name: wait(job, {"state": "unreadable"}) for name, job in repos.items()},
            "ros": ros,
        }
    print(json.dumps(finite(output), allow_nan=False, separators=(",", ":")))


main()
