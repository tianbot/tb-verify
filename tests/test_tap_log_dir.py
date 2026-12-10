"""PR5 审查 P0-1：`tap.log_dir` 的校验必须能兜住 `rm -rf`。

背景
----
`core/runner.py` 每次检测开始前会对 `tap.log_dir` 执行 `rm -rf`
（清掉上次采集的残留，否则第 12 项会把旧数据当本次结果判 PASS —— R10 审查）。

而 `log_dir` 完全来自 `products/<id>/profile.yaml`，原校验只有
`startswith("/")`。实测这些值全部通过：

    /              → rm -rf /            （灾难）
    /etc /usr      → 删系统目录
    /home/sunrise  → 删家目录
    /tmp/../home   → 规范化后是 /home

所以本文件守三件事：
  1. 非临时目录 / 挂载点本身 / 路径穿越 必须被拒；
  2. 合法路径要照旧通过，且**返回规范化后的值**（判断的和删除的必须是同一个）；
  3. 带空格这类正常变体不能被误伤（`checks/protocol.py` 已按引号处理）。

第 2 条是这次修复的关键细节：如果只做拒绝、仍把原始串返回，
`/tmp/tap/../tap` 会通过校验却把未规范化的串交给 `rm -rf`，
校验与实际删除的路径就不是同一个 —— 等于没修。
"""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core.profile import ProfileError, _build_tap  # noqa: E402

WHERE = "tianracer_t110_rdk.tap"


def build(log_dir):
    return _build_tap({"enabled": True, "log_dir": log_dir}, WHERE)


class TestRejectsDangerousPaths:
    """会删掉系统/家目录的取值，一个都不能放过。"""

    @pytest.mark.parametrize("dangerous", [
        "/",                    # rm -rf /
        "/etc",                 # 系统配置
        "/usr",                 # 系统程序
        "/home",                # 所有用户的家目录
        "/home/sunrise",        # 本机家目录
        "/root",
        "/var",                 # 注意 /var/tmp 合法，但 /var 本身不行
        "/boot",
    ])
    def test_absolute_but_outside_temp_roots(self, dangerous):
        with pytest.raises(ProfileError) as ei:
            build(dangerous)
        # 报错要能让人直接看到「这个路径会被 rm -rf」
        assert "rm -rf" in str(ei.value)
        assert dangerous in str(ei.value)

    @pytest.mark.parametrize("traversal", [
        "/tmp/../home",
        "/tmp/tap/../../etc",
        "/tmp/./../../usr",
        "/var/tmp/../../root",
        "/tmp/..",
    ])
    def test_path_traversal_is_resolved_then_rejected(self, traversal):
        """必须按规范化后的真实目标判断，不能只看字符串开头。"""
        with pytest.raises(ProfileError) as ei:
            build(traversal)
        # 报错里要同时给出原文与规范化结果，便于现场定位
        assert "规范化为" in str(ei.value)

    @pytest.mark.parametrize("mount_point", ["/tmp", "/var/tmp", "/tmp/", "/tmp/."])
    def test_mount_point_itself_is_rejected(self, mount_point):
        """删掉 /tmp 本身会连累系统上所有程序的临时文件，不允许。"""
        with pytest.raises(ProfileError):
            build(mount_point)

    def test_relative_path_still_rejected(self):
        with pytest.raises(ProfileError) as ei:
            build("relative/path")
        assert "绝对路径" in str(ei.value)


class TestAcceptsLegitimatePaths:
    """合法路径不能被误伤 —— 收紧校验不等于禁掉正常用法。"""

    def test_default_temp_path(self):
        assert build("/tmp/tap").log_dir == "/tmp/tap"

    def test_var_tmp_is_allowed(self):
        """已有测试用 /var/tmp/custom_tap，白名单要覆盖它。"""
        assert build("/var/tmp/custom_tap").log_dir == "/var/tmp/custom_tap"

    def test_nested_subdirectory_is_allowed(self):
        assert build("/tmp/a/b/c").log_dir == "/tmp/a/b/c"

    def test_path_with_space_still_allowed(self):
        """带空格的路径由 checks/protocol.py 的引号处理，不该在这里禁掉。"""
        assert build("/tmp/my tap").log_dir == "/tmp/my tap"

    def test_missing_key_falls_back_to_default(self):
        assert _build_tap({"enabled": True}, WHERE).log_dir == "/tmp/tap"
        assert _build_tap({"enabled": True, "log_dir": ""}, WHERE).log_dir == "/tmp/tap"


class TestReturnsNormalisedPath:
    """判断用的路径与实际删除的路径必须是同一个。"""

    @pytest.mark.parametrize("raw,expected", [
        ("/tmp/tap/", "/tmp/tap"),
        ("/tmp/tap/.", "/tmp/tap"),
        ("/tmp//tap", "/tmp/tap"),
        ("/tmp/tap/../tap", "/tmp/tap"),
        ("/tmp/a/./b", "/tmp/a/b"),
    ])
    def test_trailing_and_redundant_segments_are_collapsed(self, raw, expected):
        assert build(raw).log_dir == expected

    def test_double_slash_prefix_is_collapsed(self):
        """POSIX 允许 `//x` 有实现定义含义，normpath 会原样保留，必须先归一。"""
        assert build("//tmp/tap").log_dir == "/tmp/tap"

    def test_returned_path_is_what_gets_removed(self):
        """核心断言：返回值的规范化形式必须与校验时用的形式一致。

        这条是给 runner.py 的 `rm -rf` 兜底 —— 只要返回值已经规范化，
        runner 即便原样拼进命令，删的也是那个被校验过的目录。
        """
        cfg = build("/tmp/tap/../tap")
        assert cfg.log_dir == "/tmp/tap"
        # 规范化是幂等的：再来一次也不该变
        assert build(cfg.log_dir).log_dir == cfg.log_dir


# ---------------------------------------------------------------------------
# PR5 审查 P0-1 的第二半：只限制范围不够，还要「每轮独占」与「attach 只读」
# ---------------------------------------------------------------------------
#
# 白名单只把误删范围收窄到 /tmp/*，核心缺陷还在：
#   · attach 模式下那个目录属于用户自己起的录音进程，删掉后进程继续往
#     已解除链接的 fd 写，本轮证据永远读不出来；
#   · 每轮都删同一个目录，两个会话仍然互相踩。
# 下面用打桩的远端记录「到底发了哪些命令」，不连任何实车。

class _RecordingRemote:
    """记录远端命令的假 Remote。"""

    def __init__(self, *args, **kwargs):
        self.commands = []
        self.history = []

    def connect(self):
        pass

    def close(self):
        pass

    def run(self, command, timeout=60, record=True):
        self.commands.append(command)

        class _Out:
            stdout = ""
            stderr = ""
            exit_code = 0
            ok = True

        return _Out()


@pytest.fixture
def run_inner(monkeypatch):
    """跑一遍 `Runner._run_inner`，只关心它发了哪些远端命令。

    三个阶段换成空实现：这里验的是清理逻辑，不是检测项本身。
    返回 `(commands, runner)`，runner 上能拿到本轮的 ctx 与 profile。
    """
    from core import runner as runner_mod

    holder = {}

    def _fake_remote(*args, **kwargs):
        holder["remote"] = _RecordingRemote()
        return holder["remote"]

    monkeypatch.setattr(runner_mod, "Remote", _fake_remote)
    monkeypatch.setattr(runner_mod.ros_remote, "kill_all", lambda *a, **k: None)
    monkeypatch.setattr(runner_mod.ros_remote, "stop_launch", lambda *a, **k: None)
    for name in ("_run_static_phase", "_run_runtime_phase", "_run_motion_phase"):
        monkeypatch.setattr(runner_mod.Runner, name, lambda self, ctx: None)

    def _run(mode="auto"):
        holder.clear()
        runner = runner_mod.Runner(host="10.0.0.9", user="u", password="p",
                                   mode=mode)
        runner._run_inner()
        return holder["remote"].commands, runner

    return _run


class TestAttachModeNeverRemoves:
    """attach 模式：目录是用户的，一行 `rm -rf` 都不能发。"""

    def test_attach_sends_no_rm_rf(self, run_inner):
        commands, _ = run_inner("attach")
        removals = [c for c in commands if "rm -rf" in c]
        assert removals == [], (
            "attach 模式下采集目录属于用户自己起的进程，删掉后运行中的"
            f"录音进程会写进已解除链接的 fd，本轮证据读不出来：{removals}"
        )

    def test_attach_has_no_session_token(self, run_inner):
        """没有 token 才不会把 attach 的读取路径也指到 session 子目录。"""
        _, runner = run_inner("attach")
        assert runner._ctx.session_token == ""
        assert runner.profile.ros.tap.active_dir == runner.profile.ros.tap.log_dir


class TestEachRoundGetsItsOwnDir:
    """auto 模式：每轮一个 `<log_dir>/session-<token>`，只清这一份。"""

    def test_auto_removes_only_its_own_session_dir(self, run_inner):
        commands, runner = run_inner("auto")
        cfg = runner.profile.ros.tap
        token = runner._ctx.session_token
        assert token, "auto 模式必须生成会话 token"

        removals = [c for c in commands if "rm -rf" in c]
        assert removals, "auto 模式应当清掉本轮会话目录"
        for cmd in removals:
            assert f"/session-{token}" in cmd, cmd
            # 绝不能删父目录
            assert f"rm -rf '{cfg.log_dir}'" not in cmd, cmd

    def test_two_rounds_use_different_dirs(self, run_inner):
        first_commands, first_runner = run_inner("auto")
        second_commands, second_runner = run_inner("auto")

        first = first_runner._ctx.session_token
        second = second_runner._ctx.session_token
        assert first and second
        assert first != second, f"两轮复用了同一个采集目录：{first}"
        assert f"session-{first}" in " ".join(first_commands)
        assert f"session-{second}" in " ".join(second_commands)


class TestSessionDirOwnershipIsChecked:
    """拼出来的路径要逐条验证归属，可疑形态一律不给路径（=不删）。"""

    def test_valid_token_resolves_to_child_of_log_dir(self):
        cfg = build("/tmp/tap")
        assert cfg.verified_session_dir("abc123") == "/tmp/tap/session-abc123"

    @pytest.mark.parametrize("bad", ["", "  ", "..", "a/b", "../x", "a b"])
    def test_suspicious_tokens_are_refused(self, bad):
        cfg = build("/tmp/tap")
        assert cfg.verified_session_dir(bad) == ""

    def test_session_dir_requires_token(self):
        with pytest.raises(ValueError):
            build("/tmp/tap").session_dir("")

    def test_active_dir_falls_back_when_token_invalid(self):
        """token 不可信时退回 log_dir，不能拼出父目录以外的路径。"""
        cfg = build("/tmp/tap")
        cfg.session_token = "../etc"
        assert cfg.active_dir == "/tmp/tap"


class TestWriteAndReadPathsAgree:
    """车端补丁按 dir_env 写，第 12 项按 log_path 读 —— 必须同一目录。"""

    def test_dir_env_exports_session_dir_not_parent(self):
        import dataclasses
        from core.profile import load

        prof = load("tianracer_t110_rdk")
        old = prof.ros.tap
        prof.ros.tap = dataclasses.replace(old, enabled=True, session_token="tok9")
        try:
            prefix = prof.ros_env_prefix()
            # 值必须带引号：log_dir 允许含空格（`/tmp/my tap`），裸拼会让
            # 车端只拿到前半截（PR5 P1-3 的尾巴）。这里解析出实际值再比对，
            # 不断言具体引号形式 —— 那是实现细节。
            key = f"export {prof.ros.tap.dir_env}="
            assert key in prefix, prefix
            value = prefix.split(key, 1)[1].split(";", 1)[0].strip()
            assert value.strip("'") == f"{prof.ros.tap.log_dir}/session-tok9", value
            # 写（export）与读（log_path）指向同一处
            assert prof.ros.tap.log_path("to_mcu.raw") == \
                f"{prof.ros.tap.log_dir}/session-tok9/to_mcu.raw"
        finally:
            prof.ros.tap = old

