"""「检查代码更新」必须保留 git fetch 的真实退出码（2026-11-19 审查 P1-10）。

审查原话：
> 新增的"检查代码更新"把 `git fetch` 接到 `tail`，但默认以 `tail` 的成功退出码为准。
> 认证失败、超时等仍会显示"已更新远端引用"。成功分支也只有本地 HEAD 和脏文件计数，
> 没有所称的远端差异。保留原始退出状态，读取配置指向的分支及 ahead/behind 后再汇报。

这里守住三条：
  1. 取数脚本不吃管道退出码 —— fetch 的 rc 单独回传（FETCH_RC=）
  2. rc=0 / 124（超时）/ 其它 三种情况文案不同，且失败时**不提**「已更新远端引用」
  3. 成功时要报出 ahead/behind；取不到 upstream 就说「无上游分支」，不假装成功
"""

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from ui.main_window import (  # noqa: E402
    build_sync_probe, describe_repo_sync, parse_sync_probe,
)


def _stdout(**overrides) -> str:
    """构造车端脚本会打印的那几行。"""
    fields = {
        "FETCH_RC": "0",
        "BRANCH": "feat/serial-tap-recording",
        "SHORT": "212785e raw mode fix",
        "DIRTY": "0",
        "UPSTREAM": "origin/feat/serial-tap-recording",
        "AHEAD_BEHIND": "0\t7",
    }
    fields.update(overrides)
    lines = [
        "FETCH_RC=" + fields["FETCH_RC"],
        "BRANCH=" + fields["BRANCH"],
        "SHORT=" + fields["SHORT"],
        "DIRTY=" + fields["DIRTY"],
        "UPSTREAM=" + fields["UPSTREAM"],
    ]
    if fields["AHEAD_BEHIND"] is not None:
        lines.append("AHEAD_BEHIND=" + fields["AHEAD_BEHIND"])
    return "\n".join(lines) + "\n"


class TestProbeScriptKeepsExitCode:
    def test_fetch_output_is_captured_before_tail(self):
        """脚本必须先把 fetch 输出存进变量、当场取 rc，再 tail。

        这是修 P1-10 的关键：`git fetch | tail` 的退出码是 tail 的 0。
        """
        script = build_sync_probe("/ws/src/repo")
        assert "out=$(timeout 40 git fetch origin 2>&1)" in script
        assert "rc=$?" in script
        assert 'echo "FETCH_RC=$rc"' in script
        # 不能再有「fetch 直接接管道」的写法
        assert "git fetch origin 2>&1 | tail" not in script

    def test_rc_line_comes_before_tail_output(self):
        """FETCH_RC 要在 tail 的输出之后打印，解析器才不会把日志当 rc。"""
        script = build_sync_probe("/ws/src/repo")
        assert script.index("tail -3") < script.index("FETCH_RC=")

    def test_reads_upstream_and_ahead_behind(self):
        script = build_sync_probe("/ws/src/repo")
        assert "rev-parse --abbrev-ref --symbolic-full-name '@{u}'" in script
        assert "rev-list --left-right --count HEAD...$ref" in script

    def test_uses_configured_branch_when_given(self):
        """配置里指定了分支就用它当对照目标（审查要求「配置指向的分支」）。"""
        script = build_sync_probe("/ws/src/repo", "feat/serial-tap-recording")
        assert "WANT_BRANCH='feat/serial-tap-recording'" in script
        assert "origin/$WANT_BRANCH" in script
        # 没配置分支时不能瞎猜一个
        assert "WANT_BRANCH=''" in build_sync_probe("/ws/src/repo")

    def test_branch_name_is_shell_quoted(self):
        """分支名来自配置，进 shell 前必须转义。"""
        script = build_sync_probe("/ws/src/repo", "a; rm -rf /")
        assert "a; rm -rf /" not in script.replace("'a; rm -rf /'", "")
        assert "'a; rm -rf /'" in script


class TestParseSyncProbe:
    def test_reads_all_fields(self):
        info = parse_sync_probe(_stdout(), 0)
        assert info["fetch_rc"] == 0
        assert info["branch"] == "feat/serial-tap-recording"
        assert info["upstream"] == "origin/feat/serial-tap-recording"
        assert info["ahead"] == 0
        assert info["behind"] == 7
        assert info["dirty"] == 0

    def test_ignores_fetch_log_lines(self):
        """fetch 的普通日志不能被当成 KEY=VALUE。"""
        text = "From github.com:tianbot/tianracer\n   abc..def  main -> origin/main\n"
        info = parse_sync_probe(text + _stdout(), 0)
        assert info["fetch_rc"] == 0
        assert info["behind"] == 7

    def test_missing_rc_is_none_not_zero(self):
        """没有 FETCH_RC 时必须是 None —— 默认成 0 就等于「假装成功」。"""
        info = parse_sync_probe("BRANCH=main\n", 0)
        assert info["fetch_rc"] is None

    def test_transport_failure(self):
        """Remote.run 用 -1 表示 SSH 层失败。"""
        info = parse_sync_probe("", -1, "[远程执行失败] TimeoutError: 超时")
        assert info["transport_error"]
        line, ok = describe_repo_sync("repo", info)
        assert not ok
        assert "无法执行" in line

    def test_path_missing(self):
        info = parse_sync_probe("SYNC_STATE=path_missing\n", 3)
        assert info["path_missing"] is True
        line, ok = describe_repo_sync("repo", info)
        assert not ok
        assert "没有这个仓库目录" in line


class TestDescribeRepoSync:
    def test_success_reports_behind_count(self):
        """成功分支必须给出真正的远端差异：落后几个提交。"""
        info = parse_sync_probe(_stdout(AHEAD_BEHIND="0\t7"), 0)
        line, ok = describe_repo_sync("tianbot_core", info)
        assert ok
        assert "旧 7 个提交" in line
        assert "tianbot_core" in line
        assert "origin/feat/serial-tap-recording" in line

    def test_up_to_date(self):
        info = parse_sync_probe(_stdout(AHEAD_BEHIND="0\t0"), 0)
        line, ok = describe_repo_sync("tianbot_core", info)
        assert ok
        assert "一致" in line
        assert "旧" not in line

    def test_local_ahead_is_reported_separately(self):
        """本地领先（未推送）不能算成「落后」。"""
        info = parse_sync_probe(_stdout(AHEAD_BEHIND="3\t1"), 0)
        line, ok = describe_repo_sync("repo", info)
        assert ok
        assert "旧 1 个提交" in line
        assert "领先 3 个提交" in line

    def test_timeout_is_not_success(self):
        """rc=124（timeout）要明说超时，且绝不出现「已更新远端引用」。"""
        info = parse_sync_probe(_stdout(FETCH_RC="124"), 0)
        line, ok = describe_repo_sync("repo", info)
        assert not ok
        assert "超时" in line
        assert "已更新远端引用" not in line

    def test_auth_failure_is_not_success(self):
        """认证失败（rc=128）不能显示「已更新远端引用」。"""
        text = "fatal: Authentication failed for 'https://github.com/...'\n"
        info = parse_sync_probe(text + _stdout(FETCH_RC="128"), 0)
        line, ok = describe_repo_sync("repo", info)
        assert not ok
        assert "fetch 失败" in line
        assert "rc=128" in line
        assert "已更新远端引用" not in line

    def test_no_upstream_does_not_pretend_success(self):
        """取不到 upstream 就说「无上游分支」，不能假装知道差距。"""
        info = parse_sync_probe(
            _stdout(UPSTREAM="", AHEAD_BEHIND=None), 0)
        line, ok = describe_repo_sync("repo", info)
        assert not ok
        assert "无上游分支" in line
        assert "已更新远端引用" not in line

    def test_unknown_rc_is_not_success(self):
        info = parse_sync_probe("BRANCH=main\n", 0)
        line, ok = describe_repo_sync("repo", info)
        assert not ok
        assert "无法解析" in line


# --------------------------------------------------------------------------
# 真 bash 验证：上面都是对字符串的断言，这里实际跑一遍脚本
# --------------------------------------------------------------------------

def _bash() -> str:
    """找一个能用的 bash。Windows 上用 Git for Windows 自带的那份。"""
    found = shutil.which("bash")
    if found:
        return found
    for candidate in (r"D:\Git\bin\bash.exe", r"C:\Program Files\Git\bin\bash.exe"):
        if Path(candidate).is_file():
            return candidate
    return ""


BASH = _bash()
needs_bash = pytest.mark.skipif(not BASH, reason="本机没有 bash，跳过脚本实测")


def _msys_path(path: Path) -> str:
    """Windows 路径 → Git Bash 认得的 /c/... 形式。

    `Path.as_posix()` 给出的是 `C:/Users/...`，bash 在 PATH 里
    找不到它，替身命令会静默回退到真命令。
    """
    posix = path.as_posix()
    if len(posix) > 1 and posix[1] == ":":
        return "/" + posix[0].lower() + posix[2:]
    return posix


def _run_probe(workspace: Path, branch: str = "",
              path_prefix: Path | None = None) -> dict:
    """在 bash 里跑 build_sync_probe，返回解析后的结果。

    两个都和 Git Bash 的启动方式有关：

    1. 用非登录 shell（不带 `-l`）：登录 shell 会 source /etc/profile
       并重置 PATH。
    2. 替身目录通过命令里的 `export PATH=<dir>:$PATH` 注入，不改环境变量 ——
       Git Bash 启动时用 Windows 的 `Path` 重建 PATH，传给子进程的
       `PATH` / `Path` 都可能被它覆盖掉，替身的 `timeout` 就永远跑不到。
    """
    script_path = workspace.parent / "probe.sh"
    script_path.write_text(
        build_sync_probe(_msys_path(workspace), branch),
        encoding="utf-8", newline="\n",
    )
    env = dict(os.environ)
    for key in ("GIT_AUTHOR_NAME", "GIT_AUTHOR_EMAIL",
                "GIT_COMMITTER_NAME", "GIT_COMMITTER_EMAIL"):
        env.setdefault(key, "t" if key.endswith("NAME") else "t@t")
    target = _msys_path(script_path)
    if path_prefix is not None:
        prefix = _msys_path(path_prefix)
        command = f'export PATH="{prefix}:$PATH"; exec bash "{target}"'
    else:
        command = f'exec bash "{target}"'
    proc = subprocess.run(
        [BASH, "-c", command],
        capture_output=True, text=True, env=env, timeout=180,
    )
    return parse_sync_probe(proc.stdout, proc.returncode, proc.stderr)


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=cwd, check=True,
                   capture_output=True, text=True)


@pytest.fixture
def synced_repos(tmp_path):
    """造一个「车上仓库落后远端 2 个提交」的最小现场。"""
    remote = tmp_path / "remote.git"
    _git(tmp_path, "init", "-q", "--bare", str(remote))
    work = tmp_path / "work"
    _git(tmp_path, "clone", "-q", str(remote), str(work))
    (work / "a.txt").write_text("a\n", encoding="utf-8")
    _git(work, "add", "-A")
    _git(work, "commit", "-qm", "one")
    _git(work, "push", "-q", "-u", "origin", "HEAD")

    other = tmp_path / "other"
    _git(tmp_path, "clone", "-q", str(remote), str(other))
    for msg in ("two", "three"):
        with (other / "a.txt").open("a", encoding="utf-8") as fh:
            fh.write(msg + "\n")
        _git(other, "commit", "-qam", msg)
        _git(other, "push", "-q")
    return work, remote


@needs_bash
class TestRealBash:
    """真跑脚本：以上所有关于退出码的推断都要在 shell 里成立。"""

    def test_success_reports_two_behind(self, synced_repos):
        work, _ = synced_repos
        info = _run_probe(work)
        assert info["fetch_rc"] == 0
        assert info["behind"] == 2, info
        line, ok = describe_repo_sync("repo", info)
        assert ok
        assert "旧 2 个提交" in line

    def test_unreachable_remote_gives_nonzero_rc(self, synced_repos, tmp_path):
        """远端不可达时必须拿到非零 rc —— 这正是被 tail 掩盖掉的那个。"""
        work, _ = synced_repos
        _git(work, "remote", "set-url", "origin", str(tmp_path / "nope.git"))
        info = _run_probe(work)
        assert info["fetch_rc"] not in (0, None), info
        line, ok = describe_repo_sync("repo", info)
        assert not ok
        assert "已更新远端引用" not in line

    def test_timeout_exit_124(self, synced_repos, tmp_path):
        """用一个只会返回 124 的假 timeout，验证超时分支。"""
        work, _ = synced_repos
        fake = tmp_path / "fakebin"
        fake.mkdir()
        stub = fake / "timeout"
        stub.write_text("#!/bin/sh\nexit 124\n", encoding="utf-8",
                        newline="\n")
        stub.chmod(0o755)

        info = _run_probe(work, path_prefix=fake)
        assert info["fetch_rc"] == 124, info
        line, ok = describe_repo_sync("repo", info)
        assert not ok
        assert "超时" in line
        assert "已更新远端引用" not in line

    def test_missing_repo_path(self, tmp_path):
        info = _run_probe(tmp_path / "absent")
        line, ok = describe_repo_sync("repo", info)
        assert not ok
        assert "没有这个仓库目录" in line
