"""主流程编排。

这一层负责的是「顺序、依赖、安全、清理」，具体测量放在 checks/ 里。

三条硬性保证：
1. 无论怎么退出（正常 / 异常 / Ctrl-C），一定要停掉本程序启动的 roslaunch。
2. 任何会让车动起来的检测，都必须经过用户显式授权（motion_armed），
   否则一项都不发。
3. 并发运行会互相 pkill，必须用锁文件拦住。

关于电压：第 16 项电压是**独立检测项**，不再作为运动测试的前置条件。
它的实测值仍会写进报告（report.voltage_v），低电压仍判 FAIL、仍是阻断交付项，
但不会阻止第 20 项执行（2026-11-26 用户决定）。
"""

from __future__ import annotations

import json
import os
import time
import traceback
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from . import __version__ as _pkg_version
from . import profile as product_profile
from . import remote as ros_remote
from .paths import lock_file_path, make_record_dir, resource_path
from .ssh import Remote, SSHError, shquote
from .verdict import CheckResult, Report, Status


# ---------------------------------------------------------------------------
# 并发锁
# ---------------------------------------------------------------------------

class AlreadyRunning(RuntimeError):
    pass


class InstanceLock:
    """防止两个窗口同时操作同一台车。

    没有这层保护，两个实例会互相 pkill roslaunch，
    表现为「明明启动了却立刻消失」，极难排查。

    陈旧判定用**心跳时间**而不是探测进程是否存在。
    原因：Windows 上 `os.kill(pid, 0)` 不是标准意义上的「探活」，
    CPython 会把它当 CTRL_C_EVENT 走 GenerateConsoleCtrlEvent，
    对非控制台进程组会失败抛 OSError → 误判为已死，锁形同虚设（审查发现）。
    """

    def __init__(self, path: Optional[Path] = None, stale_seconds: int = 600):
        self.path = path or lock_file_path()
        self.stale_seconds = stale_seconds
        self.acquired = False

    def __enter__(self) -> "InstanceLock":
        if self.path.exists():
            try:
                info = json.loads(self.path.read_text(encoding="utf-8"))
                age = time.time() - float(info.get("updated", 0))
                pid = info.get("pid", "?")
            except (ValueError, OSError, json.JSONDecodeError):
                age, pid = self.stale_seconds + 1, "?"
            if age < self.stale_seconds:
                raise AlreadyRunning(
                    f"另一个测试进程正在运行（PID {pid}，"
                    f"{age:.0f} 秒前还有活动）。\n"
                    f"如果确认没有，删除 {self.path} 后重试。"
                )
        self._write_heartbeat()
        self.acquired = True
        return self

    def _write_heartbeat(self) -> None:
        self.path.write_text(
            json.dumps({"pid": os.getpid(), "updated": time.time()}),
            encoding="utf-8",
        )

    def heartbeat(self) -> None:
        """每个检测项开始时调用，刷新活动时间。"""
        if not self.acquired:
            return
        try:
            self._write_heartbeat()
        except OSError:
            pass

    def __exit__(self, *_exc) -> None:
        if self.acquired:
            try:
                self.path.unlink()
            except OSError:
                pass


def _pid_alive(pid: int) -> bool:
    """**未被使用**。仅作启发式参考保留，不参与任何判定。

    为什么不删：历史版本用它做并发锁的陈旧判断；在 Windows 上
    `os.kill(pid, 0)` 不是探活（会走 GenerateConsoleCtrlEvent），
    所以改用 `InstanceLock` 的心跳时间。此函数已无调用点，
    保留只为让看过旧版本的人能对上号。
    """
    if pid <= 0:
        return False
    if os.name == "nt":
        return True  # 不对 Windows 进程做任何探测，交给心跳超时判断
    try:
        os.kill(pid, 0)
    except (OSError, ProcessLookupError):
        return False
    return True


# ---------------------------------------------------------------------------
# 检测上下文
# ---------------------------------------------------------------------------

@dataclass
class Context:
    """传给每个 check 的东西。"""

    remote: Remote
    baseline: Dict
    # 产品配置档。话题名、工作空间、检测项清单都从这里取，
    # 代码里不再出现任何具体产品名。
    profile: "product_profile.Profile" = None
    # 用户输入的连接地址（TianbotOffice-5G 下看到的车 IP）。
    # 报告的「本机地址」用它，不再拿 hostname -I 的全部网卡凑数。
    host: str = ""
    answers: Dict[str, str] = field(default_factory=dict)
    # bringup 是否由本程序启动；False 表示用户已经自己起好了
    owns_bringup: bool = True
    # 本轮会话 token（auto 模式专用，由 runner 每轮生成）。
    # 串口采集目录靠它区分「本轮」与「别人的/上一轮的」：
    # 只允许清 <log_dir>/session-<本 token>，父目录与 attach 模式一律不碰。
    session_token: str = ""
    # 电压实测值。仅供报告展示与运动项注明背景（"本次电压 X V"），
    # **不再作为运动测试的开关**（2026-11-26 用户决定：电压是独立检测项）。
    voltage_v: Optional[float] = None
    # 运动测试等级：none / bench（仅架空）/ full（架空+落地）
    motion_level: str = "none"
    # 用户是否已允许车辆微动（未确认则一项都不发）
    motion_armed: bool = False
    # sudo 密码。目前只有第 3 项（RustDesk 自动修复）用到：
    # 显示服务器没起来时，需要 `systemctl start lightdm`。
    # 注意它与 SSH 密码可能不同（车上 SSH 是 sunrise，sudo 是 ros）。
    sudo_password: str = "ros"
    # 落地段转向互校是否真的做成功（左右两圈都过）。
    # 由 checks/motion.py 写入，供 IMU / 里程计两项回填状态用。
    spin_verified: bool = False
    # 落地段是否执行过（用于区分「没做」和「做了但没通过」）
    ground_attempted: bool = False
    # 架空段结束后调用，返回值决定是否继续落地段。None 表示不询问。
    # 架空段结束后调用：True=继续落地，False=用户选 No，None=超时未回应
    pause_for_ground: Optional[Callable[[], Optional[bool]]] = None
    log: List[str] = field(default_factory=list)
    # GUI 用：进度回调。say() 每调一次就通知界面，
    # 让日志能实时滚动，而不是等整轮跑完才一次性输出。
    on_output: Optional[Callable[[str], None]] = None
    # GUI 用：单项检测开始/结束的结构化回调，
    # 比解析 say() 的文本可靠——界面靠它更新每个卡片的状态。
    on_check_start: Optional[Callable[[int, str], None]] = None
    on_check_done: Optional[Callable[[object], None]] = None
    # GUI 用：用户点击停止时置位，检测项之间检查，优雅中止
    cancel_requested: bool = False

    def say(self, text: str) -> None:
        """进度输出。同时进内存日志，便于事后查。"""
        print(text, flush=True)
        self.log.append(text)
        if self.on_output is not None:
            try:
                self.on_output(text)
            except Exception:
                # 界面回调出错不能影响测试本身
                pass


# ---------------------------------------------------------------------------
# 检测项清单
# ---------------------------------------------------------------------------
# 19 项不再写死在这里，改为由产品配置档提供：
#
#     products/<产品>/profile.yaml   →  checks.items
#
# 每项的格式仍是 (编号, 标题, 模块名, 函数名, 是否致命, 阶段)，
# 由 core.profile.CheckSpec.as_registry_tuple() 生成。
#
# **顺序即执行顺序**，profile 加载时会校验 static → runtime → motion
# 不回头的约束。


def default_registry() -> List[tuple]:
    """默认产品的检测项清单。

    仅为向后兼容保留：老代码/测试直接 `from core.runner import REGISTRY`。
    新代码应当用 `Runner.profile.registry()` —— 那才支持多产品。
    """
    return product_profile.load().registry()


class Runner:
    def __init__(self, host: str, user: str, password: str,
                 answers: Optional[Dict[str, str]] = None,
                 mode: str = "auto", motion: str = "none",
                 sudo_password: str = "ros",
                 profile_id: Optional[str] = None,
                 tool_name: str = "tb-verify",
                 pause_for_ground=None,
                 on_output=None, on_check_start=None, on_check_done=None):
        """
        mode:   auto = 程序自己起停 bringup（默认）
                attach = 车已经跑着，只做检查
        motion: none   = 完全不做运动测试
                bench  = 只做架空段
                full   = 架空段 + 落地段
        profile_id: 产品 id（products/<id>/）。None = 用默认产品。
        """
        self.host = host
        self.user = user
        self._password = password
        # sudo 密码与 SSH 密码可能不同，单独存（第 3 项自动修复要用）
        self.sudo_password = sudo_password
        self.answers = answers or {}
        self.mode = mode
        self.motion = motion
        # 产品配置档。_run_inner 里加载成功后会填进来；
        # 加载失败时保持 None，request_cancel 等路径要能容忍。
        self.profile_id = profile_id
        self.tool_name = tool_name
        self.profile: Optional["product_profile.Profile"] = None
        self.pause_for_ground = pause_for_ground
        # GUI 回调：实时日志与单项状态
        self.on_output = on_output
        self.on_check_start = on_check_start
        self.on_check_done = on_check_done
        self.report = Report(
            host=host, user=user,
            started_at=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        )
        self.report.answers = dict(self.answers)
        self.record_dir: Optional[Path] = None
        self._remote: Optional[Remote] = None
        self._ctx: Optional[Context] = None
        self._lock: Optional[InstanceLock] = None
        # 取消链三态（cancel_requested / stop_sent / stop_confirmed）。
        # 由 request_cancel() 写入，供界面与报告如实展示「停车到哪一步了」。
        self.cancel_state: Dict[str, Any] = {}

    # -- 主流程 -----------------------------------------------------------

    def run(self) -> Report:
        # 建目录可能失败：exe 放在 C:\Program Files 或只读介质时抛 PermissionError。
        # 这一步原来在 try 之外，异常会一路冒到界面，导致一份报告都不生成（审查指出）。
        try:
            self.record_dir = make_record_dir(self.host)
        except Exception as exc:
            self.report.aborted_reason = (
                f"无法创建报告目录：{type(exc).__name__}: {exc}。"
                f"请把程序放到可写目录（如桌面）后重试。"
            )
            return self.report
        try:
            with InstanceLock() as lock:
                self._lock = lock
                self._run_inner()
        except AlreadyRunning as exc:
            self.report.aborted_reason = str(exc)
            print(f"\n❌ {exc}", flush=True)
        except SystemExit:
            # 用户 Ctrl-C 等场景：照样要留下记录
            self.report.aborted_reason = self.report.aborted_reason or "用户中断"
            raise
        except BaseException as exc:
            # 兵库捕获：任何未预期异常都不能让程序“默默消失”
            # 之前只捕 AlreadyRunning，其他异常让 finally 执行完后继续向上抛，
            # 结果就是报告目录建了但里面空无一物（有目录无报告，会被误当成已测完）。
            detail = str(exc) or repr(exc)
            self.report.aborted_reason = (
                self.report.aborted_reason
                or f"程序异常：{type(exc).__name__} — {detail}"
            )
            print(f"\n❌ {self.report.aborted_reason}", flush=True)
            traceback.print_exc()
        finally:
            self._lock = None
            # _finalize 自己也可能出错（磁盘满、权限、编码），
            # 不能让它把主流程的异常盖掉，也不能让报告静默丢失。
            try:
                self._finalize()
            except Exception as exc:
                print(f"\n⚠ 写原始记录失败：{type(exc).__name__}: {exc}", flush=True)
        return self.report

    def _run_inner(self) -> None:
        try:
            profile = product_profile.load(self.profile_id)
        except product_profile.ProfileError as exc:
            # 配置读不到时也要给出可读错误并生成报告，
            # 不能只抛一个 KeyError 就没了（审查发现）
            # 这里 profile 还没加载成功，查不到 spec —— 只能用字面量 1。
            # 它是「入口错误」不是真实检测项，profile 挂了就无从谈编号。
            # 测试 TestNoHardcodedNumbers 对 title="加载产品配置" 豁免。
            self.report.add(CheckResult(
                number=1, title="加载产品配置", status=Status.FAIL,
                summary=f"产品配置有问题：{exc}", fatal=True,
            ))
            self.report.aborted_reason = "配置加载失败"
            print(f"\n❌ 配置加载失败：{exc}", flush=True)
            return

        self.profile = profile
        baseline = profile.baseline
        # 报告头部要标明这次用的是哪套配置
        self.report.product = profile.name
        self.report.product_id = profile.id
        self.report.product_revision = profile.revision
        self.report.tool_name = self.tool_name
        self.report.tool_version = _pkg_version

        try:
            self._remote = Remote(self.host, self.user, self._password)
            self._remote.connect()
        except SSHError as exc:
            net_spec = self._spec_of("network")
            result = CheckResult(
                number=net_spec.number if net_spec else 1,
                title=net_spec.title if net_spec else "网络连通性",
                status=Status.FAIL,
                summary=str(exc), fatal=True,
            )
            self.report.add(result)
            self.report.aborted_reason = "无法建立 SSH 连接"
            # 此时 Context 还没建，回调不可用，直接通知界面，
            # 否则第 1 项会一直显示「等待中」（实测发现）
            if self.on_check_done is not None:
                try:
                    self.on_check_done(result)
                except Exception:
                    pass
            return

        ctx = Context(remote=self._remote, baseline=baseline, profile=profile,
                      host=self.host,
                      answers=self.answers, owns_bringup=(self.mode == "auto"),
                      # 每轮一个独占 token：串口采集目录是 <log_dir>/session-<token>，
                      # 只清理这个目录，父目录永远不删（PR5 审查 P0-1）。
                      # attach 模式不给 token —— 目录归用户，本轮只读。
                      session_token=(uuid.uuid4().hex[:12]
                                     if self.mode == "auto" else ""),
                      motion_level=self.motion,
                      motion_armed=bool(self.answers.get("motion_armed")),
                      sudo_password=self.sudo_password,
                      pause_for_ground=self.pause_for_ground,
                      on_output=self.on_output,
                      on_check_start=self.on_check_start,
                      on_check_done=self.on_check_done)
        self._ctx = ctx

        try:
            if self.mode == "auto":
                ctx.say("清理残留 ROS 进程…")
                ros_remote.kill_all(self._remote, profile, wait=3)

            # 无条件清掉上次运行残留的电压文件（不只 auto）。
            # 否则本次可能读到旧值，导致低电压车被当成合格并放行运动测试
            # （Round 3 审查发现）。
            ctx.remote.run(f"rm -f {shquote(ros_remote.VOLTAGE_TAP_PATH)}",
                           record=False)

            # 同理处理串口桥接的日志（第 12 项）。
            # 不清的话，只要现场手工跑过一次 tap_probe，之后每次检测
            # 第 12 项都会把那份旧数据当成本次结果判 PASS
            # —— 报告会写「链路正常」并附上一排陈旧电压值。
            # 这是 Round 10 审查发现的伪验证，比单纯 SKIP 更危险。
            #
            # 但不能像以前那样 `rm -rf <log_dir>`（PR5 审查 P0-1）：
            #   · log_dir 来自 profile，写错一个字就能删掉别的东西；
            #   · attach 模式下那目录属于**用户自己起的进程**，删掉后
            #     运行中的录音进程会继续往已解除链接的 fd 写，本轮证据读不出来。
            # 所以改成本轮独占子目录 <log_dir>/session-<token>，只清这一份。
            tap_cfg = getattr(getattr(profile, "ros", None), "tap", None)
            if tap_cfg is not None:
                if ctx.owns_bringup:
                    # 先绑定 token：车端补丁按它写，第 12 项按同一个值读。
                    tap_cfg.session_token = ctx.session_token
                    # 归属校验：拿不到路径就**不删**（宁可留垃圾，不可误删）。
                    session_dir = tap_cfg.verified_session_dir(ctx.session_token)
                    if session_dir:
                        # 路径来自 profile，未禁空格，所以照样要引号。
                        ctx.remote.run(
                            f"rm -rf {shquote(session_dir)}", record=False)
                    else:
                        ctx.say(
                            "   ⚠ 串口采集目录的会话归属校验未通过，"
                            "本轮不清旧数据（宁可留垃圾，不可误删）")
                else:
                    # attach 模式：目录归用户，一行 rm 都不能发。
                    # 不设 token，第 12 项退回读 log_dir；读不到就明确报证据不可用。
                    ctx.say("   attach 模式：不清串口采集目录（目录属于用户自己的进程）")

            self._run_static_phase(ctx)
            if self._should_abort():
                return
            self._run_runtime_phase(ctx)
            if self._should_abort():
                return
            self._run_motion_phase(ctx)
        except KeyboardInterrupt:
            self.report.aborted_reason = "用户中断（Ctrl-C）"
            ctx.say("\n⚠ 收到中断信号，正在清理…")
        except Exception as exc:  # 兜底：任何未预期异常都要留痕
            # 有些异常（如 paramiko.PipeTimeout）的 str() 是空串，
            # 只写 exc 会让报告出现「程序异常：」后面什么都没有。
            detail = str(exc) or repr(exc)
            name = type(exc).__name__
            self.report.aborted_reason = f"程序异常：{name} — {detail}"
            ctx.say(f"\n❌ 程序异常：{name} — {detail}")
            traceback.print_exc()
        finally:
            if self.mode == "auto":
                ctx.say("停止 roslaunch…")
                try:
                    ros_remote.stop_launch(self._remote, profile)
                except Exception as exc:
                    ctx.say(f"⚠ 停止 roslaunch 时出错（可能需要手动清理）：{exc}")

            # 回填「架空段测了一半」的项（IMU / 里程计）。
            # 放在 finally 里：若运动阶段抛异常或 Ctrl-C，这些项不能停在
            # 「航向精度待落地互校」—— 那样读起来像「还差一步就能过」，
            # 实际是根本没验证。结论不受影响（已 aborted_reason），
            # 但报告措辞必须准确。
            try:
                self._resolve_ground_dependents(ctx)
            except Exception:
                pass

            # 收尾清 tap 文件。必须放在 close() **之前**——
            # _finalize() 由 run() 的 finally 在本函数返回后才调用，
            # 那时连接已关闭，里面的 run() 会直接 raise 并被吞掉，
            # 等于写了个永不执行的清理（Round 4 审查发现）。
            try:
                self._remote.run(
                    f"rm -f {shquote(ros_remote.VOLTAGE_TAP_PATH)}", record=False
                )
            except Exception:
                pass

            # 使用痕迹清理。必须插在这里：
            #   - roslaunch 已停——否则清掉的日志马上又被写回来
            #   - 连接还没断——close() 之后任何 run() 都会被默默吐掉
            self._cleanup_traces(ctx)

            self._remote.close()

    def _spec_of(self, module: str):
        """按 module 名查检测项定义（number/title）。

        为什么不用字面量编号：2026-11-13 重编号（ADR-0009）时，
        代码里散落的 `number=19` / `number == 19` 没跟着改，
        导致「使用痕迹」的清理结果写进了**里程计**、
        bringup 失败记录被标成「第 8 项 IMU」而 8 是雷达以太网。
        编号只能有一个来源：profile.yaml。
        """
        if self.profile is None:
            return None
        return next((s for s in self.profile.checks if s.module == module), None)

    def _cleanup_traces(self, ctx: Context) -> None:
        """测试结束后按配置清理车上使用痕迹，并把结果写回「使用痕迹」项。

        默认 **不清理**（`traces.auto_cleanup: false`）。
        原因：清理会删 `$HOME` 下的持久文件，属于「修改车辆状态」，
        不能在用户不知情时作为测试的副作用发生。
        需要清时用界面「清理使用记录」按钮显式执行。

        即使开启 auto_cleanup，也会保留 .bash_history
        （`keep_bash_history: true`）—— 命令历史是排查证据，不是痕迹。
        """
        spec = self._spec_of("traces")
        result = None
        if spec is not None:
            result = next((r for r in self.report.results
                           if r.number == spec.number), None)
        traces_cfg = ctx.baseline.get("traces", {})

        if not traces_cfg.get("auto_cleanup", False):
            # 不清理时也要在报告里说清楚，避免读者以为车被清过
            if result is not None and "不会自动清理" not in result.summary:
                result.summary += "；本次未清理车上痕迹"
            return

        if self.report.aborted_reason:
            if result is not None:
                result.summary += "；本次未完整执行，保留痕迹供排查"
            return

        keep_hist = bool(traces_cfg.get("keep_bash_history", True))
        ctx.say("清理使用痕迹…")
        try:
            module = __import__("checks.traces", fromlist=["cleanup"])
            data = module.cleanup(ctx, keep_bash_history=keep_hist)
        except Exception as exc:
            data = {"error": f"{type(exc).__name__}: {exc}"}

        if data.get("error"):
            ctx.say(f"       ⚠ 痕迹清理失败：{data['error']}")
            if result is not None:
                result.status = Status.WARN
                result.summary = f"使用痕迹清理失败：{data['error']}"
            self._write_cleanup_log({"error": data["error"]})
            return

        if result is None and spec is not None:
            result = CheckResult(number=spec.number, title=spec.title,
                                 status=Status.PASS)
            self.report.add(result)

        logs_before = data.get("logs_before_mb")
        logs_after = data.get("logs_after_mb")
        dirs_after = data.get("logs_after_dirs")
        hist_before = data.get("hist_before")
        hist_after = data.get("hist_after")
        vim_after = data.get("vim_after")

        # du -sm 对空目录也返回 1 MB（4K 块向上取整），所以体积只用于展示，
        # 是否清干净看条目数。
        result.add("清理后 ROS 日志",
                   (f"{dirs_after} 个条目 / {logs_after} MB"
                    if dirs_after is not None and logs_after is not None
                    else "读取失败"),
                   expected="0 个条目")
        result.add("清理后 bash_history",
                   hist_after if hist_after is not None else "读取失败", "行",
                   note="已保留（keep_bash_history）" if keep_hist else "已清空")
        result.add("清理后 .viminfo",
                   "不存在" if vim_after == 0 else "仍存在")

        # 清干净的判据：日志清空 + viminfo 删除 + 历史按策略处理
        clean_ok = (dirs_after == 0 and vim_after == 0
                    and (keep_hist or hist_after == 0))
        result.status = Status.PASS if clean_ok else Status.WARN
        result.summary = (
            f"测试结束后已清理：ROS 日志 {logs_before} MB → {logs_after} MB"
            f"（{dirs_after} 个条目），"
            + (f"bash_history 保留 {hist_after} 行"
               if keep_hist else
               f"bash_history {hist_before} → {hist_after} 行")
            + ("，.viminfo 已删除" if vim_after == 0 else "，.viminfo 仍在")
        )
        if not clean_ok:
            result.summary += "（部分痕迹未清干净，交付前请手工确认）"
        ctx.say(f"       {result.status.marker} {result.summary}")

        # 报告开头声明：本次删了车上的哪些东西
        removed = ["ROS 日志"]
        if vim_after == 0:
            removed.append(".viminfo")
        if not keep_hist:
            removed.append(".bash_history")
        self.report.cleanup_declaration = (
            "本次测试已清理车辆使用痕迹：" + "、".join(removed)
            + ("（命令历史已保留）" if keep_hist else "")
            + "。如需完整现场记录，请在下次测试时关闭 traces.auto_cleanup。"
        )

        self._write_cleanup_log(data)

    def _write_cleanup_log(self, data: dict) -> None:
        """在报告目录留一份 cleanup.log，方便事后追溯清理动作。"""
        if self.record_dir is None:
            return
        try:
            stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            lines = [f"# 清理记录 {stamp}", ""]
            for key in ("error", "kept_history", "logs_before_mb", "logs_before_dirs",
                        "logs_after_mb", "logs_after_dirs", "hist_before",
                        "hist_after", "vim_after"):
                if key in data:
                    lines.append(f"{key} = {data[key]}")
            (self.record_dir / "cleanup.log").write_text(
                "\n".join(lines) + "\n", encoding="utf-8"
            )
        except Exception:
            pass

    def _should_abort(self) -> bool:
        """致命项失败或用户请求停止时，不再继续。"""
        if self._ctx is not None and getattr(self._ctx, "cancel_requested", False):
            # 不要覆盖取消链已经写进去的停车结论（如「零速命令失败」）。
            # 这里无脑赋值会把「停车未确认」抹成一句「用户手动停止」。
            if not self.report.aborted_reason:
                self.report.aborted_reason = "用户手动停止"
            return True
        for result in self.report.results:
            if result.status is Status.FAIL and result.fatal:
                self.report.aborted_reason = f"致命项失败：{result.title}"
                return True
        return False

    def request_cancel(self) -> tuple:
        """供外部（GUI）请求停止。

        做两件事：
        1. 置取消标志 → 检测项之间、运动段之间不再继续
        2. **立即发零速** → 车马上停，不用等当前段跑完

        返回 (cancel_requested, stop_ok) 供界面展示（两元素元组，界面按此解包）。

        三态区分（PR5 审查 P1-7），逐项如实写入 `self.cancel_state` 与报告：
          cancel_requested  用户点了停止
          stop_sent         中止文件已发出 + 零速命令退出码为 0
          stop_confirmed    stop_sent 且底盘确有反馈（odom 仍在发）

        `stop_ok` 就是 `stop_confirmed`。旧版只要 SSH **连上**就写 True：
        abort 文件与零速命令双双失败时仍报「零速已发送」，界面因此不提示接管。
        """
        if self._ctx is None:
            return (False, False)
        self._ctx.cancel_requested = True

        # 只有在自动模式下（ROS 由本程序管理）才由这里发停车；
        # 否则用户自己管车，不该被我们插入一条指令。
        state = self._send_stop()
        state["cancel_requested"] = True
        self.cancel_state = state
        try:
            self._ctx.cancel_stop_state = state
        except Exception:
            pass

        if not state["stop_confirmed"]:
            note = f"停车未确认：{state['detail']}"
            existing = self.report.aborted_reason
            if not existing:
                self.report.aborted_reason = "用户手动停止；" + note
            elif note not in existing:
                self.report.aborted_reason = existing + "；" + note
        return (True, bool(state["stop_confirmed"]))

    def _send_stop(self) -> dict:
        """发停车并把三步结果如实记账（不猜、不默认 True）。

        abort_file_ok / pub_ok / feedback_ok 各看**实际退出码**：
        `Remote.run()` 超时或断线返回 exit_code=-1，不抛异常，
        旧代码不看 exit_code 就写 stop_ok=True，正是「取消链骗人」的根源。
        """
        from .ssh import Remote

        cmd_topic = (self.profile.ros.topic("cmd")
                     if self.profile else "/tianracer/ackermann_cmd")
        odom_topic = (self.profile.ros.topic("odom")
                      if self.profile else "/tianracer/odom")
        # 本轮独有的中止文件；没有 token 就不发 —— 宁可只发零速，
        # 也不用会误伤下一轮的固定路径 /tmp/tt_spin_abort。
        token = str(getattr(self._ctx, "spin_abort_token", "") or "").strip()
        abort_file = f"/tmp/tt_spin_abort_{token}" if token else ""

        state = {
            "cancel_requested": False,
            "stop_sent": False,
            "stop_confirmed": False,
            "abort_file": abort_file,
            "abort_file_ok": False,
            "zero_speed_attempts": 0,
            "zero_speed_ok": 0,
            "feedback_ok": False,
            "failed_at": "",
            "detail": "",
        }

        try:
            quick = Remote(self.host, self.user, self._password, timeout=6)
            quick.connect()
        except Exception as exc:
            state["failed_at"] = "connect"
            state["detail"] = f"SSH 连接失败（{type(exc).__name__}），零速未发出"
            return state

        try:
            # 先通知探针自己停：转圈探针 20 Hz 发指令，
            # 直接发零速会被它覆盖，车停不下来。
            if abort_file:
                res = quick.run(f"touch {abort_file}", timeout=8, record=False)
                state["abort_file_ok"] = getattr(res, "exit_code", -1) == 0
            else:
                state["detail"] = "本轮无转圈取消令牌，未发中止文件（仅发零速）"

            for _ in range(2):
                state["zero_speed_attempts"] += 1
                res = quick.run(
                    ros_remote.ros(
                        f"timeout 3 rostopic pub -1 {cmd_topic} "
                        "ackermann_msgs/AckermannDrive "
                        "'{speed: 0.0, steering_angle: 0.0}'",
                        self.profile,
                    ),
                    timeout=12, record=False,
                )
                if getattr(res, "exit_code", -1) == 0:
                    state["zero_speed_ok"] += 1

            # 底盘反馈：odom 还在发说明底盘节点活着、刚收到的零速有人收。
            # 连不上/没消息时 exit_code 非 0，这里不会假装确认。
            res = quick.run(
                ros_remote.ros(f"timeout 3 rostopic echo -n 1 {odom_topic}",
                               self.profile),
                timeout=12, record=False,
            )
            out = (getattr(res, "stdout", "") or "").strip()
            state["feedback_ok"] = (getattr(res, "exit_code", -1) == 0
                                    and bool(out))
        except Exception as exc:
            state["failed_at"] = state["failed_at"] or "exception"
            state["detail"] = state["detail"] or (
                f"发送停车命令出错：{type(exc).__name__}: {exc}")
        finally:
            try:
                quick.close()
            except Exception:
                pass

        # 三态定调：每一步都看实际结果，任何一步失败都点名。
        state["stop_sent"] = (state["zero_speed_ok"] > 0
                              and (state["abort_file_ok"] or not abort_file))
        state["stop_confirmed"] = state["stop_sent"] and state["feedback_ok"]
        if not state["stop_confirmed"]:
            reasons = []
            if abort_file and not state["abort_file_ok"]:
                reasons.append("中止文件发送失败")
            if state["zero_speed_ok"] == 0:
                reasons.append("零速命令全部失败")
            if state["stop_sent"] and not state["feedback_ok"]:
                reasons.append("底盘无反馈，无法确认已停")
            state["failed_at"] = state["failed_at"] or "verify"
            extra = "、".join(reasons) or state["detail"]
            state["detail"] = (state["detail"] + "；" + extra).strip("；") \
                if state["detail"] else extra
        return state

    # -- 三个阶段 ---------------------------------------------------------

    def _run_static_phase(self, ctx: Context) -> None:
        ctx.say("\n【阶段 1/3】静态检查（不需要启动 ROS）")
        for entry in self.profile.registry():
            if entry[5] != "static":
                continue
            self._execute(ctx, entry)

    def _run_runtime_phase(self, ctx: Context) -> None:
        # 局部别名：本函数里大量调用 core.remote 的函数，它们都要 profile。
        # 写成 self.profile 每处都加前缀太长；用局部变量更清楚，
        # 也避免再出现「漏加 self. 变成未定义变量」这类错。
        profile = self.profile
        entries = [e for e in self.profile.registry() if e[5] == "runtime"]
        if not entries:
            return

        if self.mode == "auto":
            ctx.say("\n【阶段 2/3】启动整车 bringup")

            # 启动前先确认系统时钟已同步。
            # RDK X5 无 RTC 电池，开机从 2000-01-01 开始；若 roslaunch
            # 在 2000 年的时间下起了 rosmaster，而 NTP 随后把时间跳 26 年，
            # rosmaster 会失联、roslaunch 报 could not contact master。
            # 实测现象：「有线模式失败、无线模式成功」，看起来像网络问题。
            # 详见 core/remote.py:ensure_clock_ready 的 docstring。
            def _clock_wait(info):
                # R21-3：等待期间给反馈，否则界面空屏像卡死
                # R23-1：has_net 是三态，读不到时说「网络未知」，不猜。
                net = info.get("has_net")
                net_text = ("，车有网络" if net is True else
                            "，车无网络" if net is False else "，网络未知")
                ctx.say(f"      仍在等系统时钟（epoch={info['epoch']}，"
                        f"已等 {info['waited_sec']}s{net_text}）…")

            clock = ros_remote.ensure_clock_ready(
                ctx.remote, timeout=60, on_wait=_clock_wait)
            if clock["ok"]:
                if clock["waited_sec"] and clock["waited_sec"] >= 1.5:
                    ctx.say(f"   系统时钟已同步（等了 {clock['waited_sec']}s）")
            else:
                reason = clock.get("reason") or "等待超时"
                ctx.say(f"   ⚠ 系统时钟未同步（epoch={clock['epoch']}，"
                        f"等了 {clock['waited_sec']}s）：{reason}")
                ctx.say("      roslaunch 可能因时间跳变失败；"
                        "该状态会写进报告")

            # 确认 11311 已释放，否则新 roslaunch 起 rosmaster 会撞端口。
            # 见 core/remote.py:wait_for_port_free 的 docstring（2026-11-17 实测）。
            port_free = ros_remote.wait_for_port_free(ctx.remote, timeout=15)
            if port_free is None:
                # R21-2：读不到 ≠ 空闲。只警告，不下「被占用」的结论 ——
                # 那会误导用户去 pkill 无关进程。
                ctx.say("   ⚠ 无法确认 11311 端口状态（ss 不可用或读取失败）")
            elif port_free is False:
                ctx.say("   ⚠ 11311 仍被占用，roslaunch 可能起不来")

            # 只用 profile 里声明的包名/launch 名。
            # 之前这里残留了一次机械替换的错误调用（多传了 ctx.remote
            # 和写死的包名），异常被 start_launch 的 except 吞掉，
            # 表现为「roslaunch 完全没执行、日志文件不生成」。
            ros_remote.start_launch(ctx.remote, profile)
            # 先等 rosmaster 真的监听 11311，再抢订阅电压。
            # 直接 tap 会立即报 Unable to communicate 并退出，tap 白做（Round 3）。
            # hint 提到外层：bringup 失败时它要写进 result.detail
            hint = ""
            if ros_remote.wait_for_master(ctx.remote, profile, timeout=40):
                ros_remote.start_voltage_tap(ctx.remote, profile)
            else:
                hint = ros_remote.roslaunch_failure_hint(ctx.remote, profile)
                ctx.say("    ⚠ rosmaster 未在预期时间内就绪，跳过电压抢订阅")
                if hint:
                    ctx.say(f"      可能原因：{hint}")
            status = ros_remote.wait_for_nodes(ctx.remote, profile, timeout=60)
            if not status["ready"]:
                missing = "、".join(status["missing"])  # type: ignore[arg-type]
                imu_spec = self._spec_of("imu")
                result = CheckResult(
                    number=imu_spec.number if imu_spec else 0,
                    title=imu_spec.title if imu_spec else "IMU",
                    status=Status.FAIL, fatal=True,
                    summary=f"bringup 未能就绪，缺少节点：{missing}",
                )
                result.add("已出现的节点", len(status["nodes"]))  # type: ignore[arg-type]
                result.add("等待时长", status["waited_sec"], "s")

                # 把根因写进 detail —— 只进 ctx.say 的话，报告里只有
                # 「缺少节点」，而这是一条 fatal 结论、中止整份检测。
                # 用户事后打开 report.html 才是唯一能看到原因的地方
                # （2026-11-17 审查 R21-1）。
                detail = []
                if hint:
                    detail.append(f"可能原因：{hint}")
                    detail.append("")
                if not clock["ok"]:
                    # synchronized 三态：读不到时写「未知」，不写成「否」
                    sync = clock["synchronized"]
                    sync_text = ("是" if sync is True else
                                 "否" if sync is False else "未知")
                    detail.append(
                        f"系统时钟未同步：epoch={clock['epoch']}，"
                        f"NTPSynchronized={sync_text}，"
                        f"已等 {clock['waited_sec']}s。"
                    )
                    # R23-2：reason 也要进报告。短路时「已等 0.0s」对读者
                    # 无意义，真正要说明的是「不可能等到，直接放弃」；
                    # ctx.say 那句「该状态会写进报告」才算成立。
                    reason = clock.get("reason") or ""
                    if reason:
                        detail.append(f"原因：{reason}")
                    detail.append(
                        "RDK X5 无 RTC 电池，断电后时间从 2000-01-01 开始；"
                        "若 roslaunch 启动过程中 NTP 跳变，rosmaster 会失联。"
                    )
                    detail.append("")
                if port_free is False:
                    # R22-2：端口被占是 bringup 失败的真实前置原因之一。
                    # 只进 ctx.say 的话，报告里看不到；若此时日志为空，
                    # hint 会指向「launch 文件没加载」，方向就偏了。
                    detail.append("11311 在启动前仍被占用（等待 15s 未释放）。")
                    detail.append("")
                detail.append("排查顺序：")
                detail.append("  tail -40 /tmp/tt_launch.log")
                detail.append(
                    "  ls -t ~/.ros/log/*/roslaunch-*.log | head -1 | xargs tail -30")
                detail.append("  systemctl --failed")
                result.detail = "\n".join(detail)

                self.report.add(result)
                self.report.aborted_reason = "bringup 启动失败"
                ctx.say(f"❌ bringup 未就绪，缺少：{missing}")
                return
            ctx.say(f"✅ bringup 就绪（{len(status['nodes'])} 个节点，"  # type: ignore[arg-type]
                    f"等待 {status['waited_sec']}s）")
            # 必需节点出现 ≠ 传感器已经开始发布数据。
            # complementary_filter / ekf 等节点子进程启动后还需要几百毫秒到几秒的初始化，
            # 实车验证时曾因此把 IMU 测成「无数据」。
            ctx.say("   等待传感器稳定（5s）…")
            time.sleep(5)
            nodes_now = ros_remote.list_nodes(ctx.remote, profile)
            missing_optional = [n for n in profile.ros.nodes_optional
                                if n not in nodes_now]
            if missing_optional:
                ctx.say(f"   ⚠ 非必需节点未启动：{'、'.join(missing_optional)}")
        else:
            ctx.say("\n【阶段 2/3】检测已运行的 ROS 环境")
            # attach 模式下若 master 根本没起，每项都会等到超时（电压一项就要 90 秒），
            # 用户会以为程序卡死。这里快速失败并给出可操作的提示。
            if not ros_remote.is_master_running(ctx.remote, profile):
                imu_spec2 = self._spec_of("imu")
                result = CheckResult(
                    number=imu_spec2.number if imu_spec2 else 0,
                    title=imu_spec2.title if imu_spec2 else "IMU",
                    status=Status.FAIL, fatal=True,
                    summary="ROS master 未运行，无法进行传感器检测",
                )
                result.detail = (
                    "你选择了「检测已运行的 ROS 环境」，但 rosnode list 失败。\n"
                    "请先在车上启动：\n"
                    "  roslaunch tianracer_bringup tianracer_bringup.launch\n\n"
                    "或把左侧「运行方式」改为「程序自动启停 ROS（推荐）」"
                )
                self.report.add(result)
                self.report.aborted_reason = "ROS master 未运行"
                ctx.say("❌ ROS master 未运行，已终止（避免逐项等到超时）")
                return

        for entry in entries:
            self._execute(ctx, entry)
            if self._should_abort():
                return

    def _run_motion_phase(self, ctx: Context) -> None:
        entries = [e for e in self.profile.registry() if e[5] == "motion"]
        if not entries:
            return
        ctx.say("\n【阶段 3/3】运动控制")
        for entry in entries:
            self._execute(ctx, entry)

    def _resolve_ground_dependents(self, ctx: Context) -> None:
        """落地段结束后，把「待落地验证」的项落定。

        背景：IMU / 里程计的频率和静态指标在架空段就能测，但
        「航向准不准」必须落地转一整圈比对才成立。
        架空段一测完就标绿，等于把「测了一半」当成「测完了」。

        所以架空段结束时它们标 PENDING；这里根据落地互校结果落定：
          · 互校通过 → PASS
          · 没做 / 没通过 → 保持 PENDING（未验证，计入未验证比例）
        """
        dependents = [r for r in self.report.results if r.needs_ground]
        if not dependents:
            return

        verified = bool(getattr(ctx, "spin_verified", False))
        for item in dependents:
            if verified:
                # 回填成**转 PENDING 之前的状态**，不是一律 PASS。
                # verified 只代表「航向已验证」，不代表「静态指标无告警」。
                # 一律回填 PASS 会把 IMU z 轴偏高等 WARN 抹成绿色，
                # 整份报告从「有告警」变成「具备交付条件」（2026-11-17 R18-2）。
                restored = item.pending_from or Status.PASS
                item.status = restored
                item.summary = item.summary.replace(
                    "航向精度待落地互校", "航向精度已由落地转向互校确认")
                note = "转为 PASS" if restored is Status.PASS else \
                       f"转为 {restored.value.upper()}（静态指标仍有告警）"
                ctx.say(f"       ↑ [{item.number:02d}] {item.title} "
                        f"落地互校通过，{note}")
            else:
                # 必须**显式**设 PENDING，不能只改摘要。
                # 2026-11-13 实测发现：motion="none" 时 imu/odom 走的是
                # 普通 PASS 路径（频率、静态指标都正常），status 是 PASS；
                # 如果这里只替换摘要，报告会显示「✅ PASS」+「航向精度未验证」，
                # 等于把「测了一半」当成了「测完了」——违反 ADR-0002。
                item.status = Status.PENDING
                item.summary = item.summary.replace(
                    "航向精度待落地互校",
                    "航向精度未验证（落地互校未执行或未通过）")
                ctx.say(f"       ⏳ [{item.number:02d}] {item.title} "
                        f"保持待验证（落地互校未通过）")

            # 必须再通知一次 GUI。
            # 架空段结束时这两项已经是 PENDING，卡片已按 PENDING 渲染；
            # 这里改了 status 却不发信号，界面就停在「待验证」上，
            # 而报告里已经显示 PASS —— 两边对不上（2026-11-10 用户反馈）。
            notify = getattr(ctx, "on_check_done", None)
            if notify is not None:
                try:
                    notify(item)
                except Exception:
                    pass    # 界面回调出错不能影响测试结论

    # -- 单项执行 ---------------------------------------------------------

    def _execute(self, ctx: Context, entry) -> None:
        number, title, module_name, func_name, fatal, phase = entry

        # 用户已请求停止：当前项直接跳过，不再启动。
        # 只在阶段边界检查的话，最长要等一项跑完（电压 90 秒），
        # 这段时间 GUI 上无法中止（审查指出）。
        if getattr(ctx, "cancel_requested", False):
            self.report.add(CheckResult(
                number=number, title=title, status=Status.SKIP, fatal=fatal,
                summary="用户手动停止，未执行", phase=phase,
            ))
            return

        # 运动项即使 motion_level == "none" 也要跑：微脉冲需要验证底盘响应（D11）。
        # 只有用户连「允许微动」都没同意时才直接跳过，但要在报告里说清楚后果。
        if module_name == "motion" and not ctx.motion_armed:
            self.report.add(CheckResult(
                number=number, title=title, status=Status.SKIP, fatal=fatal,
                summary="用户未允许车辆微动，底盘响应未验证",
                phase=phase,
                detail=(
                    "串口有数据、里程计有输出，并不代表电机能转。\n"
                    "2026-10-30 实例：通信全绿，但电调未开，车完全不动。\n"
                    "若需完整验证，请重新运行并允许车辆微动。"
                ),
            ))
            ctx.say(f"  [{number:02d}] {title} — 跳过（未允许微动）")
            return

        ctx.say(f"  [{number:02d}] {title} …")
        # 通知界面：该项开始
        if ctx.on_check_start is not None:
            try:
                ctx.on_check_start(number, title)
            except Exception:
                pass
        # 刷新锁心跳，证明本进程还活着
        if getattr(self, "_lock", None) is not None:
            self._lock.heartbeat()
        started = time.time()
        try:
            module = __import__(f"checks.{module_name}", fromlist=[func_name])
            result: CheckResult = getattr(module, func_name)(ctx)
        except Exception as exc:
            result = CheckResult(
                number=number, title=title, status=Status.FAIL, fatal=fatal,
                summary=f"检测项执行异常：{exc}",
                detail=traceback.format_exc(),
            )
        result.number = number
        result.title = title
        result.fatal = fatal
        # phase 来自 profile 的 checks.items，之前解包成 _phase 后丢掉了，
        # 于是报告里所有项的「环节」都是默认的 static。失败项要指明
        # 是哪一环节出问题，这里必须真的填上（2026-11-17 用户要求）。
        result.phase = phase
        result.duration_sec = round(time.time() - started, 2)
        self.report.add(result)
        ctx.say(f"       {result.status.marker} {result.status.value.upper()}"
                f"  {result.summary}")
        # 通知界面：该项结束（带完整结果，界面可展示实测值）
        if ctx.on_check_done is not None:
            try:
                ctx.on_check_done(result)
            except Exception:
                pass

        # 电压记录：把实测值存下来，供报告与运动项引用。
        #
        # **不再置电压开关**（2026-11-26 用户决定）：第 16 项电压是独立检测项，
        # 低电压自己判 FAIL、自己进阻断交付项，不再连带跳过第 20 项运动控制。
        # 之前这里会设 ctx.voltage_stop / ctx.voltage_known，并由 motion.py
        # 据此把整个运动项判 SKIP；那条联动已移除。
        if module_name == "voltage":
            volts = _extract_voltage(result)
            if volts is not None:
                ctx.voltage_v = volts
                self.report.voltage_v = volts

    # -- 收尾 -------------------------------------------------------------

    def _finalize(self) -> None:
        self.report.finished_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        if self.record_dir is None:
            return
        _write_raw_log(self.record_dir, self._remote, self._ctx)


def _extract_voltage(result: CheckResult) -> Optional[float]:
    """从电压检测结果里取出数值。"""
    for item in result.measurements:
        if "电压" in item.name or "voltage" in item.name.lower():
            try:
                return float(item.value)
            except (TypeError, ValueError):
                return None
    return None


def _write_raw_log(record_dir: Path, remote: Optional[Remote],
                   ctx: Optional[Context]) -> None:
    """把每条命令的原始输入输出落盘。

    D9 要求证据可回溯：报告里写的每个数值，都要能在 raw.log 里找到出处。
    """
    lines: List[str] = []
    lines.append("# 原始命令记录")
    lines.append(f"# 生成时间：{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
    lines.append("")

    if ctx is not None:
        lines.append("## 程序输出的进度日志")
        lines.extend(ctx.log)
        lines.append("")

    if remote is not None:
        lines.append(f"## 远端命令历史（共 {len(remote.history)} 条）")
        for index, item in enumerate(remote.history, start=1):
            lines.append("")
            lines.append(f"### [{index}] exit={item.exit_code} "
                         f"({item.duration_sec:.2f}s)")
            lines.append("```")
            lines.append("$ " + item.command)
            if item.stdout:
                lines.append("--- stdout ---")
                lines.append(item.stdout.rstrip())
            if item.stderr.strip():
                lines.append("--- stderr ---")
                lines.append(item.stderr.rstrip())
            lines.append("```")
    else:
        lines.append("## 远端命令历史：未建立连接，无记录")

    (record_dir / "raw.log").write_text("\n".join(lines), encoding="utf-8")
