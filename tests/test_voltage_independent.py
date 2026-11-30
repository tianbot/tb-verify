"""电压项是独立检测项，不再作为运动测试的前置条件。

2026-11-26 用户要求：

> 电池电压检测项不再做为运动检测的必须项。只作为中间一个独立检测项

改前有两条联动（都在 `checks/motion.py` 开头）：

```python
if not voltage_known and not force_motion:
    result.status = Status.SKIP
    result.summary = "电压未知，按安全规则跳过全部运动测试"

if voltage_stop and not force_motion:
    result.status = Status.SKIP
    result.summary = f"电压 {ctx.voltage_v:.2f} V 低于安全阈值，已跳过全部运动测试"
```

改后：第 16 项电压仍独立判定（低电压判 FAIL、仍是阻断交付项），
但不再阻止第 20 项执行；只把当时的电压记进测量项作为背景。

为什么必须守住这条：`force_motion` 在 GUI 里没有任何问答项
（`ui/main_window.py` 从不写 `answers["force_motion"]`），
所以那两条一旦触发就是死路 —— 低电压/读不到电压时，
运动项永远 SKIP，用户没有任何办法在界面上绕过。
"""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core.verdict import CheckResult, Report, Status  # noqa: E402

from ._fixtures import get_profile  # noqa: E402


def _ctx(voltage_v, motion_armed=True):
    """最小的运动项上下文。voltage_v=None 表示「电压项没取到值」。"""

    class FakeCtx:
        profile = get_profile()
        baseline = {
            "motion": {
                "micro_pulse": {"speed": 0.05, "duration": 0.3,
                                "min_displacement_m": 0.0005},
                "safety": {"max_speed_mps": 0.5, "max_duration_sec": 10.0},
                "bench": {}, "ground": {},
            },
        }
        motion_level = "none"
        motion_armed = True

        def say(self, text):
            pass

    ctx = FakeCtx()
    ctx.motion_armed = motion_armed
    # 故意不设 voltage_stop / voltage_known / force_motion：
    # 这三个属性已经不存在，若代码还读它们，getattr 默认值会掩盖问题。
    ctx.voltage_v = voltage_v
    return ctx


@pytest.fixture
def pulse_ok(monkeypatch):
    from checks import motion

    monkeypatch.setattr(motion, "run_probe", lambda *a, **k: {
        "ok": True, "dist_m": 0.0037, "dyaw_deg": 0.0,
    })


class TestLowVoltageDoesNotSkipMotion:
    """低电压不再拦运动测试。"""

    def test_low_voltage_still_runs_the_pulse(self, pulse_ok):
        from checks import motion

        result = motion.run(_ctx(voltage_v=10.40))
        assert result.status is not Status.SKIP, (
            "电压低于交付线时不应再跳过运动项 —— "
            "电压是独立检测项，由第 16 项自己判 FAIL"
        )
        # 微脉冲跑通了 → WARN（只验证了电机响应，未验证行驶精度）
        assert result.status is Status.WARN

    def test_low_voltage_is_recorded_as_background(self, pulse_ok):
        from checks import motion

        result = motion.run(_ctx(voltage_v=10.40))
        names = [m.name for m in result.measurements]
        assert "本次电压" in names, names
        entry = next(m for m in result.measurements if m.name == "本次电压")
        assert entry.value == "10.40"
        assert entry.unit == "V"
        assert "不影响本项执行" in entry.note

    def test_unknown_voltage_does_not_skip_either(self, pulse_ok):
        """读不到电压 ≠ 禁止运动。之前这条会 SKIP 且界面无从绕过。"""
        from checks import motion

        result = motion.run(_ctx(voltage_v=None))
        assert result.status is not Status.SKIP, (
            "电压未知时不应跳过运动项；force_motion 在 GUI 里没有出口"
        )

    def test_no_voltage_measurement_when_unknown(self, pulse_ok):
        """没有电压值就不写这一行，避免报告出现空的「本次电压」。"""
        from checks import motion

        result = motion.run(_ctx(voltage_v=None))
        assert "本次电压" not in [m.name for m in result.measurements]


class TestMotionStillRequiresArming:
    """电压解耦了，但「必须经用户授权」这条安全底线不能松。"""

    def test_not_armed_still_skips(self, pulse_ok):
        from checks import motion

        result = motion.run(_ctx(voltage_v=12.0, motion_armed=False))
        assert result.status is Status.SKIP
        assert "未允许车辆微动" in result.summary


class TestVoltageCheckItselfUnchanged:
    """电压项自身的判定不变：低电压仍判 FAIL。"""

    def test_low_voltage_still_fails(self):
        from checks import voltage

        ctx = _ctx(voltage_v=None)
        base_node = ctx.profile.ros.topic("base_node")

        class FakeRemote:
            def run(self, cmd, timeout=30, record=True):
                from core.ssh import CommandResult

                if "rosnode list" in cmd:
                    out = f"{base_node}\n"
                elif "rostopic echo" in cmd:
                    # _strict_float 只接受单行纯数字（拒绝日志时间戳）
                    out = "10.40\n"
                else:
                    out = ""
                return CommandResult(command=cmd, exit_code=0, stdout=out,
                                     stderr="", duration_sec=0.0)

        ctx.remote = FakeRemote()
        ctx.owns_bringup = False
        ctx.baseline = {"voltage": {"full_v": 12.4, "normal_v": 11.0,
                                    "low_v": 11.0, "sample_timeout_sec": 90}}
        result = voltage.run(ctx)
        assert result.status is Status.FAIL
        # 关键字句还在（必须充电），但不能再声称会跳过运动
        assert "必须充电" in result.summary
        assert "跳过" not in result.summary, result.summary
        assert "不会阻止第 20 项" in (result.detail or "")


class TestLowVoltageStillBlocksDelivery:
    """解耦的是「执行顺序」，不是「交付判定」。"""

    def test_low_voltage_fail_blocks_delivery(self):
        report = Report(host="h", user="u", started_at="now")
        for number in range(1, 20):
            report.add(CheckResult(number=number, title=f"项{number}",
                                   status=Status.PASS, phase="static",
                                   summary="ok"))
        volt = CheckResult(number=16, title="电源与电池电压",
                           status=Status.FAIL, phase="runtime",
                           summary="10.40 V 低于交付线 11.0 V，必须充电")
        volt.add("电压", "10.40", "V", expected="≥ 11.0 V")
        # 用真正的第 16 项结果替换占位项
        report.results[15] = volt

        assert report.verdict.startswith("不具备交付条件")
        items = report.blocking_items
        assert [i["number"] for i in items] == [16]
        assert items[0]["phase_label"] == "运行时检查（需 bringup）"


class TestNoDeadConfigOrContextFields:
    """删掉的配置键与 ctx 字段不该再被任何生产代码读取。"""

    def test_runner_context_has_no_voltage_switch(self):
        from core import runner

        fields = set(runner.Context.__dataclass_fields__)
        for gone in ("voltage_stop", "voltage_known", "force_motion"):
            assert gone not in fields, f"{gone} 已废弃，不该还留在 Context 里"

    def test_voltage_cache_kept_for_report(self):
        """voltage_v 必须保留 —— 报告要用它，运动项也要注明背景。"""
        from core import runner

        assert "voltage_v" in runner.Context.__dataclass_fields__

    def test_baseline_has_no_stop_key(self):
        baseline = get_profile().baseline_section("voltage")
        assert "stop_test_below_v" not in baseline

    def test_required_keys_do_not_demand_it(self):
        """BASELINE_REQUIREMENTS 若还列着它，老配置会加载失败。"""
        from core.profile import BASELINE_REQUIREMENTS

        assert "voltage.stop_test_below_v" not in BASELINE_REQUIREMENTS["voltage"]
