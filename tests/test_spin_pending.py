"""落地转向互校与中间态（PENDING）的测试。

背景（用户 2026-11-03）：
架空段测 IMU / 里程计只能验证「有数据、频率对、静止不漂」，
证明不了走起来以后航向准不准。要落地左转、右转各转一整圈，
比对里程计推算的航向与陀螺仪实测的航向。

并且：架空段一测完不能就标绿 —— 那等于把「测了一半」当成「测完了」。
需要一个中间态，等落地互校通过才转 PASS。

这组测试守四件事：
  1. PENDING 不算通过，且计入未验证比例
  2. IMU / odom 在有运动测试时标 PENDING，不做运动测试时标 PASS 并注明
  3. 互校判定按偏差大小分档，左右任一不合格即整体不合格
  4. 系统健康的措辞必须写出具体值与阈值
"""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tests._fixtures import attach_profile, get_profile  # noqa: E402
from core.verdict import (  # noqa: E402
    CheckResult, Report, Status,
)


def _report(*statuses) -> Report:
    report = Report(host="10.0.0.9", user="sunrise",
                    started_at="2026-11-03 10:00:00")
    for index, status in enumerate(statuses, start=1):
        report.add(CheckResult(number=index, title=f"项{index}",
                               status=status, summary="事实"))
    return report


class TestPendingSemantics:
    def test_pending_is_not_pass(self):
        # 核心约束：只测一半不等于验证过
        assert Status.PENDING.counts_as_pass is False

    def test_pending_marker_is_distinct(self):
        assert Status.PENDING.marker not in (
            Status.PASS.marker, Status.SKIP.marker, Status.WARN.marker)

    def test_pending_counts_as_unverified(self):
        report = _report(Status.PASS, Status.PENDING, Status.PASS)
        assert len(report.pending) == 1
        assert len(report.unverified) == 1
        # PENDING 没被算进通过
        assert len(report.passed) == 2

    def test_pending_affects_skip_ratio(self):
        # 1 PASS + 1 PENDING：未验证比例 50%，必须触发不合格
        report = _report(Status.PASS, Status.PENDING)
        assert report.skip_ratio == pytest.approx(0.5)

    def test_too_many_pending_blocks_delivery(self):
        report = _report(Status.PASS, *[Status.PENDING] * 4)
        assert report.verdict_class == "bad"
        assert "未验证比例" in report.verdict

    def test_verdict_mentions_pending_separately(self):
        report = _report(Status.PASS, Status.PENDING, Status.PASS,
                         Status.PASS, Status.PASS, Status.PASS,
                         Status.PASS, Status.PASS, Status.PASS,
                         Status.PASS, Status.PASS, Status.PASS)
        assert "待落地验证" in report.verdict
        assert report.verdict_class == "warn"

    def test_skip_and_pending_reported_differently(self):
        report = _report(Status.PASS, Status.PENDING, Status.SKIP,
                         *[Status.PASS] * 9)
        assert len(report.pending) == 1
        assert len(report.skipped) == 1
        assert len(report.unverified) == 2


class _ProbeRecorder:
    """记录 run_probe 的调用，并按预设返回数据。"""

    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def __call__(self, ctx, probe_name, *args, timeout=90, needs_ros=True):
        self.calls.append((probe_name, args))
        if not self.responses:
            return None
        return self.responses.pop(0)


class _FakeCtx:
    def __init__(self, baseline=None, motion_level="full"):
        self.profile = attach_profile(self).profile
        self.baseline = baseline or {}
        self.motion_level = motion_level
        self.cancel_requested = False
        self.voltage_v = 11.9
        self.motion_armed = True
        self.say = lambda text: None
        self.spin_verified = False


# 真实打滑：带差速器的四驱阿克曼车转弯时 odom 仍会大于 IMU（转 360° 时约 29%）。
# 夹具用这个比例，否则「打滑率判据」测不出真实行为。
SPIN_OK = {
    "ok": True, "aborted": False, "reached": True, "anomaly": "",
    "target_deg": 360, "imu_yaw_deg": 360.5, "odom_yaw_deg": 465.0,
    "yaw_diff_deg": 104.5, "closure_m": 1.12, "duration": 49.8,
    "samples": 5000, "imu_source": "orientation",
}


def _spin(imu, odom=None, reached=True, aborted=False, slip_pct=29.0):
    """构造一帧 spin_probe 结果。

    不传 `odom` 时按**理论打滑率**反算 —— 带差速器的四驱阿克曼车转弯仍有
    打滑（δ=0.35 时约 29%），odom 一定大于 IMU。
    以前夹具里 odom≈imu 是物理上不可能的值，会让打滑判据测不到真实行为。

    传 `odom` 时按给定值（用于构造异常场景，如打滑远超理论）。
    """
    data = dict(SPIN_OK)
    data["imu_yaw_deg"] = imu
    if odom is None:
        sign = 1.0 if imu >= 0 else -1.0
        odom = imu * (1.0 + slip_pct / 100.0)
    data["odom_yaw_deg"] = odom
    data["yaw_diff_deg"] = abs(imu - odom)
    data["reached"] = reached
    data["aborted"] = aborted
    return data


class TestSpinJudgement:
    """转向互校的判定分档与「左右取最差」。"""

    BASELINE = {
        "motion": {
            "spin": {
                "speed": 0.12, "steer_angle": 0.35, "target_yaw_deg": 360,
                "max_seconds": 90, "yaw_tolerance_deg": 15,
                "yaw_warn_deg": 30, "closure_warn_m": 0.30,
                # 轮距与轴距决定理论打滑率；不给的话打滑判据不生效
                "track_m": 0.1631, "slip_tolerance_pct": 15.0,
            },
            "safety": {"spin_max_speed_mps": 0.25, "spin_max_seconds": 120},
        }
    }

    def _run(self, monkeypatch, responses, motion_level="full"):
        from checks import motion

        recorder = _ProbeRecorder(responses)
        monkeypatch.setattr(motion, "run_probe", recorder)
        ctx = _FakeCtx(self.BASELINE, motion_level)
        result = CheckResult(number=18, title="运动控制", status=Status.PASS)
        statuses, verified = motion._run_spin(
            ctx, self.BASELINE["motion"]["spin"], result,
            self.BASELINE["motion"]["safety"], wheelbase=0.261,
            track=self.BASELINE["motion"]["spin"]["track_m"])
        return statuses, verified, result, recorder

    def test_small_diff_passes_and_verifies(self, monkeypatch):
        statuses, verified, result, _ = self._run(
            monkeypatch, [_spin(360.0), _spin(-360.0)])
        assert all(s is Status.PASS for s in statuses)
        assert verified is True

    def test_medium_posture_error_warns(self, monkeypatch):
        """IMU 姿态误差 20° 在 15~30 之间：告警，不算验证通过。

        判据是「IMU 相对目标」，不是「IMU 与 odom 之差」——
        后者被必然打滑污染，常年 100°+。
        """
        statuses, verified, _, _ = self._run(
            monkeypatch, [_spin(380.0), _spin(-380.0)])
        assert any(s is Status.WARN for s in statuses)
        assert verified is False

    def test_large_posture_error_fails(self, monkeypatch):
        """姿态误差 60° 远超容差：失败。"""
        statuses, verified, _, _ = self._run(
            monkeypatch, [_spin(420.0), _spin(-420.0)])
        assert any(s is Status.FAIL for s in statuses)
        assert verified is False

    def test_one_side_bad_blocks_verification(self, monkeypatch):
        """左转准、右转差 —— 不能因为一侧通过就放行。"""
        statuses, verified, _, _ = self._run(
            monkeypatch, [_spin(360.0), _spin(-420.0)])
        assert verified is False

    def test_expected_slip_passes(self, monkeypatch):
        """29% 打滑是带差速器的四驱的正常表现，不能因此判失败。

        2026-11-10 实测：IMU 360.68°、odom 463.28°，打滑 28.4%。
        旧判据拿 102.6° 的差值判 FAIL，等于用物理上达不到的标准判它。
        """
        statuses, verified, _, _ = self._run(
            monkeypatch, [_spin(360.5), _spin(-360.5)])
        assert all(s is Status.PASS for s in statuses), statuses
        assert verified is True

    def test_abnormal_slip_is_flagged(self, monkeypatch):
        """打滑远超理论值说明有异常（轮胎磨损、地面油污、某轮卡死）。"""
        # imu 准，但 odom 是 3 倍 —— 打滑 200%，远超理论 29%
        statuses, verified, _, _ = self._run(
            monkeypatch, [_spin(360.5, 1080.0), _spin(-360.5, -1080.0)])
        assert any(s is Status.FAIL for s in statuses), statuses
        assert verified is False

    def test_unreached_spin_does_not_verify(self, monkeypatch):
        # 没转到 360°（异常提前停）不能算验证过
        statuses, verified, _, _ = self._run(
            monkeypatch, [_spin(120.0, reached=False),
                          _spin(-360.0)])
        assert verified is False

    def test_aborted_spin_does_not_verify(self, monkeypatch):
        statuses, verified, _, _ = self._run(
            monkeypatch, [_spin(100.0, reached=False, aborted=True),
                          _spin(-360.0)])
        assert verified is False

    def test_probe_failure_fails(self, monkeypatch):
        statuses, verified, _, _ = self._run(monkeypatch, [None, _spin(-360)])
        assert any(s is Status.FAIL for s in statuses)
        assert verified is False

    def test_left_and_right_both_probed(self, monkeypatch):
        _, _, _, recorder = self._run(
            monkeypatch, [_spin(360.0), _spin(-360.0)])
        assert [c[0] for c in recorder.calls] == ["spin_probe", "spin_probe"]
        # 左右的目标角度符号必须相反
        targets = [float(c[1][2]) for c in recorder.calls]
        assert targets[0] > 0 > targets[1]

    def test_speed_clamped_to_safety_limit(self, monkeypatch):
        """配置里的速度只能被收紧，不能被放宽。"""
        baseline = {
            "motion": {
                "spin": {"speed": 5.0, "steer_angle": 0.35,
                         "target_yaw_deg": 360, "max_seconds": 90},
                "safety": {"spin_max_speed_mps": 0.25, "spin_max_seconds": 120},
            }
        }
        from checks import motion
        recorder = _ProbeRecorder([_spin(360), _spin(-360)])
        monkeypatch.setattr(motion, "run_probe", recorder)
        ctx = _FakeCtx(baseline, "full")
        result = CheckResult(number=18, title="运动控制", status=Status.PASS)
        motion._run_spin(ctx, baseline["motion"]["spin"], result,
                         baseline["motion"]["safety"], wheelbase=0.261,
                         track=baseline["motion"]["spin"].get("track_m", 0))
        assert float(recorder.calls[0][1][0]) <= 0.25


class TestGroundRunsSpin:
    """落地段必须真的执行转圈互校。

    回归：_run_ground 曾把 ground 段当成整个 motion 传进 _run_spin，
    而 _run_spin 读的是 cfg["spin"]，于是永远走「配置缺失，未执行」分支。
    实车报告里表现为：落地段有前进/后退/左右转，却一行转圈数据也没有，
    第 18 项被拖成 SKIP，报告还会写「存在失败项」。
    """

    BASELINE = {
        "motion": {
            "ground": {
                "forward_speed": 0.1, "forward_duration": 0.1,
                "forward_expected_m": 0.3, "forward_tolerance": 0.2,
                "reverse_speed": -0.1, "reverse_duration": 0.1,
                "reverse_expected_m": 0.3, "reverse_tolerance": 0.2,
                "steer_angle": 0.3, "steer_duration": 0.1,
                "steer_expected_yaw_deg": 11, "steer_tolerance_deg": 6,
            },
            "spin": {
                "speed": 0.12, "steer_angle": 0.35, "target_yaw_deg": 360,
                "max_seconds": 90, "yaw_tolerance_deg": 15,
                "yaw_warn_deg": 30, "closure_warn_m": 0.3,
            },
            "safety": {"spin_max_speed_mps": 0.25, "spin_max_seconds": 120},
        }
    }

    def _motion(self):
        return {"ok": True, "dist_m": 0.30, "dyaw_deg": 11.0,
                "avg_speed": 0.10, "duration": 3.0}

    def test_ground_segment_calls_spin_probe(self, monkeypatch):
        from checks import motion

        recorder = _ProbeRecorder([
            self._motion(), self._motion(),   # 落地·前进 / 落地·后退
            self._motion(), self._motion(),   # 落地·左转 / 落地·右转
            _spin(360.0), _spin(-360.0),
        ])
        monkeypatch.setattr(motion, "run_probe", recorder)
        ctx = _FakeCtx(self.BASELINE, "full")
        result = CheckResult(number=18, title="运动控制", status=Status.PASS)

        statuses, verified = motion._run_ground(
            ctx, self.BASELINE["motion"]["ground"], result, 0.5, 10.0,
            self.BASELINE["motion"]["safety"],
            spin_cfg=self.BASELINE["motion"]["spin"])

        names = [c[0] for c in recorder.calls]
        assert names.count("spin_probe") == 2, (
            f"落地段的探针调用是 {names}，转圈没执行"
        )
        assert verified is True

    def test_missing_spin_config_still_skips_not_crashes(self, monkeypatch):
        """老版本 baseline 没有 spin 段：退化为 SKIP，不能报错。"""
        from checks import motion

        recorder = _ProbeRecorder([
            self._motion(), self._motion(), self._motion(), self._motion(),
        ])
        monkeypatch.setattr(motion, "run_probe", recorder)
        ctx = _FakeCtx(self.BASELINE, "full")
        result = CheckResult(number=18, title="运动控制", status=Status.PASS)

        statuses, verified = motion._run_ground(
            ctx, self.BASELINE["motion"]["ground"], result, 0.5, 10.0,
            self.BASELINE["motion"]["safety"], spin_cfg=None)

        assert verified is False
        assert Status.SKIP in statuses
        assert [c[0] for c in recorder.calls].count("spin_probe") == 0


class TestSkipSummaryIsNotFailure:
    """SKIP 的摘要不能写成「存在失败项」。

    回归：2026-11-07 20:06 的实车报告里，落地段四个子项全部 PASS，
    只因转圈缺项而被 judge_all 合并成 SKIP（部分 PASS + 部分 SKIP → SKIP），
    摘要却写「运动测试存在失败项」—— 用户会去找一个根本不存在的故障。
    """

    BASELINE = {
        "motion": {
            "micro_pulse": {"speed": 0.05, "duration": 0.1,
                            "min_displacement_m": 0.0005},
            "bench": {
                "forward_speed": 0.1, "forward_duration": 0.1,
                "min_displacement_m": 0.005,
                "reverse_speed": -0.1, "reverse_duration": 0.1,
                "steer_angle": 0.3, "steer_duration": 0.1,
                "steer_speed": 0.05,
            },
            "ground": {
                "forward_speed": 0.1, "forward_duration": 0.1,
                "forward_expected_m": 0.3, "forward_tolerance": 0.2,
                "reverse_speed": -0.1, "reverse_duration": 0.1,
                "reverse_expected_m": 0.3, "reverse_tolerance": 0.2,
                "steer_angle": 0.3, "steer_duration": 0.1,
                "steer_expected_yaw_deg": 11, "steer_tolerance_deg": 6,
            },
            # 故意不放 spin：这是导致 SKIP 的缺项
            "safety": {"spin_max_speed_mps": 0.25, "spin_max_seconds": 120},
        }
    }

    def test_skip_summary_does_not_claim_failure(self, monkeypatch):
        from checks import motion

        def m(dyaw=0.0):
            return {"ok": True, "dist_m": 0.30, "dyaw_deg": dyaw,
                    "avg_speed": 0.10, "duration": 3.0}

        # 微脉冲 → 架空前进/后退/左转/右转 → 落地前进/后退/左转/右转
        # 左转 yaw 为正、右转为负，否则 bench 会判「两侧同向 = 一侧反了」
        recorder = _ProbeRecorder([
            m(0.015), m(), m(), m(11.0), m(-11.0),
            m(), m(), m(11.0), m(-11.0),
        ])
        monkeypatch.setattr(motion, "run_probe", recorder)
        ctx = _FakeCtx(self.BASELINE, "full")

        result = motion.run(ctx)

        assert result.status is Status.SKIP, (
            f"期望 SKIP，实际 {result.status}；摘要＝{result.summary}"
        )
        assert "失败" not in result.summary, (
            f"SKIP 却写成失败：{result.summary}"
        )
        assert "未验证" in result.summary, (
            f"摘要没说清是没验完：{result.summary}"
        )


class TestImuOdomPending:
    def _run_check(self, module_name, ctx):
        import importlib
        module = importlib.import_module(f"checks.{module_name}")
        return module.run(ctx)

    def test_imu_pending_when_motion_enabled(self, monkeypatch):
        from checks import imu
        monkeypatch.setattr(imu, "measure_hz", lambda *a, **k: 50.0)
        monkeypatch.setattr(imu, "run_probe", lambda *a, **k: {
            "ok": True,
            "accel": {"x": 0.1, "y": 0.1, "z": 9.8},
            "accel_norm": 9.8,
            "gyro": {"x": 0.001, "y": 0.001, "z": 0.001},
            "roll_deg": 0.5, "pitch_deg": 0.5,
        })
        ctx = _FakeCtx({}, motion_level="full")
        result = imu.run(ctx)
        assert result.status is Status.PENDING
        assert result.needs_ground is True

    def test_imu_pending_even_when_motion_disabled(self, monkeypatch):
        """不选运动时 IMU 也必须标 PENDING（2026-11-13 修复）。

        原来这里断言 PASS —— 那是错的：架空段只证明「有数据、频率对、
        静止不漂」，航向精度从未验证。判 PASS 会让报告出现
        「✅ PASS / 航向精度未验证」，把测了一半当成测完了（违反 ADR-0002）。
        """
        from checks import imu
        monkeypatch.setattr(imu, "measure_hz", lambda *a, **k: 50.0)
        monkeypatch.setattr(imu, "run_probe", lambda *a, **k: {
            "ok": True,
            "accel": {"x": 0.1, "y": 0.1, "z": 9.8},
            "accel_norm": 9.8,
            "gyro": {"x": 0.001, "y": 0.001, "z": 0.001},
            "roll_deg": 0.5, "pitch_deg": 0.5,
        })
        ctx = _FakeCtx({}, motion_level="none")
        result = imu.run(ctx)
        assert result.status is Status.PENDING, result.status
        assert result.needs_ground is True
        assert "未验证" in result.summary

    def test_odom_pending_when_motion_enabled(self, monkeypatch):
        from checks import odom
        monkeypatch.setattr(odom, "run_probe", lambda *a, **k: {
            "ok": True, "hz": 100.0, "static_drift_m": 0.0,
            "start": {"x": 0, "y": 0, "z": 0}, "end": {"x": 0, "y": 0, "z": 0},
        })
        ctx = _FakeCtx({"odom": {"sample_seconds": 5}}, motion_level="bench")
        result = odom.run(ctx)
        assert result.status is Status.PENDING
        assert result.needs_ground is True


class TestHealthWording:
    """系统健康：通过要列三个值，未通过要点名哪项超多少。"""

    BASELINE = {"health": {
        "temp_warn_c": 75.0, "temp_fail_c": 85.0,
        "disk_warn_pct": 85.0, "disk_fail_pct": 95.0,
        "load_warn": 3.0, "mem_available_min_gib": 0.5,
    }}

    class _Out:
        def __init__(self, stdout):
            self.stdout = stdout
            self.stderr = ""
            self.ok = True

    def _ctx(self, load, temp, disk=67, mem=6):
        outer = self

        class _Remote:
            def run(self, cmd, **kwargs):
                if "thermal" in cmd:
                    return outer._Out(f"x {int(temp * 1000)}\n")
                if "loadavg" in cmd:
                    return outer._Out(f"{load} 1.5 1.7 2/300 12345\n")
                if "df -h" in cmd:
                    return outer._Out(f"/dev/root 30G 20G 10G {disk}% /\n")
                if "free -g" in cmd:
                    return outer._Out(f"8 {mem}\n")
                return outer._Out("")

        class _Ctx:
            profile = get_profile()
            remote = _Remote()
            baseline = outer.BASELINE
        return _Ctx()

    def test_pass_lists_all_three_values(self):
        from checks import health
        result = health.run(self._ctx(1.26, 40.0, 67))
        assert result.status is Status.PASS
        assert "温度" in result.summary and "40.0" in result.summary
        assert "磁盘" in result.summary and "67%" in result.summary
        assert "负载" in result.summary and "1.26" in result.summary

    def test_warn_names_item_and_threshold(self):
        from checks import health
        result = health.run(self._ctx(3.5, 40.0, 67))
        assert result.status is Status.WARN
        assert "负载 3.50" in result.summary
        assert "超过警告线 3.0" in result.summary

    def test_fail_names_item_and_fail_threshold(self):
        from checks import health
        result = health.run(self._ctx(1.0, 90.0, 67))
        assert result.status is Status.FAIL
        assert "温度 90.0" in result.summary
        assert "超过失败线 85" in result.summary

    def test_multiple_bad_items_all_listed(self):
        from checks import health
        result = health.run(self._ctx(3.5, 80.0, 90))
        assert result.status is Status.WARN
        assert "温度" in result.summary
        assert "磁盘" in result.summary
        assert "负载" in result.summary

    def test_low_values_never_warn(self):
        # 单侧指标：低值不该告警（冬天冷启动、空载）
        from checks import health
        result = health.run(self._ctx(0.2, 5.0, 30))
        assert result.status is Status.PASS

class TestYawAccumulation:
    """转圈探针的航向累积数学。

    这是最容易算错的地方：转完一圈回到 0°，
    如果用「末值 - 初值」算，结果是 0 而不是 360。
    必须逐样本累积增量，并处理 ±180° 折叠。
    """

    @staticmethod
    def _load():
        import math
        import sys
        import types

        # 探针顶部 import rospy 与 ROS 消息类型，这里用空壳顶替，
        # 只为拿到纯数学部分（YawTracker）。
        for name in ("rospy", "ackermann_msgs", "ackermann_msgs.msg",
                     "nav_msgs", "nav_msgs.msg", "sensor_msgs", "sensor_msgs.msg"):
            sys.modules.setdefault(name, types.ModuleType(name))
        sys.modules["ackermann_msgs.msg"].AckermannDrive = type("AckermannDrive", (), {})
        sys.modules["nav_msgs.msg"].Odometry = type("Odometry", (), {})
        sys.modules["sensor_msgs.msg"].Imu = type("Imu", (), {})

        from core.paths import resource_path
        src = resource_path("probes/spin_probe.py").read_text(encoding="utf-8")
        head = src.split("def publish(")[0]
        ns = {"__name__": "spinmod"}
        exec(compile(head, "spin_probe", "exec"), ns)
        return ns["YawTracker"], math

    def _simulate(self, delta_deg, step_deg=5.0, start_deg=0.0):
        YawTracker, math = self._load()
        tracker = YawTracker()
        cur = math.radians(start_deg)
        tracker.update(cur)
        steps = int(abs(delta_deg) / step_deg)
        step = math.radians(step_deg) * (1 if delta_deg > 0 else -1)
        for _ in range(steps):
            cur = (cur + step + math.pi) % (2 * math.pi) - math.pi
            tracker.update(cur)
        return tracker.degrees

    def test_full_turn_left_is_360(self):
        assert abs(self._simulate(360) - 360) < 1

    def test_full_turn_right_is_minus_360(self):
        assert abs(self._simulate(-360) + 360) < 1

    def test_full_turn_across_wrap(self):
        # 从 179° 起步，中途会跨过 ±180° 折叠
        assert abs(self._simulate(360, start_deg=179) - 360) < 1

    def test_full_turn_across_wrap_negative(self):
        assert abs(self._simulate(-360, start_deg=-179) + 360) < 1

    def test_small_turn(self):
        assert abs(self._simulate(30) - 30) < 0.5

    def test_more_than_one_turn(self):
        # 允许略超一圈（判定用 1.3 倍才异常）
        assert abs(self._simulate(370) - 370) < 1

class TestGroundDependentsResolution:
    """runner 在落地段结束后回填「待落地验证」的项。

    链路：架空段 → IMU/odom 标 PENDING → 落地转圈互校 → 回填。
    这段逻辑横跨 runner 与 motion，必须有集成测试守住。
    """

    @staticmethod
    def _runner():
        from core.runner import Runner
        runner = Runner(host="10.0.0.9", user="u", password="p")
        runner.record_dir = None
        return runner

    @staticmethod
    def _ctx(verified):
        class _Ctx:
            profile = get_profile()
            spin_verified = verified
            def say(self, text):
                pass
        return _Ctx()

    def test_verified_turns_pending_into_pass(self):
        """原来静态指标全 PASS 的项，落地互校后回填 PASS。"""
        from core.verdict import CheckResult, Status

        runner = self._runner()
        imu = CheckResult(number=18, title="IMU", status=Status.PENDING,
                          needs_ground=True, pending_from=Status.PASS,
                          summary="50 Hz；航向精度待落地互校")
        runner.report.add(imu)
        runner._resolve_ground_dependents(self._ctx(True))

        assert imu.status is Status.PASS
        assert "已由落地转向互校确认" in imu.summary

    def test_verified_keeps_warn_from_static_metrics(self):
        """静态指标判 WARN 的项，落地互校后必须仍是 WARN（R18-2）。

        原来一律回填 PASS，会把 IMU z 轴偏高等告警抹成绿色，
        整份报告从「有告警」变成「具备交付条件」——
        而摘要里还留着「偏高，标度待确认」。
        """
        from core.verdict import CheckResult, Status

        runner = self._runner()
        imu = CheckResult(number=18, title="IMU", status=Status.PENDING,
                          needs_ground=True, pending_from=Status.WARN,
                          summary="z 轴 10.40 偏高（标称 9.8），标度待确认；航向精度待落地互校")
        runner.report.add(imu)
        runner._resolve_ground_dependents(self._ctx(True))

        assert imu.status is Status.WARN, imu.status
        assert "已由落地转向互校确认" in imu.summary
        # 告警本身不能被抹掉
        assert "偏高" in imu.summary

    def test_warn_item_still_counted_in_reported_warnings(self):
        """回填成 WARN 后，Report.warned 要包含它 —— 否则判定会全绿。"""
        from core.verdict import CheckResult, Report, Status

        rep = Report(host="x", user="u", started_at="t")
        imu = CheckResult(number=18, title="IMU", status=Status.WARN,
                          needs_ground=True, pending_from=Status.WARN,
                          summary="z 轴偏高；航向精度已由落地转向互校确认")
        rep.add(imu)
        assert imu in rep.warned

    def test_not_verified_stays_pending(self):
        from core.verdict import CheckResult, Status

        runner = self._runner()
        odom = CheckResult(number=12, title="里程计", status=Status.PENDING,
                           needs_ground=True,
                           summary="100 Hz；频率与静止漂移正常，航向精度待落地互校")
        runner.report.add(odom)
        runner._resolve_ground_dependents(self._ctx(False))

        assert odom.status is Status.PENDING
        assert "未验证" in odom.summary

    def test_no_affected_items_is_noop(self):
        from core.verdict import CheckResult, Status

        runner = self._runner()
        plain = CheckResult(number=1, title="网络", status=Status.PASS)
        runner.report.add(plain)
        runner._resolve_ground_dependents(self._ctx(True))
        assert plain.status is Status.PASS

    def test_both_items_resolved_together(self):
        from core.verdict import CheckResult, Status

        runner = self._runner()
        for number, title in ((8, "IMU"), (12, "里程计")):
            runner.report.add(CheckResult(
                number=number, title=title, status=Status.PENDING,
                needs_ground=True, summary="数据正常，航向精度待落地互校"))
        runner._resolve_ground_dependents(self._ctx(True))
        assert all(r.status is Status.PASS for r in runner.report.results)



class TestSpinUnitConsistency:
    """转圈判定与上报必须用同一个单位：度。

    这是实车暴露的真 bug（2026-11-07 23:35 的报告）：
    `travelled = abs(imu_tracker.total - imu0)` 拿到的是**弧度**，
    而 `stop_at` 来自命令行 `target_yaw_deg`，是**度**。

    转满一圈只累积 6.28（弧度），阈值写着 360（度），
    `6.28 >= 360` 永假 —— 探针永远不判 reached，车一直转到 90 秒超时。

    实车表现（raw.log 原文）：
        spin_left  超时 90s 未达到 360°, imu_yaw_deg=688.4, odom=875.38
        spin_right 超时 90s 未达到 360°, imu_yaw_deg=-614.61, odom=-857.66
    车转了两圈多才停，闭合误差 1.39 m。

    原有 TestYawAccumulation 只测了 `YawTracker.degrees`，
    **没测循环里的比较**，所以这个 bug 溜过去了。
    """

    @staticmethod
    def _load():
        import math
        import sys
        import types

        for name in ("rospy", "ackermann_msgs", "ackermann_msgs.msg",
                     "nav_msgs", "nav_msgs.msg", "sensor_msgs", "sensor_msgs.msg"):
            sys.modules.setdefault(name, types.ModuleType(name))
        sys.modules["ackermann_msgs.msg"].AckermannDrive = type("AckermannDrive", (), {})
        sys.modules["nav_msgs.msg"].Odometry = type("Odometry", (), {})
        sys.modules["sensor_msgs.msg"].Imu = type("Imu", (), {})

        from core.paths import resource_path
        src = resource_path("probes/spin_probe.py").read_text(encoding="utf-8")
        head = src.split("def publish(")[0]
        ns = {"__name__": "spinmod"}
        exec(compile(head, "spin_probe", "exec"), ns)
        return ns["covered_deg"], math

    def test_one_full_turn_is_360_degrees_not_6_28(self):
        """转满一圈必须给出 360，不是 2π。

        这一条直接复现原 bug：修复前返回 6.28，与阈值 360 比较永假。
        """
        covered_deg, math = self._load()
        value = covered_deg(2 * math.pi, 0.0)
        assert abs(value - 360.0) < 0.01, (
            f"转一圈得到 {value}，单位不是度（应当 360）"
        )

    def test_360_reaches_a_360_target(self):
        """转满 360° 时，`travelled >= stop_at` 必须成立。

        这是 reached 的判定条件本身，不是推导。
        """
        covered_deg, math = self._load()
        stop_at = 360.0
        assert covered_deg(2 * math.pi, 0.0) >= stop_at

    def test_real_vehicle_reading_matches_reported_degrees(self):
        """用实车 raw.log 的弧度值复算，应得到报告里那个度数。

        spin_left 的 imu_yaw_deg 报的是 688.4°，对应弧度差约 12.01。
        """
        covered_deg, math = self._load()
        rad = math.radians(688.4)
        assert abs(covered_deg(rad, 0.0) - 688.4) < 0.1

    def test_negative_direction_uses_absolute(self):
        """右转（负方向）也按绝对值比较，与 stop_at 的正数语义一致。"""
        covered_deg, math = self._load()
        assert abs(covered_deg(-2 * math.pi, 0.0) - 360.0) < 0.01

    def test_anomaly_threshold_is_reachable(self):
        """1.3 倍阈值（468°）必须能被达到，否则异常检测永不触发。

        原 bug 下 anomaly_at=468 也永不成立，所以只能超时 ——
        这正是报告里「超时 90s」而非「已转过 xxx° 判定异常」的原因。
        """
        covered_deg, math = self._load()
        anomaly_at = 360.0 * 1.3
        assert covered_deg(math.radians(470), 0.0) >= anomaly_at

    def test_base_offset_is_subtracted(self):
        """起点不是 0 时也要正确：只算相对变化量。"""
        covered_deg, math = self._load()
        base = math.radians(-170)
        now = base + 2 * math.pi
        assert abs(covered_deg(now, base) - 360.0) < 0.01

    def test_probe_uses_the_shared_function_in_both_places(self):
        """判定与上报走同一个转换函数。

        单位一旦在两个地方各写一遍，就会再次漂移。
        这里断言源码里不再出现裸的 `abs(imu_tracker.total - imu0)`
        直接拿去比较的写法。
        """
        from core.paths import resource_path
        src = resource_path("probes/spin_probe.py").read_text(encoding="utf-8")
        assert "travelled = covered_deg(" in src, (
            "循环判定没有用 covered_deg()，单位可能又散了"
        )
        assert "travelled = abs(imu_tracker.total - imu0)" not in src, (
            "出现了裸的弧度比较，会重现永不 reached 的 bug"
        )


class TestSpinGeometryWiring:
    """轴距/轮距必须真的传到 _run_spin，否则打滑判据会静默失效。

    2026-11-10 实车报告里写着「缺轴距/轮距参数，无法与理论值对比」——
    因为 `track` 写成了从 spin 段读，而 baseline 里它在 motion.track_m
    （与 spin 平级），永远读到 0。
    这种「配置写了但读不到」的 bug 不会报错，只会让判据静默降级。
    """

    def test_run_passes_track_from_motion_top_level(self):
        """run() 要从 motion 顶层取 track_m 并传下去。"""
        import inspect
        from checks import motion
        src = inspect.getsource(motion.run)
        assert '"track_m"' in src and "cfg.get(" in src, (
            "run() 没从 motion 顶层读 track_m，打滑判据会拿不到轮距"
        )
        assert "track=" in src, "run() 没把 track 传给 _run_ground"

    def test_run_ground_forwards_track_to_spin(self):
        import inspect
        from checks import motion
        src = inspect.getsource(motion._run_ground)
        assert "track=track" in src, "_run_ground 没把 track 转给 _run_spin"

    def test_geometry_measured_when_track_given(self, monkeypatch):
        """给了轮距就该出现「转向几何」测量项。"""
        from checks import motion
        from core.verdict import CheckResult, Status
        baseline = {"motion": {"spin": {
            "speed": 0.12, "steer_angle": 0.35, "target_yaw_deg": 360,
            "max_seconds": 90, "yaw_tolerance_deg": 15, "yaw_warn_deg": 30,
            "closure_warn_m": 0.3, "track_m": 0.1631, "slip_tolerance_pct": 15,
        }, "safety": {"spin_max_speed_mps": 0.25, "spin_max_seconds": 120}}}
        rec = _ProbeRecorder([_spin(360.5), _spin(-360.5)])
        monkeypatch.setattr(motion, "run_probe", rec)
        ctx = _FakeCtx(baseline, "full")
        res = CheckResult(number=18, title="运动控制", status=Status.PASS)
        motion._run_spin(ctx, baseline["motion"]["spin"], res,
                         baseline["motion"]["safety"],
                         wheelbase=0.261, track=0.1631)
        names = [m.name for m in res.measurements]
        assert "转向几何" in names, f"没有几何项：{names}"
        geom = next(m for m in res.measurements if m.name == "转向几何")
        assert "理论打滑" in str(geom.value)

    def test_no_geometry_without_track(self, monkeypatch):
        """不给轮距就不该凭空算打滑 —— 缺参数要显式缺席，不能猜。"""
        from checks import motion
        from core.verdict import CheckResult, Status
        baseline = {"motion": {"spin": {
            "speed": 0.12, "steer_angle": 0.35, "target_yaw_deg": 360,
            "max_seconds": 90, "yaw_tolerance_deg": 15, "yaw_warn_deg": 30,
            "closure_warn_m": 0.3,
        }, "safety": {"spin_max_speed_mps": 0.25, "spin_max_seconds": 120}}}
        rec = _ProbeRecorder([_spin(360.5), _spin(-360.5)])
        monkeypatch.setattr(motion, "run_probe", rec)
        ctx = _FakeCtx(baseline, "full")
        res = CheckResult(number=18, title="运动控制", status=Status.PASS)
        motion._run_spin(ctx, baseline["motion"]["spin"], res,
                         baseline["motion"]["safety"],
                         wheelbase=0.261, track=0)
        names = [m.name for m in res.measurements]
        assert "转向几何" not in names

    def test_baseline_declares_both_geometry_values(self):
        """产品配置必须同时给出轴距与轮距，否则几何判据不完整。"""
        import yaml
        from core.paths import resource_path
        data = yaml.safe_load(
            resource_path("products/tianracer_t110_rdk/baseline.yaml")
            .read_text(encoding="utf-8"))
        motion_cfg = data["motion"]
        assert motion_cfg.get("wheelbase_m"), "baseline 缺 wheelbase_m"
        assert motion_cfg.get("track_m"), "baseline 缺 track_m"
        assert motion_cfg["spin"].get("slip_tolerance_pct"), \
            "baseline 缺 slip_tolerance_pct"


class TestGroundDependentsMustBePending:
    """没做落地互校时，IMU/里程计必须是 PENDING，不能是 PASS。

    2026-11-13 实测发现：motion="none" 时 imu/odom 走普通 PASS 路径
    （频率与静态指标都正常），_resolve_ground_dependents 的 else 分支
    只替换了摘要文字、没有设 status，于是报告出现
    「✅ PASS / 航向精度未验证」——把测了一半当成测完了（违反 ADR-0002）。
    """

    def test_else_branch_sets_pending_explicitly(self):
        import inspect
        from core import runner
        src = inspect.getsource(runner.Runner._resolve_ground_dependents)
        # else 分支里必须显式赋 PENDING
        idx = src.index("else:")
        else_block = src[idx:]
        assert "item.status = Status.PENDING" in else_block, (
            "else 分支没有显式设 PENDING —— 未做落地互校的项会显示成 PASS"
        )

    def test_pending_items_stay_pending_without_spin(self):
        """行为验证：spin_verified=False 时 needs_ground 项转 PENDING。"""
        from core.verdict import CheckResult, Report, Status

        class _Ctx:
            spin_verified = False
            def __init__(self):
                self.said = []
            def say(self, msg):
                self.said.append(msg)

        runner_obj = object.__new__(self._runner_cls())
        item = CheckResult(number=18, title="IMU", status=Status.PASS,
                           summary="50 Hz，航向精度待落地互校", needs_ground=True)
        rep = Report(host="x", user="u", started_at="t")
        rep.add(item)
        runner_obj.report = rep
        runner_obj._resolve_ground_dependents(_Ctx())
        assert item.status is Status.PENDING, item.status

    @staticmethod
    def _runner_cls():
        from core.runner import Runner
        return Runner


class TestPendingSurvivesWarn:
    """静态指标 WARN 时，IMU/里程计仍必须标 PENDING。

    2026-11-17 实测发现：PENDING 逻辑原来写在 `else`（即 PASS）分支里，
    所以只要静态指标判 WARN，就不会标 PENDING、needs_ground 也不置位。
    后果：
      - 第 18 项显示 WARN 而不是「待验证」；
      - 判定时只报「致命项未完成落地互校：里程计」，IMU 被漏掉；
      - 落地互校通过后，IMU 也不会被 _resolve_ground_dependents 回填成 PASS。
    """

    def test_imu_warn_still_pending(self, monkeypatch):
        from checks import imu as imu_mod
        monkeypatch.setattr(imu_mod, "measure_hz", lambda *a, **k: 50.0)
        # z=10.4：在 [9.4, 10.6] 内但高于 warn_high=10.3 → WARN
        monkeypatch.setattr(imu_mod, "run_probe", lambda *a, **k: {
            "ok": True,
            "accel": {"x": 0.1, "y": 0.1, "z": 10.4},
            "accel_norm": 10.4,
            "gyro": {"x": 0.001, "y": 0.001, "z": 0.001},
            "roll_deg": 0.5, "pitch_deg": 0.5,
        })
        ctx = _FakeCtx({}, motion_level="none")
        result = imu_mod.run(ctx)
        assert result.status is Status.PENDING, result.status
        assert result.needs_ground is True

    def test_imu_z_near_lower_bound_is_not_warn(self, monkeypatch):
        """z=9.68 接近下限 9.4，但没超出 → 应 PASS（warn 只在上限侧）。"""
        from checks import imu as imu_mod
        monkeypatch.setattr(imu_mod, "measure_hz", lambda *a, **k: 50.0)
        monkeypatch.setattr(imu_mod, "run_probe", lambda *a, **k: {
            "ok": True,
            "accel": {"x": 0.1, "y": 0.1, "z": 9.68},
            "accel_norm": 9.68,
            "gyro": {"x": 0.001, "y": 0.001, "z": 0.001},
            "roll_deg": 0.5, "pitch_deg": 0.5,
        })
        ctx = _FakeCtx({}, motion_level="none")
        result = imu_mod.run(ctx)
        # 转了 PENDING，但不应带 WARN 的痕迹
        assert result.status is Status.PENDING
        assert "偏高" not in result.summary, result.summary

    def test_imu_skip_stays_skip(self, monkeypatch):
        """探针失败（没数据）保持 SKIP，不能被 PENDING 覆盖。"""
        from checks import imu as imu_mod
        monkeypatch.setattr(imu_mod, "measure_hz", lambda *a, **k: 50.0)
        monkeypatch.setattr(imu_mod, "run_probe", lambda *a, **k: {
            "ok": False, "reason": "no data",
        })
        ctx = _FakeCtx({}, motion_level="none")
        result = imu_mod.run(ctx)
        assert result.status is Status.SKIP, result.status

    def test_odom_warn_still_pending(self, monkeypatch):
        """odom 的 WARN 只能来自频率（drift 判定没有 warn 区）。"""
        from checks import odom as odom_mod
        # hz=96：在 95–105 内但 < 95+2 → WARN
        monkeypatch.setattr(odom_mod, "run_probe", lambda *a, **k: {
            "ok": True, "hz": 96.0, "static_drift_m": 0.0001,
            "start": {"x": 0.0, "y": 0.0, "yaw": 0.0},
            "end": {"x": 0.0, "y": 0.0, "yaw": 0.0},
        })
        ctx = _FakeCtx({}, motion_level="none")
        result = odom_mod.run(ctx)
        assert result.status is Status.PENDING, result.status
        assert result.needs_ground is True


# ---------------------------------------------------------------------------
# PR5 审查 P1-6：左右方向完全相反仍判 PASS
# ---------------------------------------------------------------------------

class TestSpinDirectionGuard:
    """方向必须按**带符号**的目标与误差判断，反向要 FAIL 并停止后续运动段。

    旧判据 `abs(abs(imu) - abs(target))` 让「左转指令 +360°、实测 −360°」
    的误差也等于 0：左右两圈方向全反，报告仍是四个 PASS + verified=True，
    进而把 IMU / 里程计的「待落地验证」释放成 PASS（PR5 审查 P1-6）。

    本组用**生产值**（容差 3°、告警 8°，ADR-0008），不是放大的测试专用值。
    """

    BASELINE = {
        "motion": {
            "micro_pulse": {"speed": 0.05, "duration": 0.1,
                            "min_displacement_m": 0.0005},
            "bench": {
                "forward_speed": 0.1, "forward_duration": 0.1,
                "min_displacement_m": 0.005,
                "reverse_speed": -0.1, "reverse_duration": 0.1,
                "steer_angle": 0.3, "steer_duration": 0.1,
                "steer_speed": 0.05,
            },
            "ground": {
                "forward_speed": 0.1, "forward_duration": 0.1,
                "forward_expected_m": 0.3, "forward_tolerance": 0.2,
                "reverse_speed": -0.1, "reverse_duration": 0.1,
                "reverse_expected_m": 0.3, "reverse_tolerance": 0.2,
                "steer_angle": 0.3, "steer_duration": 0.1,
                "steer_expected_yaw_deg": 11, "steer_tolerance_deg": 6,
            },
            "spin": {
                "speed": 0.12, "steer_angle": 0.35, "target_yaw_deg": 360,
                "max_seconds": 90,
                "yaw_tolerance_deg": 3, "yaw_warn_deg": 8,
                "closure_warn_m": 0.3, "slip_tolerance_pct": 15,
            },
            "safety": {"spin_max_speed_mps": 0.25, "spin_max_seconds": 120},
        }
    }

    def _run_spin(self, monkeypatch, responses):
        from checks import motion

        rec = _ProbeRecorder(responses)
        monkeypatch.setattr(motion, "run_probe", rec)
        ctx = _FakeCtx(self.BASELINE, "full")
        result = CheckResult(number=20, title="运动控制", status=Status.PASS)
        statuses, verified = motion._run_spin(
            ctx, self.BASELINE["motion"]["spin"], result,
            self.BASELINE["motion"]["safety"], wheelbase=0.261, track=0.1631)
        return statuses, verified, result, ctx, rec

    @staticmethod
    def _motion(dyaw=0.0):
        return {"ok": True, "dist_m": 0.30, "dyaw_deg": dyaw,
                "avg_speed": 0.10, "duration": 3.0}

    def test_full_reverse_is_fail(self, monkeypatch):
        """左转指令 +360°、实测 −360°（完全反向）→ FAIL，不是 PASS。"""
        statuses, verified, result, ctx, rec = self._run_spin(
            monkeypatch, [_spin(-360.0)])

        assert any(s is Status.FAIL for s in statuses), statuses
        assert verified is False
        names = [m.name for m in result.measurements]
        assert any("方向" in name for name in names), names
        direction = next(m for m in result.measurements if "方向" in m.name)
        assert "方向相反" in str(direction.value), direction.value
        # 反向是结构性错误：置中止标志，右转不再发指令
        assert getattr(ctx, "motion_aborted", False) is True
        assert len(rec.calls) == 1, "方向反了还在转另一个方向"
        assert ctx.motion_abort_reason == "spin_direction_reversed"

    def test_right_reverse_is_fail_too(self, monkeypatch):
        """对称性：右转指令 −360°、实测 +360° 也要判失败。

        左圈正常（+360 合格），右圈反向：只跑右圈验证，确保不是只防左转。
        """
        from checks import motion

        # 左圈正常（+360 合格）；右圈指令 −360、实测却是 +360 → 反向
        rec = _ProbeRecorder([_spin(360.0), _spin(360.0)])
        monkeypatch.setattr(motion, "run_probe", rec)
        ctx = _FakeCtx(self.BASELINE, "full")
        result = CheckResult(number=20, title="运动控制", status=Status.PASS)
        statuses, verified = motion._run_spin(
            ctx, self.BASELINE["motion"]["spin"], result,
            self.BASELINE["motion"]["safety"], wheelbase=0.261, track=0.1631)

        assert any(s is Status.FAIL for s in statuses), statuses
        assert verified is False
        assert getattr(ctx, "motion_aborted", False) is True
        assert motion._direction_reversed(-360.0, 360.0) is True
        assert motion._direction_reversed(-360.0, -358.0) is False

    def test_358_degrees_still_passes(self, monkeypatch):
        """左转 +360°、实测 +358°（2° 内过冲）→ PASS。不能误杀正常过冲。"""
        statuses, verified, result, ctx, _ = self._run_spin(
            monkeypatch, [_spin(358.0), _spin(-358.0)])

        assert all(s is Status.PASS for s in statuses), statuses
        assert verified is True
        assert getattr(ctx, "motion_aborted", False) is False
        assert not any("方向相反" in str(m.value) for m in result.measurements)

    def test_200_degrees_short_is_fail(self, monkeypatch):
        """左转 +360°、实测 +200°（转不够）→ FAIL（姿态误差 160° ≫ 3°）。"""
        statuses, verified, result, ctx, _ = self._run_spin(
            monkeypatch, [_spin(200.0), _spin(-200.0)])

        assert any(s is Status.FAIL for s in statuses), statuses
        assert verified is False
        # 转不够不是反向，不该被写成「方向相反」——那是另一类故障
        assert not any("方向相反" in str(m.value) for m in result.measurements)
        assert getattr(ctx, "motion_aborted", False) is False

    def test_small_undershoot_is_not_reverse(self, monkeypatch):
        """354° 是 6° 未到，判 WARN（8° 内），绝不能报「方向相反」。"""
        statuses, verified, result, _, _ = self._run_spin(
            monkeypatch, [_spin(354.0), _spin(-354.0)])
        assert any(s is Status.WARN for s in statuses), statuses
        assert verified is False
        assert not any("方向相反" in str(m.value) for m in result.measurements)

    def test_reverse_flag_blocks_later_motion_segments(self, monkeypatch):
        """打桩验证标志位：置位后 _run_motion / _run_ground / _run_spin 都不发指令。"""
        from checks import motion

        calls = []
        monkeypatch.setattr(motion, "run_probe",
                            lambda *a, **k: calls.append(a))
        ctx = _FakeCtx(self.BASELINE, "full")

        # 未置位时确实会发（证明下面的断言不是「本来就没人发」）
        motion._run_motion(ctx, 0.1, 0.0, 1.0, "ground_forward", 0.5, 10.0)
        assert len(calls) == 1

        motion._mark_motion_aborted(ctx, "spin_direction_reversed")
        before = len(calls)

        result = CheckResult(number=20, title="运动控制", status=Status.PASS)
        assert motion._run_motion(ctx, 0.1, 0.0, 1.0, "ground_forward",
                                  0.5, 10.0) is None
        motion._run_ground(ctx, self.BASELINE["motion"]["ground"], result,
                           0.5, 10.0, self.BASELINE["motion"]["safety"],
                           spin_cfg=self.BASELINE["motion"]["spin"])
        motion._run_spin(ctx, self.BASELINE["motion"]["spin"], result,
                         self.BASELINE["motion"]["safety"],
                         wheelbase=0.261, track=0.1631)
        assert len(calls) == before, (
            f"置中止标志后仍发了 {len(calls) - before} 次运动指令"
        )

    def test_run_reports_direction_opposite_in_summary(self, monkeypatch):
        """端到端：motion.run() 的 summary 必须直说「方向相反」，且不再转另一侧。"""
        from checks import motion

        rec = _ProbeRecorder([
            self._motion(0.015),                     # 微脉冲
            self._motion(), self._motion(),          # 架空前进 / 后退
            self._motion(11.0), self._motion(-11.0),  # 架空左 / 右
            self._motion(), self._motion(),          # 落地前进 / 后退
            self._motion(11.0), self._motion(-11.0),  # 落地左 / 右
            _spin(-360.0),                           # 左转整圈：完全反向
            _spin(-360.0),                           # 占位（不应被取用）
        ])
        monkeypatch.setattr(motion, "run_probe", rec)
        ctx = _FakeCtx(self.BASELINE, "full")

        result = motion.run(ctx)

        assert result.status is Status.FAIL, result.status
        assert "方向相反" in result.summary, result.summary
        assert "舵机" in result.detail
        assert ctx.spin_verified is False
        spin_calls = [c for c in rec.calls if c[0] == "spin_probe"]
        assert len(spin_calls) == 1, (
            f"反向已确认，却仍跑了 {len(spin_calls)} 圈"
        )
        assert spin_calls[0][1][4] == "spin_left"


# ---------------------------------------------------------------------------
# PR5 审查 P1-7：运动中 IMU 失联仍继续发指令
# ---------------------------------------------------------------------------

class TestSpinNoStartAndFeedbackLoss:
    """运动前两路都要新鲜有限；运动中反馈断了要停车，且报告如实。"""

    BASELINE = TestSpinDirectionGuard.BASELINE

    def _run_spin(self, monkeypatch, responses):
        from checks import motion

        rec = _ProbeRecorder(responses)
        monkeypatch.setattr(motion, "run_probe", rec)
        ctx = _FakeCtx(self.BASELINE, "full")
        result = CheckResult(number=20, title="运动控制", status=Status.PASS)
        statuses, verified = motion._run_spin(
            ctx, self.BASELINE["motion"]["spin"], result,
            self.BASELINE["motion"]["safety"], wheelbase=0.261, track=0.1631)
        return statuses, verified, result, ctx, rec

    def test_no_imu_sample_skips_without_moving(self, monkeypatch):
        """IMU 没有有效样本：探针未发车 → SKIP，reason 点名 IMU。"""
        probe_reply = {
            "ok": False, "reason": "no_imu",
            "detail": "8 秒内只收到 0 帧有效 IMU 姿态（丢弃 120 帧 nan/inf）",
        }
        statuses, verified, result, _, rec = self._run_spin(
            monkeypatch, [probe_reply, dict(probe_reply)])

        assert statuses and all(s is Status.SKIP for s in statuses), statuses
        assert verified is False
        assert any("IMU" in str(m.value) for m in result.measurements), \
            [m.value for m in result.measurements]
        assert len(rec.calls) == 2  # 两侧都没发车，各留一条证据

    def test_no_odom_sample_names_odom(self, monkeypatch):
        probe_reply = {"ok": False, "reason": "no_odom",
                       "detail": "8 秒内只收到 0 帧有效里程计"}
        statuses, _, result, _, _ = self._run_spin(
            monkeypatch, [probe_reply, dict(probe_reply)])
        assert all(s is Status.SKIP for s in statuses), statuses
        assert any("里程计" in str(m.value) for m in result.measurements)

    def test_feedback_lost_stops_and_skips_second_round(self, monkeypatch):
        """运动中反馈中断：SKIP（不是 FAIL），且不再转另一侧。"""
        probe_reply = {
            "ok": True, "aborted": True, "reached": False,
            "feedback_lost": True,
            "anomaly": "反馈中断（IMU 已 2.1 秒没有有效样本），已停车",
            "imu_yaw_deg": 41.0, "odom_yaw_deg": 52.0,
            "yaw_diff_deg": 11.0, "closure_m": None, "duration": 2.3,
            "samples": 120, "imu_source": "orientation",
        }
        statuses, verified, result, ctx, rec = self._run_spin(
            monkeypatch, [probe_reply, _spin(-360.0)])

        assert any(s is Status.SKIP for s in statuses), statuses
        assert not any(s is Status.FAIL for s in statuses), statuses
        assert verified is False
        assert getattr(ctx, "spin_feedback_lost", False) is True
        assert len(rec.calls) == 1, "反馈断了还在转另一个方向"
        assert any("反馈中断" in str(m.value) for m in result.measurements)

    def test_probe_self_abort_direction_is_fail_not_skip(self, monkeypatch):
        """探针自己在圈内发现反向而 aborted：仍要判 FAIL，不能降成「用户中断」SKIP。

        回归：aborted=True 的通用分支先命中就会把方向错误写成「用户中断」。
        """
        probe_reply = {
            "ok": True, "aborted": True, "reached": False,
            "direction_reversed": True,
            "reason": "direction_reversed",
            "anomaly": "转向方向相反：指令 +0 方向，实测航向变化 -34°",
            "imu_yaw_deg": -34.0, "odom_yaw_deg": -41.0,
            "yaw_diff_deg": 7.0, "closure_m": None, "duration": 0.5,
            "samples": 50, "imu_source": "orientation",
        }
        statuses, verified, result, ctx, rec = self._run_spin(
            monkeypatch, [probe_reply, _spin(-360.0)])

        assert any(s is Status.FAIL for s in statuses), statuses
        assert not any(s is Status.SKIP for s in statuses), (
            f"方向错误被降级成 SKIP：{statuses}"
        )
        assert verified is False
        assert getattr(ctx, "motion_aborted", False) is True
        assert ctx.motion_abort_reason == "spin_direction_reversed"
        assert len(rec.calls) == 1, "反向已确认还在转另一个方向"
        assert any("方向相反" in str(m.value) for m in result.measurements)

    def test_cancel_token_is_passed_and_unique(self, monkeypatch):
        """探针必须收到本轮 token；两轮 token 不同（残留文件不会互相误伤）。"""
        from checks import motion

        rec = _ProbeRecorder([_spin(360.0), _spin(-360.0),
                              _spin(360.0), _spin(-360.0)])
        monkeypatch.setattr(motion, "run_probe", rec)
        ctx = _FakeCtx(self.BASELINE, "full")
        result = CheckResult(number=20, title="运动控制", status=Status.PASS)
        run = lambda: motion._run_spin(  # noqa: E731
            ctx, self.BASELINE["motion"]["spin"], result,
            self.BASELINE["motion"]["safety"], wheelbase=0.261, track=0.1631)
        run()
        first = [c[1][8] for c in rec.calls]
        run()
        second = [c[1][8] for c in rec.calls[len(first):]]

        assert all(token for token in first + second), first + second
        assert set(first) != set(second), (
            f"两轮用了同一 token：{first} / {second}"
        )
        # 中止文件路径也要跟着 token 走
        assert motion._abort_file(ctx) == f"/tmp/tt_spin_abort_{ctx.spin_abort_token}"

    def test_no_hardcoded_abort_path(self):
        """源码里不能再出现固定路径的 touch。"""
        from core.paths import resource_path
        src = resource_path("checks/motion.py").read_text(encoding="utf-8")
        assert 'touch /tmp/tt_spin_abort"' not in src, (
            "仍在 touch 固定路径：上一轮的残留令牌会让本轮立刻误停"
        )
        runner_src = resource_path("core/runner.py").read_text(encoding="utf-8")
        assert 'touch /tmp/tt_spin_abort"' not in runner_src


# ---------------------------------------------------------------------------
# PR5 审查 P1-7：探针本体（替身 rospy 驱动）
# ---------------------------------------------------------------------------

def _imu_msg(yaw_deg):
    import math
    import types

    yaw = math.radians(yaw_deg)
    q = types.SimpleNamespace(x=0.0, y=0.0,
                             z=math.sin(yaw / 2.0), w=math.cos(yaw / 2.0))
    gyro = types.SimpleNamespace(x=0.0, y=0.0, z=0.0)
    return types.SimpleNamespace(orientation=q, angular_velocity=gyro)


def _odom_msg(yaw_deg, x=0.0, y=0.0):
    import math
    import types

    yaw = math.radians(yaw_deg)
    q = types.SimpleNamespace(x=0.0, y=0.0,
                             z=math.sin(yaw / 2.0), w=math.cos(yaw / 2.0))
    pos = types.SimpleNamespace(x=x, y=y, z=0.0)
    pose = types.SimpleNamespace(position=pos, orientation=q)
    return types.SimpleNamespace(pose=types.SimpleNamespace(pose=pose))


def _parse_probe_result(text):
    import json

    for line in reversed((text or "").splitlines()):
        line = line.strip()
        if line.startswith("RESULT "):
            return json.loads(line[len("RESULT "):])
    raise AssertionError(f"探针没有输出 RESULT 行，实际输出：{text!r}")


def _run_spin_probe(monkeypatch, capsys, abort_prefix, script,
                    token="tok", target="360"):
    """在本地跑 probes/spin_probe.py 的 main()，用替身 rospy 驱动两路数据。

    `script(elapsed_sec) -> (imu_yaw_deg | None, odom_yaw_deg | None)`：
    返回 None 表示这一路这一拍没有数据（模拟断流）。
    返回 (payload, published)：payload 是探针的 RESULT；
    published 是 cmd 话题上实际发出去的 (speed, steering_angle) 序列。
    """
    import sys
    import time
    import types

    clock = {"t": 1000.0}

    published = []
    subs = {}
    t0 = {"v": clock["t"]}

    class _Drive:
        def __init__(self):
            self.speed = 0.0
            self.steering_angle = 0.0

    class _Pub:
        def get_num_connections(self):
            return 1

        def publish(self, msg):
            published.append((float(msg.speed), float(msg.steering_angle)))

    def deliver():
        # 车停住后航向不再变化：已发过零速就不再累积（替身也要符合物理）
        if published and published[-1][0] == 0.0:
            return
        imu_yaw, odom_yaw = script(clock["t"] - t0["v"])
        if odom_yaw is not None and "Odometry" in subs:
            subs["Odometry"](_odom_msg(odom_yaw))
        if imu_yaw is not None and "Imu" in subs:
            subs["Imu"](_imu_msg(imu_yaw))

    def sleep(seconds):
        clock["t"] += float(seconds)
        deliver()

    class _Rate:
        def __init__(self, hz):
            self.dt = 1.0 / float(hz)

        def sleep(self):
            clock["t"] += self.dt
            deliver()

    rospy = types.ModuleType("rospy")
    rospy.init_node = lambda *a, **k: None
    rospy.Publisher = lambda *a, **k: _Pub()
    rospy.Subscriber = lambda topic, typ, cb, queue_size=10: \
        subs.__setitem__(typ.__name__, cb)
    rospy.sleep = sleep
    rospy.Rate = _Rate
    rospy.is_shutdown = lambda: False

    ack = types.ModuleType("ackermann_msgs")
    ack_msg = types.ModuleType("ackermann_msgs.msg")
    ack_msg.AckermannDrive = _Drive
    ack.msg = ack_msg
    nav = types.ModuleType("nav_msgs")
    nav_msg = types.ModuleType("nav_msgs.msg")
    nav_msg.Odometry = type("Odometry", (), {})
    nav.msg = nav_msg
    sen = types.ModuleType("sensor_msgs")
    sen_msg = types.ModuleType("sensor_msgs.msg")
    sen_msg.Imu = type("Imu", (), {})
    sen.msg = sen_msg

    for name, mod in (("rospy", rospy), ("ackermann_msgs", ack),
                      ("ackermann_msgs.msg", ack_msg), ("nav_msgs", nav),
                      ("nav_msgs.msg", nav_msg), ("sensor_msgs", sen),
                      ("sensor_msgs.msg", sen_msg)):
        monkeypatch.setitem(sys.modules, name, mod)

    from core.paths import resource_path
    src = resource_path("probes/spin_probe.py").read_text(encoding="utf-8")
    ns = {"__name__": "spin_probe_under_test"}
    exec(compile(src, "spin_probe", "exec"), ns)
    # 只替掉探针自己的 time 绑定，不改全局 time 模块（避免影响 pytest）
    shim = types.ModuleType("time")
    shim.monotonic = lambda: clock["t"]
    shim.sleep = lambda seconds: None
    ns["time"] = shim
    # 中止文件落在临时目录，测试不碰真实 /tmp
    ns["ABORT_PREFIX"] = str(abort_prefix)

    monkeypatch.setattr(sys, "argv", [
        "spin_probe.py", "0.12", "0.35", target, "90", "spin_left",
        "/cmd", "/odom", "/imu", token,
    ])
    ns["main"]()
    return _parse_probe_result(capsys.readouterr().out), published


class TestSpinProbeGuards:
    """探针本体的三道闸：运动前样本质检、运动中看门狗、中止令牌。"""

    def test_imu_all_nan_never_publishes(self, monkeypatch, capsys, tmp_path):
        """IMU 全是 nan：一帧都不该发，reason 点名 IMU（打桩确认没发 cmd）。"""
        nan = float("nan")
        payload, published = _run_spin_probe(
            monkeypatch, capsys, tmp_path / "tt_spin_abort",
            lambda elapsed: (nan, 0.0))

        assert published == [], f"IMU 全 nan 却发了指令：{published[:5]}"
        assert payload["ok"] is False
        assert payload["reason"] == "no_imu", payload
        assert "IMU" in payload["detail"]

    def test_odom_all_nan_never_publishes(self, monkeypatch, capsys, tmp_path):
        nan = float("nan")
        payload, published = _run_spin_probe(
            monkeypatch, capsys, tmp_path / "tt_spin_abort",
            lambda elapsed: (0.0, nan))

        assert published == []
        assert payload["ok"] is False
        assert payload["reason"] == "no_odom", payload

    def test_feedback_loss_stops_the_car(self, monkeypatch, capsys, tmp_path):
        """运动中两路同时断流 → 立刻停车、aborted、reason=feedback_lost。"""
        def script(elapsed):
            if elapsed < 0.5:
                return (elapsed * 100.0, elapsed * 100.0)
            return (None, None)

        payload, published = _run_spin_probe(
            monkeypatch, capsys, tmp_path / "tt_spin_abort", script)

        assert payload["ok"] is True
        assert payload["feedback_lost"] is True, payload
        assert payload["aborted"] is True
        assert payload["reason"] == "feedback_lost", payload
        assert "反馈中断" in payload["anomaly"]
        assert payload["duration"] < 90, "看门狗没生效，转到了超时"
        # 停车：最后发出的一定是零速 + 回正
        assert published, "一段指令都没发，测不到停车"
        assert published[-1] == (0.0, 0.0), published[-3:]
        assert any(speed == 0.0 for speed, _ in published)

    def test_one_channel_lost_also_stops(self, monkeypatch, capsys, tmp_path):
        """只断 IMU、odom 继续：仍要停车（方向控制量没了，不能盲转）。"""
        def script(elapsed):
            if elapsed < 0.5:
                return (elapsed * 100.0, elapsed * 100.0)
            return (None, elapsed * 100.0)

        payload, published = _run_spin_probe(
            monkeypatch, capsys, tmp_path / "tt_spin_abort", script)

        assert payload["feedback_lost"] is True, payload
        assert "IMU" in payload["anomaly"]
        assert published[-1] == (0.0, 0.0)

    def test_opposite_yaw_aborts_early(self, monkeypatch, capsys, tmp_path):
        """指令左转，实测航向反向增长 → 提前 aborted，原因写「方向相反」。"""
        def script(elapsed):
            return (-elapsed * 100.0, -elapsed * 100.0)

        payload, published = _run_spin_probe(
            monkeypatch, capsys, tmp_path / "tt_spin_abort", script)

        assert payload["direction_reversed"] is True, payload
        assert payload["aborted"] is True
        assert payload["reached"] is False
        assert payload["reason"] == "direction_reversed", payload
        assert "方向相反" in payload["anomaly"]
        # 反向 30° 就收手，不该转满一整圈
        assert abs(payload["imu_yaw_deg"]) < 90, payload["imu_yaw_deg"]
        assert published[-1] == (0.0, 0.0)

    def test_normal_turn_still_reaches(self, monkeypatch, capsys, tmp_path):
        """回归：正常左转 360° 仍判 reached，不能被方向校验误杀。"""
        payload, published = _run_spin_probe(
            monkeypatch, capsys, tmp_path / "tt_spin_abort",
            lambda elapsed: (elapsed * 100.0, elapsed * 129.0))

        assert payload["ok"] is True
        assert payload["reached"] is True, payload
        assert payload["aborted"] is False
        assert payload["direction_reversed"] is False
        assert payload["imu_yaw_deg"] >= 360.0

    def test_leftover_token_from_previous_run_is_ignored(
            self, monkeypatch, capsys, tmp_path):
        """上一轮的中止文件不能影响本轮（不同 token）。"""
        prefix = tmp_path / "tt_spin_abort"
        stale = tmp_path / "tt_spin_abort_previous"
        stale.write_text("x", encoding="utf-8")

        payload, published = _run_spin_probe(
            monkeypatch, capsys, prefix,
            lambda elapsed: (elapsed * 100.0, elapsed * 129.0),
            token="current")

        assert payload["aborted"] is False, payload
        assert payload["reached"] is True, payload
        assert published, "本轮一启动就停了 —— 被上一轮的令牌误伤"
        assert stale.exists(), "删掉了别人的中止文件"

    def test_own_stale_token_is_cleared_at_start(
            self, monkeypatch, capsys, tmp_path):
        """本轮自己的旧标志会在启动时清掉（不能因为上一段异常而卡住下一段）。

        反过来验证：防误伤不能变成「永不响应中止」。运行中产生的标志
        仍会被停车循环看到（`test_own_abort_file_stops_mid_run`）。
        """

        prefix = tmp_path / "tt_spin_abort"
        (tmp_path / "tt_spin_abort_current").write_text("x", encoding="utf-8")

        payload, published = _run_spin_probe(
            monkeypatch, capsys, prefix,
            lambda elapsed: (elapsed * 100.0, elapsed * 129.0),
            token="current")

        # 启动时会先清掉自己的旧标志，所以这里应当正常转完
        assert payload["reached"] is True, payload

    def test_own_abort_file_stops_mid_run(
            self, monkeypatch, capsys, tmp_path):
        """用户点停止：本轮自己的中止文件一旦出现，立刻停车退出。

        这是防误伤改动的反向回归：token 隔离不能把「真中止」也弄失效。
        """
        prefix = tmp_path / "tt_spin_abort"
        own = tmp_path / "tt_spin_abort_current"

        def script(elapsed):
            if elapsed > 1.0:
                own.write_text("stop", encoding="utf-8")
            return (elapsed * 100.0, elapsed * 129.0)

        payload, published = _run_spin_probe(
            monkeypatch, capsys, prefix, script, token="current")

        assert payload["aborted"] is True, payload
        assert payload["reason"] == "user_abort", payload
        assert payload["reached"] is False
        assert payload["duration"] < 90, "中止文件没生效，转到了超时"
        assert published[-1] == (0.0, 0.0)

    def test_probe_uses_monotonic_clock(self):
        """计时不能用 time.time()：NTP 跳变会让超时失效。

        用 AST 而不是字符串匹配：文档里提到这个函数不算调用。
        """
        import ast
        from core.paths import resource_path

        src = resource_path("probes/spin_probe.py").read_text(encoding="utf-8")
        tree = ast.parse(src)
        clock_calls = []
        for node in ast.walk(tree):
            if (isinstance(node, ast.Attribute) and node.attr in ("time", "now")
                    and isinstance(node.value, ast.Name)
                    and node.value.id == "time"):
                clock_calls.append(node.attr)
            if (isinstance(node, ast.Attribute) and node.attr == "now"
                    and isinstance(node.value, ast.Attribute)
                    and node.value.attr == "Time"):
                clock_calls.append("Time.now")
        assert clock_calls == [], f"探针仍在用墙钟计时：{clock_calls}"
        assert "time.monotonic()" in src

    def test_abort_path_is_per_run(self):
        import sys
        import types
        from core.paths import resource_path

        for name in ("rospy", "ackermann_msgs", "ackermann_msgs.msg",
                     "nav_msgs", "nav_msgs.msg", "sensor_msgs",
                     "sensor_msgs.msg"):
            sys.modules.setdefault(name, types.ModuleType(name))

        src = resource_path("probes/spin_probe.py").read_text(encoding="utf-8")
        head = src.split("def wrap(")[0]
        ns = {"__name__": "spinmod"}
        exec(compile(head, "spin_probe", "exec"), ns)

        assert ns["abort_path"]("abc") == "/tmp/tt_spin_abort_abc"
        assert ns["abort_path"]("xyz") != ns["abort_path"]("abc")
        # 不传 token（手工调试）才退回固定路径
        assert ns["abort_path"]("") == "/tmp/tt_spin_abort"

    def test_helper_thresholds(self):
        import sys
        import types
        from core.paths import resource_path

        for name in ("rospy", "ackermann_msgs", "ackermann_msgs.msg",
                     "nav_msgs", "nav_msgs.msg", "sensor_msgs",
                     "sensor_msgs.msg"):
            sys.modules.setdefault(name, types.ModuleType(name))

        src = resource_path("probes/spin_probe.py").read_text(encoding="utf-8")
        head = src.split("def wrap(")[0]
        ns = {"__name__": "spinmod"}
        exec(compile(head, "spin_probe", "exec"), ns)

        reversed_ = ns["direction_reversed"]
        assert reversed_(1.0, -360.0) is True
        assert reversed_(1.0, 358.0) is False
        assert reversed_(1.0, -29.0) is False      # 阈值内的小抖动不算反
        assert reversed_(-1.0, 360.0) is True
        assert reversed_(-1.0, -360.0) is False
        assert ns["FEEDBACK_TIMEOUT_SEC"] == 2.0
        assert ns["finite_all"]((1.0, 2.0))
        assert not ns["finite_all"]((1.0, float("nan")))
        assert not ns["finite_all"]((float("inf"),))


# ---------------------------------------------------------------------------
# PR5 审查 P1-7：核心取消链三态
# ---------------------------------------------------------------------------

class TestCancelChainThreeState:
    """cancel_requested / stop_sent / stop_confirmed 三态如实记账。

    旧版只要 SSH **连上**就写 `stop_ok = True`：abort 文件与零速命令
    双双失败时界面仍显示「零速已发送」，不会提示用遥控器接管。
    """

    def _runner(self, token=None):
        from core.runner import Runner

        runner = Runner(host="10.0.0.9", user="u", password="p")
        runner.profile = get_profile()
        runner.record_dir = None

        class _Ctx:
            cancel_requested = False

        ctx = _Ctx()
        if token is not None:
            ctx.spin_abort_token = token
        runner._ctx = ctx
        return runner, ctx

    @staticmethod
    def _patch_remote(monkeypatch, responder, connect_error=None):
        from core.ssh import CommandResult

        calls = []

        class _Remote:
            def __init__(self, host, user, password, timeout=6):
                self.host = host

            def connect(self):
                if connect_error is not None:
                    raise connect_error
                return self

            def run(self, cmd, timeout=60, record=True):
                calls.append(cmd)
                code, out = responder(cmd)
                return CommandResult(command=cmd, exit_code=code,
                                     stdout=out, stderr="",
                                     duration_sec=0.01)

            def close(self):
                pass

        monkeypatch.setattr("core.ssh.Remote", _Remote)
        return calls

    def test_all_commands_failing_is_not_stop_ok(self, monkeypatch):
        runner, _ = self._runner("tok1")
        self._patch_remote(monkeypatch, lambda cmd: (1, ""))

        requested, stop_ok = runner.request_cancel()

        assert requested is True
        assert stop_ok is False, "SSH 连上但零速全失败，不能报 stop_ok=True"
        state = runner.cancel_state
        assert state["cancel_requested"] is True
        assert state["stop_sent"] is False
        assert state["stop_confirmed"] is False
        assert state["abort_file_ok"] is False
        assert state["zero_speed_ok"] == 0
        assert state["zero_speed_attempts"] == 2
        assert "零速命令全部失败" in state["detail"], state
        assert "停车未确认" in runner.report.aborted_reason

    def test_stop_confirmed_when_every_step_ok(self, monkeypatch):
        runner, _ = self._runner("tok2")

        def responder(cmd):
            if "rostopic echo" in cmd:
                return (0, "header:\n  seq: 1\n---")
            return (0, "publishing and latching message. Press ctrl-C to terminate")

        self._patch_remote(monkeypatch, responder)
        requested, stop_ok = runner.request_cancel()

        assert requested is True
        assert stop_ok is True
        state = runner.cancel_state
        assert state["stop_sent"] is True
        assert state["stop_confirmed"] is True
        assert state["zero_speed_ok"] == 2
        assert state["feedback_ok"] is True
        assert runner.report.aborted_reason == ""

    def test_abort_file_failure_is_reported(self, monkeypatch):
        runner, _ = self._runner("tok3")

        def responder(cmd):
            if cmd.startswith("touch "):
                return (1, "")
            if "rostopic echo" in cmd:
                return (0, "---")
            return (0, "ok")

        self._patch_remote(monkeypatch, responder)
        _, stop_ok = runner.request_cancel()

        assert stop_ok is False
        assert runner.cancel_state["stop_sent"] is False
        assert "中止文件发送失败" in runner.cancel_state["detail"]

    def test_zero_speed_failure_is_reported(self, monkeypatch):
        runner, _ = self._runner("tok4")

        def responder(cmd):
            if cmd.startswith("touch "):
                return (0, "")
            if "rostopic echo" in cmd:
                return (0, "---")
            return (1, "")

        self._patch_remote(monkeypatch, responder)
        _, stop_ok = runner.request_cancel()

        assert stop_ok is False
        assert runner.cancel_state["stop_sent"] is False
        assert "零速命令全部失败" in runner.cancel_state["detail"]

    def test_no_chassis_feedback_is_not_confirmed(self, monkeypatch):
        runner, _ = self._runner("tok5")

        def responder(cmd):
            if "rostopic echo" in cmd:
                return (0, "")     # 退出码 0 但没数据 = 没反馈
            return (0, "ok")

        self._patch_remote(monkeypatch, responder)
        _, stop_ok = runner.request_cancel()

        assert stop_ok is False
        assert runner.cancel_state["stop_sent"] is True
        assert runner.cancel_state["stop_confirmed"] is False
        assert "底盘无反馈" in runner.cancel_state["detail"]

    def test_connect_failure_is_reported(self, monkeypatch):
        runner, _ = self._runner("tok6")
        self._patch_remote(monkeypatch, lambda cmd: (0, ""),
                           connect_error=RuntimeError("no route"))

        requested, stop_ok = runner.request_cancel()

        assert requested is True
        assert stop_ok is False
        assert runner.cancel_state["failed_at"] == "connect"
        assert "SSH 连接失败" in runner.cancel_state["detail"]
        assert "停车未确认" in runner.report.aborted_reason

    def test_touch_uses_round_token(self, monkeypatch):
        runner, _ = self._runner("abc123")
        calls = self._patch_remote(monkeypatch, lambda cmd: (0, "---"))

        runner.request_cancel()

        touches = [c for c in calls if c.startswith("touch ")]
        assert touches == ["touch /tmp/tt_spin_abort_abc123"], touches
        assert runner.cancel_state["abort_file"] == "/tmp/tt_spin_abort_abc123"

    def test_no_token_means_no_touch(self, monkeypatch):
        """没有本轮 token 时不碰固定路径（它会误伤下一轮）。"""
        runner, _ = self._runner(None)
        calls = self._patch_remote(monkeypatch, lambda cmd: (0, "---"))

        runner.request_cancel()

        assert not [c for c in calls if c.startswith("touch ")], calls
        assert runner.cancel_state["abort_file"] == ""

    def test_should_abort_keeps_stop_failure_note(self, monkeypatch):
        """_should_abort 不能把「停车未确认」抹成一句「用户手动停止」。"""
        runner, _ = self._runner("tok7")
        self._patch_remote(monkeypatch, lambda cmd: (1, ""))

        runner.request_cancel()
        assert runner._should_abort() is True
        assert "停车未确认" in runner.report.aborted_reason
        assert "零速命令全部失败" in runner.report.aborted_reason

    def test_cancel_without_ctx_is_still_safe(self):
        runner, _ = self._runner("tok8")
        runner._ctx = None
        assert runner.request_cancel() == (False, False)
