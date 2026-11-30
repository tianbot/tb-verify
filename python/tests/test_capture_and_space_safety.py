import math
import shutil
import subprocess
import sys
import time
from itertools import count
from pathlib import Path
from types import SimpleNamespace

import pytest

from core.tap import TapSession
from probes import space_probe
from tools import steer_calib
from tools import tap_probe


class ShellRemote:
    def run(self, command, **kwargs):
        result = subprocess.run(["bash", "-c", command], capture_output=True, text=True,
                                timeout=5, check=False)
        return SimpleNamespace(ok=result.returncode == 0, exit_code=result.returncode,
                               stdout=result.stdout, stderr=result.stderr)


@pytest.mark.skipif(not shutil.which("bash"), reason="requires a Bash vehicle shell")
def test_capture_session_leaves_neighbor_capture_and_unknown_files_alone(tmp_path):
    remote = ShellRemote()
    root = tmp_path / "shared recordings"
    root.mkdir()
    old = root / "from_mcu.raw"
    old.write_bytes(b"old unrelated recording")
    first = TapSession.create(remote, str(root))
    second = TapSession.create(remote, str(root))
    assert first.directory != second.directory
    active = Path(first.path("from_mcu.raw"))
    active.write_bytes(b"\x55\xaa\x00")
    sibling = Path(second.path("from_mcu.raw"))
    sibling.symlink_to(old)
    unknown = Path(first.path("operator-notes"))
    unknown.write_text("keep")
    assert first.fetch(remote, "from_mcu.raw", 10) == (active.read_bytes(), "ok")
    assert second.fetch(remote, "from_mcu.raw", 10) == (b"", "error")
    assert not TapSession(first.directory, "wrong-token").cleanup(remote)
    assert active.exists()
    assert not first.cleanup(remote)
    assert not active.exists()
    assert unknown.read_text() == "keep"
    assert sibling.is_symlink()
    assert old.read_bytes() == b"old unrelated recording"


@pytest.mark.skipif(sys.platform != "linux", reason="requires Linux process identity")
def test_bridge_cli_tracks_and_stops_the_session_process(tmp_path):
    remote = ShellRemote()
    session = TapSession.create(remote, str(tmp_path))
    other = TapSession.create(remote, str(tmp_path))
    pid = tap_probe._start(remote, session, "sleep 30", "tap.out")
    try:
        deadline = time.monotonic() + 2
        while not tap_probe._alive(remote, session, pid) and time.monotonic() < deadline:
            time.sleep(0.02)
        assert tap_probe._alive(remote, session, pid)
        assert not tap_probe._alive(remote, other, pid)
    finally:
        assert tap_probe._finish(remote, session, None, pid)
    assert not tap_probe._alive(remote, session, pid)


def laser(ranges):
    return SimpleNamespace(ranges=ranges, range_min=0.05, range_max=16.0,
                           angle_min=-math.pi, angle_increment=math.tau / 360)


@pytest.mark.parametrize("ranges", [
    [], [math.nan] * 360, [math.inf] * 360, [0.01] * 360, [17.0] * 360, [8.0] * 180,
    [math.nan] * 20 + [8.0] * 340,
])
def test_empty_invalid_and_blind_scans_return_unknown(ranges):
    assert space_probe.swept_check(laser(ranges), 0.35, 0.12, 15)["verdict"] == "unknown"


def test_complete_valid_scan_has_coverage():
    assert space_probe.swept_check(laser([8.0] * 360), 0.35, 0.12, 15)["verdict"] == "safe"
    assert space_probe.fresh_stamp(100, 100.2)
    assert not space_probe.fresh_stamp(100, 100.6)
    assert not space_probe.fresh_stamp(100, 99)


@pytest.mark.parametrize(("stamps", "allowed"), [
    ([99.6, 99.7, 99.9], True),
    ([99.9], False),
    ([99.9, 99.9, 99.9], False),
    ([98.9, 99.0, 99.1], False),
])
def test_space_probe_counts_only_distinct_fresh_complete_frames(
        monkeypatch, capsys, stamps, allowed):
    import json

    def subscribe(topic, kind, callback, **kwargs):
        for stamp in stamps:
            scan = laser([8.0] * 360)
            scan.header = SimpleNamespace(stamp=SimpleNamespace(to_sec=lambda: stamp))
            callback(scan)
        return SimpleNamespace(unregister=lambda: None)

    rospy = SimpleNamespace(init_node=lambda *args, **kwargs: None, Subscriber=subscribe,
                            get_time=lambda: 100.0, is_shutdown=lambda: False)
    monkeypatch.setitem(sys.modules, "rospy", rospy)
    monkeypatch.setitem(sys.modules, "sensor_msgs.msg", SimpleNamespace(LaserScan=object))
    clock = count()
    monkeypatch.setattr(space_probe, "time",
                        SimpleNamespace(monotonic=lambda: next(clock), sleep=lambda delay: None))
    monkeypatch.setattr(sys, "argv", ["space_probe", "/scan", "3", "0.35", "0.12", "15"])
    space_probe.main()
    result = json.loads(capsys.readouterr().out.removeprefix("RESULT "))
    assert result["ok"] is allowed


@pytest.mark.parametrize(("patch", "sweep_patch"), [
    ({"frames": 1}, {}), ({"fresh": False}, {}), ({}, {"coverage": False}),
    ({}, {"verdict": "unknown"}), ({}, {"verdict": "unsafe"}),
])
def test_calibration_cannot_issue_motion_without_current_scan_evidence(
        monkeypatch, tmp_path, patch, sweep_patch):
    result = {"ok": True, "fresh": True, "frames": steer_calib.SPACE_SAMPLES,
              "sweep": {"verdict": "safe", "coverage": True, **sweep_patch}, **patch}
    remote = SimpleNamespace(connect=lambda: None, close=lambda: None)
    monkeypatch.setattr(steer_calib, "Remote", lambda **kwargs: remote)
    monkeypatch.setattr(steer_calib, "build_source", lambda *args: "")
    monkeypatch.setattr(steer_calib, "check_space", lambda *args: result)
    monkeypatch.setattr(steer_calib, "run_probe", lambda *args, **kwargs: pytest.fail("motion"))
    monkeypatch.setattr("sys.argv", ["steer_calib", "--no-launch", "--out",
                                    str(tmp_path / "result.json")])
    assert steer_calib.main() == 4
