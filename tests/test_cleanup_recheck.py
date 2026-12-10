"""清理使用痕迹后的复检：保留初测、追加复检（2026-11-19 审查 P1-11）。

审查原话：
> 手工清理后的复检直接替换自动采集的第 11 项并重渲染交付结论，原始判定
> 仅可能从日志推断，清理动作也未写入这条路径的 `report.cleanup_declaration`。
> 这与 `AGENTS.md` 保留自动判定及单独记录人工复核的要求冲突。

这里守住五条：
  1. 初测快照是**深拷贝**，与 results 不共享对象
  2. 复检**追加**，不替换；初测第 11 项仍是 WARN
  3. 复检记录带 `recheck_of` / `recheck_at`，原始项带 `superseded_by`
  4. 清理动作写进 `cleanup_declaration`，且带清理时间
  5. 判定依据可追溯（`verdict_basis`），不是静默替换
"""

import os
import sys
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core.verdict import CheckResult, Report, Status  # noqa: E402


def _initial_report(warn_number=11):
    """初测报告：20 项，第 11 项 WARN（历史 900 行），其余 PASS。"""
    report = Report(host="192.168.1.128", user="sunrise",
                    started_at="2026-11-19 14:00:00")
    for number in range(1, 21):
        if number == warn_number:
            item = CheckResult(
                number=number, title="使用痕迹", status=Status.WARN,
                summary="bash_history 900 行，交付前可清理",
            )
            item.add("bash_history", 900, "行", expected="< 800 行")
            item.add("ROS 日志体积", 12, "MB", expected="< 200 MB")
        else:
            item = CheckResult(number=number, title=f"检测项 {number}",
                               status=Status.PASS, summary="正常")
        report.add(item)
    report.finished_at = "2026-11-19 14:05:00"
    return report


def _recheck_pass():
    """清理后复检结果：PASS。"""
    item = CheckResult(number=11, title="使用痕迹", status=Status.PASS,
                       summary="痕迹量正常")
    item.add("bash_history", 900, "行", expected="< 800 行")
    item.add("ROS 日志体积", 1, "MB", expected="< 200 MB")
    return item


class TestInitialSnapshot:
    def test_snapshot_is_deep_copy_not_alias(self):
        """快照必须是深拷贝：改 results 不能影响快照。"""
        report = _initial_report()
        report.snapshot_initial()
        assert len(report.initial_results) == 20
        snapshot_item = next(r for r in report.initial_results
                             if r.number == 11)
        live_item = next(r for r in report.results if r.number == 11)
        assert snapshot_item is not live_item, "快照与 results 指向同一个对象"
        assert snapshot_item.measurements[0] is not live_item.measurements[0], (
            "快照里的 Measurement 与 results 共享对象，改一处会串"
        )

        # 改现场结果，快照不能跟着变
        live_item.status = Status.PASS
        live_item.summary = "被改过了"
        assert snapshot_item.status is Status.WARN
        assert snapshot_item.summary == "bash_history 900 行，交付前可清理"

    def test_snapshot_is_idempotent(self):
        """重复调用快照不能被后来的状态覆盖。"""
        report = _initial_report()
        report.snapshot_initial(at="2026-11-19 14:06:00")
        for item in report.results:
            if item.number == 11:
                item.status = Status.PASS
        report.snapshot_initial()
        assert report.initial_snapshot_at == "2026-11-19 14:06:00"
        assert next(r for r in report.initial_results
                    if r.number == 11).status is Status.WARN

    def test_no_snapshot_means_empty(self):
        """未复检时不应凭空多出一份快照。"""
        report = _initial_report()
        assert report.initial_results == []
        assert report.verdict_basis == "初测自动判定"


class TestRecheckAppendsNotReplaces:
    def test_original_warn_stays_and_recheck_is_appended(self):
        """核心断言：原始第 11 项仍在（WARN），且有一条复检记录（PASS）。"""
        report = _initial_report()
        report.snapshot_initial()

        report.record_recheck(
            _recheck_pass(),
            cleanup="ROS 日志 12 MB → 1 MB；bash_history 900 → 900 行（按配置保留）",
            at="2026-11-19 15:04:05",
        )

        assert len(report.results) == 20, "复检不应改变初测项数"
        original = next(r for r in report.results if r.number == 11)
        assert original.status is Status.WARN, "初测 WARN 被覆盖了（P1-11 回归）"
        assert "900 行" in original.summary

        assert len(report.rechecks) == 1
        recheck = report.rechecks[0]
        assert recheck.status is Status.PASS
        assert recheck.recheck_of == 11
        assert recheck.recheck_at == "2026-11-19 15:04:05"

    def test_both_sides_are_cross_referenced(self):
        """初测项与复检记录互相标注，读者不用猜哪条是复检。"""
        report = _initial_report()
        report.snapshot_initial()
        report.record_recheck(_recheck_pass(), cleanup="清理日志",
                              at="2026-11-19 15:04:05")

        original = next(r for r in report.results if r.number == 11)
        assert original.superseded_by, "初测项没标注被复检过"
        assert "2026-11-19 15:04:05" in original.superseded_by
        assert "PASS" in original.superseded_by
        # 标注只说明「看过」，不改初测状态
        assert original.status is Status.WARN

        snapshot_item = next(r for r in report.initial_results
                             if r.number == 11)
        assert snapshot_item.superseded_by == original.superseded_by

    def test_recheck_does_not_duplicate_into_results(self):
        """复检记录只进 rechecks，不能混进 results（否则报告会重复第 11 项）。"""
        report = _initial_report()
        report.record_recheck(_recheck_pass(), cleanup="清理日志")
        numbers = [r.number for r in report.results]
        assert numbers.count(11) == 1, f"results 里第 11 项重复了：{numbers}"

    def test_multiple_rechecks_keep_history(self):
        """连续两次复检都保留，不互相覆盖。"""
        report = _initial_report()
        report.record_recheck(_recheck_pass(), cleanup="第一次清理",
                              at="2026-11-19 15:00:00")
        second = _recheck_pass()
        second.summary = "第二次复检：痕迹量正常"
        report.record_recheck(second, cleanup="第二次清理",
                              at="2026-11-19 16:00:00")
        assert len(report.rechecks) == 2
        assert [r.recheck_at for r in report.rechecks] == [
            "2026-11-19 15:00:00", "2026-11-19 16:00:00"]
        assert "第一次清理" in report.cleanup_declaration
        assert "第二次清理" in report.cleanup_declaration


class TestCleanupDeclaration:
    def test_cleanup_declaration_non_empty_and_has_time(self):
        """清理动作必须写进报告开头的 cleanup_declaration，且含清理时间。"""
        report = _initial_report()
        assert report.cleanup_declaration == ""
        report.record_recheck(
            _recheck_pass(),
            cleanup="ROS 日志 12 MB → 1 MB；bash_history 900 → 900 行",
            at="2026-11-19 15:04:05",
        )
        assert report.cleanup_declaration, "手工清理没写进 cleanup_declaration"
        assert "2026-11-19 15:04:05" in report.cleanup_declaration
        assert "ROS 日志 12 MB → 1 MB" in report.cleanup_declaration
        assert "手工清理" in report.cleanup_declaration

    def test_declaration_keeps_runner_auto_cleanup_text(self):
        """runner 自动清理写过声明时，手工清理要追加而不是覆盖。"""
        report = _initial_report()
        report.cleanup_declaration = "本次测试已清理车辆使用痕迹：ROS 日志"
        report.record_recheck(_recheck_pass(), cleanup="手工再清一次",
                              at="2026-11-19 15:04:05")
        assert "本次测试已清理车辆使用痕迹" in report.cleanup_declaration
        assert "手工再清一次" in report.cleanup_declaration


class TestVerdictIsTraceable:
    def test_verdict_basis_names_the_evidence_set(self):
        """判定依据必须写明是「初测」还是「清理后复检」，不能混着用不说。"""
        report = _initial_report()

        # 未复检：初测
        assert report.verdict_basis == "初测自动判定"
        assert "告警" in report.verdict

        report.snapshot_initial()
        report.record_recheck(_recheck_pass(), cleanup="清理日志",
                             at="2026-11-19 15:04:05")

        # 复检参与判定时要明说
        assert report.verdict_evidence == "recheck"
        assert "复检" in report.verdict_basis
        assert "第 11 项" in report.verdict_basis
        assert "其余用初测" in report.verdict_basis

    def test_verdict_uses_recheck_when_declared(self):
        """声明用复检后，判定确实按复检算（第 11 项不再是告警）。"""
        report = _initial_report()
        report.snapshot_initial()
        assert "告警" in report.verdict

        report.record_recheck(_recheck_pass(), cleanup="清理日志")
        assert report.verdict == "具备交付条件", (
            f"清理后复检 PASS，判定应为可交付，实际：{report.verdict}")
        assert report.verdict_class == "good"

    def test_verdict_uses_initial_when_declared(self):
        """只用初测判时，复检不得偷偷参与 —— 判定仍是 WARN。"""
        report = _initial_report()
        report.snapshot_initial()
        report.record_recheck(_recheck_pass(), cleanup="清理日志",
                              use_as_evidence=False)
        assert report.verdict_evidence == "initial"
        assert "复检未参与判定" in report.verdict_basis
        assert "告警" in report.verdict, (
            f"声明按初测判，却用了复检结果：{report.verdict}")
        assert report.verdict_class == "warn"

    def test_initial_items_are_not_mutated_by_verdict(self):
        """判定只读，不能把初测项改成 PASS。"""
        report = _initial_report()
        report.snapshot_initial()
        report.record_recheck(_recheck_pass(), cleanup="清理日志")
        _ = report.verdict, report.verdict_class, report.warned
        original = next(r for r in report.results if r.number == 11)
        assert original.status is Status.WARN

    def test_recheck_summary_shape_for_template(self):
        """模板展示用的数据结构：初测什么状态 → 复检什么状态。"""
        report = _initial_report()
        report.snapshot_initial()
        report.record_recheck(_recheck_pass(), cleanup="清理日志",
                              at="2026-11-19 15:04:05")
        rows = report.recheck_summary
        assert len(rows) == 1
        row = rows[0]
        assert row["recheck_of"] == 11
        assert row["initial_status"] == "warn"
        assert row["initial_disposition"] == "已清理"
        assert row["recheck_status"] == "pass"
        assert row["recheck_at"] == "2026-11-19 15:04:05"
        assert row["is_evidence"] is True

    def test_unrechecked_reports_are_unchanged(self):
        """没复检的报告，行为与改造前完全一致（不能有回归）。"""
        report = _initial_report()
        assert report.verdict == "可交付，但存在需要确认的告警项"
        assert report.verdict_class == "warn"
        assert len(report.warned) == 1
        assert report.skip_ratio == 0.0
        assert report.evidence_results is report.results


class TestRenderedReport:
    def test_render_shows_both_judgements(self, tmp_path):
        """磁盘报告要同时能读到初测判定与清理声明。"""
        from core.reporting import render

        report = _initial_report()
        report.snapshot_initial()
        report.record_recheck(
            _recheck_pass(),
            cleanup="ROS 日志 12 MB → 1 MB；bash_history 900 → 900 行",
            at="2026-11-19 15:04:05",
        )
        md_path, html_path = render(report, tmp_path)
        md = md_path.read_text(encoding="utf-8")
        html = html_path.read_text(encoding="utf-8")

        # 清理声明走模板已有的 cleanup_declaration 区块
        assert "ROS 日志 12 MB → 1 MB" in md
        assert "ROS 日志 12 MB → 1 MB" in html
        # 初测第 11 项仍在「逐项记录」里，且仍是 WARN
        assert "使用痕迹" in md
        assert "900 行" in md
        # 判定按复检（默认 use_as_evidence=True）
        assert "具备交付条件" in md


class TestUiCleanupPath:
    """UI 那条路径：_apply_cleanup_recheck 不能直接替换。"""

    @pytest.fixture(scope="module")
    def qapp(self):
        from PyQt5.QtWidgets import QApplication
        app = QApplication.instance() or QApplication(sys.argv)
        yield app

    def test_ui_appends_recheck_and_keeps_initial(self, qapp, tmp_path):
        from ui.main_window import MainWindow

        window = MainWindow()
        report = _initial_report()
        window._on_finished(report, str(tmp_path))

        data = {
            "check": _recheck_pass(),
            "logs_before_mb": 12, "logs_after_mb": 1, "logs_after_dirs": 0,
            "hist_before": 900, "hist_after": 900, "kept_history": True,
            "vim_after": 0,
        }
        check, basis = window._apply_cleanup_recheck(data)

        assert check is not None
        original = next(r for r in report.results if r.number == 11)
        assert original.status is Status.WARN, "UI 又把初测项覆盖了"
        assert len(report.rechecks) == 1
        assert report.rechecks[0].status is Status.PASS
        assert "复检" in basis
        assert report.cleanup_declaration
        assert "第 11 项" in window.verdict_label.text()

        # recheck.log 要落在报告目录，作为复检的独立出处
        log = tmp_path / "recheck.log"
        assert log.is_file(), "没写 recheck.log"
        text = log.read_text(encoding="utf-8")
        assert "initial_status = warn" in text
        assert "recheck_status = pass" in text
        assert "verdict_basis" in text

    def test_ui_source_has_no_direct_replacement(self):
        """源码级封口：这条路径不能出现直接替换初测项的写法。

        用 AST 而不是字符串搜索：本文件在 `main_window.py` 的注释里
        引用了旧写法作为历史说明，字符串搜索会把那段注释误判成回归。
        这里只看真正的赋值语句 `self.report.results[...] = ...`。
        """
        import ast

        src = (Path(__file__).resolve().parent.parent
               / "ui" / "main_window.py").read_text(encoding="utf-8")
        tree = ast.parse(src)

        def is_results_subscript(node) -> bool:
            """是否形如 self.report.results[...] 的下标。"""
            return (
                isinstance(node, ast.Subscript)
                and isinstance(node.value, ast.Attribute)
                and node.value.attr == "results"
                and isinstance(node.value.value, ast.Attribute)
                and node.value.value.attr == "report"
            )

        offenders = []
        for node in ast.walk(tree):
            # 写：self.report.results[i] = x / += x / del
            if isinstance(node, (ast.Assign, ast.AugAssign, ast.Delete)):
                targets = (node.targets if isinstance(node, ast.Assign)
                           else [node.target])
                for target in targets:
                    if is_results_subscript(target):
                        offenders.append(node.lineno)
            # 读改写：self.report.results[i].status = ...
            if isinstance(node, (ast.Assign, ast.AugAssign)):
                for target in (node.targets if isinstance(node, ast.Assign)
                               else [node.target]):
                    if (isinstance(target, ast.Attribute)
                            and is_results_subscript(target.value)):
                        offenders.append(node.lineno)

        assert not offenders, (
            "main_window.py 又直接改写了 report.results 的单项（P1-11），"
            f"行号：{offenders}"
        )
