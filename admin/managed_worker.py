"""单 worker 运行器：封口 -> 排空 -> 停服 -> 退出码。

为什么不再直接 uvicorn.run(app)
-------------------------------
uvicorn 自己的 SIGTERM 处理只做"停止监听 + 取消在途 task"，谁也不知道这次
退出是用户点的重启、还是进程被人杀了。计划任务 3 要求：

    starting -> ready -> draining(封口) -> stopping(归零) -> 退出

并且"归零"必须是业务侧真实计数（由 admin/lifecycle.py 维护），不能在秒表到
点时靠 terminate 收场。所以这里显式持有 uvicorn.Server，把"什么时候
server.should_exit = True"握在自己手里：

1. 运行器建好**仅本机**控制端点（admin/lifecycle_control.py），再开始接业务；
2. 收到 BEGIN（Web 路由或父进程）就封口，然后 await lifecycle.wait_empty()；
3. 归零后（且原 HTTP 重启响应已写出）才在 Uvicorn 自己的事件循环里设置
   server.should_exit = True，让 Uvicorn 正常走完 lifespan shutdown；
4. 退出码说明这次退出的性质：正常停止 0、受理的计划重启 75、其余异常沿用
   原错误码（Uvicorn 启动失败仍是 3）。

没有任何"自动强退"秒表。FORCE 目前仅投递取消意图，运行器仍需确认真实
归零；业务中断与持有进程的父进程收尾另有各自合同。父进程（桌面壳 / main.py
监督器）按退出码与 IPC 回执决定要不要开下一代。
"""
from __future__ import annotations

import argparse
import asyncio
import importlib
import logging
import os
import secrets
import sys
from dataclasses import dataclass, field
from pathlib import Path

import uvicorn

from admin import lifecycle_control as control

logger = logging.getLogger("admin.managed_worker")

#: 正常停止（用户点了停止/退出，或收到 SIGTERM）。
EXIT_OK = 0
#: 受理的计划重启/更新：由持有 Popen 的拉起方决定是否开下一代。
EXIT_PLANNED_RESTART = 75
#: 运行器自身失败（不是 Uvicorn 的启动失败码）。
EXIT_FAILURE = 1

#: 进程内"当前运行器"引用，供测试与诊断读取真实 server / 快照。
_ACTIVE: "ManagedWorker | None" = None


def _run_with_loop_factory(coro, factory):
    """`asyncio.run(coro, loop_factory=...)`，兼容 Python < 3.12。

    `loop_factory` 是 3.12 才加的 kwarg。本仓库要跑在 3.10 / 3.11 上
    （生产机就是 3.10），直接传会 TypeError：

        run() got an unexpected keyword argument 'loop_factory'

    于是 worker 永远 ready 不了（`test_lifecycle_resume` 就是这么挂的）。
    低版本走"自己建循环 + asyncio.run"等价路径：语义一致 —— 新建事件循环、
    设成当前循环、跑完关掉。
    """
    if factory is None:
        return asyncio.run(coro)
    try:
        return asyncio.run(coro, loop_factory=factory)
    except TypeError:
        # 3.12 以下：手动建循环
        loop = factory()
        try:
            asyncio.set_event_loop(loop)
            return loop.run_until_complete(coro)
        finally:
            try:
                loop.run_until_complete(loop.shutdown_asyncgens())
            except Exception:  # noqa: BLE001 - 收尾失败不覆盖退出结果
                pass
            asyncio.set_event_loop(None)
            loop.close()


def active_runner() -> "ManagedWorker | None":
    """返回本进程正在运行的运行器（没有则 None）。值不是凭据。"""
    return _ACTIVE


def _default_lifecycle():
    """默认取 admin.lifecycle 的进程单例（任务 1 交付）。"""
    from admin.lifecycle import get_lifecycle

    return get_lifecycle()


@dataclass(eq=False)
class _DrainContext:
    local: control.LocalControl
    lifecycle: object
    instance_id: str | None
    operation_id: str
    epoch: object = None
    token: object = field(default_factory=object)
    changed: asyncio.Event = field(default_factory=asyncio.Event)
    task: asyncio.Task | None = None
    valid: bool = True
    rearm: bool = False
    failures: int = 0
    last_failure: tuple[str, type, str] | None = None


class ManagedWorker:
    """持有 uvicorn.Server 的运行器本体。"""

    def __init__(self, app, *, host: str, port: int, lifecycle=None,
                 control_dir: Path | None = None, instance_id: str | None = None,
                 authkey: bytes | None = None, proxy_headers: bool = False,
                 log_level: str = "info", timeout_graceful_shutdown: int | None = None,
                 loop: str = "asyncio", http: str = "h11", ws: str = "none",
                 log_config=None, access_log: bool = False,
                 supervised: bool = False) -> None:
        self.app = app
        self.host = host
        self.port = port
        self.lifecycle = lifecycle
        self.control_dir = Path(control_dir) if control_dir is not None else None
        self.instance_id = instance_id
        self.authkey = bytes(authkey) if authkey else None
        self.supervised = bool(supervised)
        self.config = uvicorn.Config(
            app, host=host, port=port, loop=loop, http=http, ws=ws, lifespan="on",
            proxy_headers=proxy_headers, log_level=log_level, log_config=log_config,
            access_log=access_log, timeout_graceful_shutdown=timeout_graceful_shutdown,
        )
        # 显式持有：注册、监控、封口、should_exit 都由本运行器掌握。
        self.server = uvicorn.Server(self.config)
        self.local: control.LocalControl | None = None
        self.control_server: control.WorkerControlServer | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._exit_action: str | None = None
        self._stop_requested = False
        #: 每次受理独有上下文；同字符串的后续操作也不能沿用旧观察结果。
        self._drain_context: _DrainContext | None = None
        self._drain_tasks: set[asyncio.Task] = set()
        self._watching_op: str | None = None
        self._watch_task: asyncio.Task | None = None
        self.drained = False

    # -- 公开信息 -----------------------------------------------------------
    @property
    def instance(self) -> str | None:
        return self.instance_id

    @property
    def planned_restart(self) -> bool:
        return self._exit_action in control.PLANNED_ACTIONS

    # -- 运行 ---------------------------------------------------------------
    def run(self) -> int:
        """同步入口：在独立事件循环里跑完 Uvicorn，然后返回退出码。"""
        global _ACTIVE
        _ACTIVE = self
        try:
            return _run_with_loop_factory(
                self.serve(), self.config.get_loop_factory())
        except SystemExit as exc:
            code = exc.code
            logger.info("Uvicorn 以 SystemExit(%r) 结束", code)
            return code if isinstance(code, int) else EXIT_FAILURE
        except KeyboardInterrupt:  # 处理器还没装好就被 Ctrl+C：仍算正常停止
            return EXIT_OK
        except Exception:
            logger.exception("运行器异常退出")
            return EXIT_FAILURE
        finally:
            _ACTIVE = None

    async def serve(self) -> int:
        global _ACTIVE
        _ACTIVE = self
        self._loop = asyncio.get_running_loop()
        lifecycle = self._resolve_lifecycle()
        self.lifecycle = lifecycle
        instance = (self.instance_id or control.read_control_env().instance_id
                    or secrets.token_hex(16))
        self.instance_id = instance
        # 让同一进程里的 app（admin/server.py 的 lifespan）用同一个代号 reset()。
        os.environ[control.INSTANCE_ENV] = instance

        # 让 lifecycle 自己的快照也说真话：容器/无人监督部署 can_restart=False。
        # （GET /api/app/lifecycle 直接读 lifecycle，不经过 LocalControl。）
        set_restart_available = getattr(lifecycle, "set_restart_available", None)
        if callable(set_restart_available):
            try:
                set_restart_available(self.supervised)
            except Exception:  # noqa: BLE001
                logger.exception("设置 can_restart 能力失败（忽略）")

        self.local = control.LocalControl(
            lifecycle, instance_id=instance, can_restart=self.supervised,
            on_sealed=self._on_sealed, on_force=self._on_force, on_resume=self._on_resume,
        )
        self.local.attach_loop(self._loop)
        control.set_local_control(self.local)

        if self.control_dir is not None and self.authkey is not None:
            # 端点必须早于业务：父进程/Web 在首个请求到达时就该能问到状态。
            self.control_server = control.WorkerControlServer(
                self.control_dir, self.authkey, self.local.dispatch)
            self.control_server.start()

        # Uvicorn 在 serve() 内部用 self.handle_exit 安装信号处理器；
        # 换成我们的桥，首次 SIGTERM/SIGINT 只投递"正常停止"，重复回调幂等。
        self.server.handle_exit = self._signal_bridge

        try:
            await self.server.serve()
        finally:
            if self.control_server is not None:
                self.control_server.stop()
                self.control_server = None
            self._retire_drain(self._drain_context)
            tasks = tuple(self._drain_tasks)
            for task in tasks:
                task.cancel()
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)
            control.clear_local_control(self.local)
        return self._exit_code()

    def _resolve_lifecycle(self):
        if self.lifecycle is not None:
            return self.lifecycle
        try:
            return _default_lifecycle()
        except ImportError as exc:
            raise RuntimeError(
                "缺少 admin.lifecycle（任务 1 的交付）：请显式传入 lifecycle=，"
                "或先实现该模块") from exc

    # -- 封口与排空 ---------------------------------------------------------
    @staticmethod
    def _current_instance(local, lifecycle) -> str | None:
        # Lifecycle 的锁内属性不依赖 snapshot 的观测是否暂时失败。
        # 兼容仅提供 snapshot 的实现，但不把 runner 的外部别名当权威代号。
        instance = getattr(lifecycle, "instance_id", None)
        if instance is None:
            instance = local.current_instance_id()
        return instance if isinstance(instance, str) and instance else None

    def _owns_drain(self, ctx: _DrainContext) -> bool:
        owned = (ctx.valid and self._drain_context is ctx
                and self._drain_context.token is ctx.token
                and self.local is ctx.local and self.lifecycle is ctx.lifecycle
                and ctx.local.lifecycle is ctx.lifecycle)
        if not owned:
            return False
        try:
            generation = getattr(ctx.lifecycle, "_readiness_token", None)
            epoch = generation() if callable(generation) else None
            return (not callable(generation) or epoch is not None) and ctx.epoch == epoch
        except Exception:  # noqa: BLE001 - 无法确认代次时不拥有退出权
            return False

    def _retire_drain(self, ctx: _DrainContext | None) -> None:
        if ctx is None:
            return
        ctx.valid = False
        ctx.rearm = False
        ctx.changed.set()
        if ctx.task is not None and not ctx.task.done():
            ctx.task.cancel()
        if self._drain_context is ctx:
            self._drain_context = None
            self._watch_task = None
            self._watching_op = None

    def _ensure_drain_task(self, ctx: _DrainContext) -> None:
        if not self._owns_drain(ctx):
            return
        task = ctx.task
        if task is not None and not task.done():
            # 若此任务正处理取消，callback 的意图须保留到其子 waiter 收净。
            ctx.rearm = True
            return
        ctx.rearm = False
        task = asyncio.ensure_future(self._watch_drain(ctx))
        ctx.task = task
        self._watch_task = task
        self._drain_tasks.add(task)
        task.add_done_callback(lambda finished: self._drain_finished(ctx, finished))

    def _drain_finished(self, ctx: _DrainContext, task: asyncio.Task) -> None:
        self._drain_tasks.discard(task)
        if not task.cancelled():
            error = task.exception()
            if error is not None:
                logger.error("排空观察任务异常结束，未授权停服",
                             exc_info=(type(error), error, error.__traceback__))
        if ctx.task is task and self._owns_drain(ctx):
            self._watch_task = None
            if task.cancelled() and ctx.rearm:
                self._ensure_drain_task(ctx)

    def _arm_drain(self, operation_id: str, instance_id: str | None):
        local, lifecycle = self.local, self.lifecycle
        if (local is None or lifecycle is None or local.lifecycle is not lifecycle
                or local.operation_id() != operation_id):
            return None
        try:
            generation = getattr(lifecycle, "_readiness_token", None)
            epoch = generation() if callable(generation) else None
            if callable(generation) and epoch is None:
                raise RuntimeError("排空代次未知")
        except Exception:  # noqa: BLE001
            self._retire_drain(self._drain_context)
            logger.exception("受理排空时未能确认代次，保持封口")
            return None
        ctx = self._drain_context
        if not (ctx is not None and self._owns_drain(ctx)
                and ctx.operation_id == operation_id and ctx.instance_id == instance_id):
            self._retire_drain(ctx)
            ctx = _DrainContext(local, lifecycle, instance_id, operation_id, epoch=epoch)
            self._drain_context = ctx
            self._watching_op = operation_id
            self.drained = False
        ctx.changed.set()
        self._ensure_drain_task(ctx)
        return ctx

    def _on_sealed(self, action: str, operation_id: str, source: str) -> None:
        """受理成功（已封口）：在同一个事件循环里开始观察排空。"""
        local, lifecycle = self.local, self.lifecycle
        if local is None or local.effective_action() != action:
            return
        try:
            instance = self._current_instance(local, lifecycle)
        except Exception:  # noqa: BLE001 - 无身份只可保持观察，不能授权退出
            logger.exception("受理排空时未能确认代号，保持封口")
            instance = None
        if self._arm_drain(operation_id, instance) is None:
            return
        self._exit_action = action
        logger.warning("已受理排空动作 action=%s operation_id=%s source=%s",
                       action, operation_id, source)

    def _drain_state(self, ctx: _DrainContext):
        if not self._owns_drain(ctx) or ctx.local.operation_id() != ctx.operation_id:
            return None
        if ctx.instance_id is None:
            raise RuntimeError("排空代号未知")
        if self._current_instance(ctx.local, ctx.lifecycle) != ctx.instance_id:
            return None
        snapshot = ctx.lifecycle.snapshot()
        if not isinstance(snapshot, dict):
            raise RuntimeError("排空快照不可判别")
        if (snapshot.get("instance_id") != ctx.instance_id
                or snapshot.get("operation_id") != ctx.operation_id):
            raise RuntimeError("排空快照身份不可确认")
        action = ctx.local.effective_action()
        if action not in ("upgrade_hold", "stop", "restart", "update"):
            raise RuntimeError("排空动作不可判别")
        if (snapshot.get("action") != action
                and not (snapshot.get("action") == "upgrade_hold" and action == "stop")):
            raise RuntimeError("排空动作不一致")
        if (snapshot.get("phase") not in ("draining", "stopping")
                or (action == "upgrade_hold" and snapshot.get("phase") != "draining")):
            raise RuntimeError("排空阶段不可判别")
        return action, snapshot

    @staticmethod
    def _require_zero(snapshot) -> None:
        values = (snapshot.get("active_requests"), snapshot.get("active_jobs"))
        if not all(type(value) is int and value == 0 for value in values):
            raise RuntimeError("排空计数尚未确认双零")

    async def _wait_drain_or_change(self, ctx: _DrainContext, awaitable) -> bool:
        waiter = asyncio.ensure_future(awaitable)
        changed = asyncio.ensure_future(ctx.changed.wait())
        try:
            done, _ = await asyncio.wait((waiter, changed),
                                         return_when=asyncio.FIRST_COMPLETED)
            if changed in done:
                return False
            await waiter
            return True
        finally:
            for child in (waiter, changed):
                if not child.done():
                    child.cancel()
            await asyncio.gather(waiter, changed, return_exceptions=True)

    async def _watch_drain(self, ctx: _DrainContext) -> None:
        """wait 成功和当前严格零缺一不可；故障保持封口并允许后续控制唤醒。"""
        while self._owns_drain(ctx):
            # 先清通知，再读取当前状态，避免吞掉读状态之后到达的 commit/force。
            ctx.changed.clear()
            stage = "snapshot"
            try:
                if self._drain_state(ctx) is None:
                    return
                stage = "wait_empty"
                complete = await self._wait_drain_or_change(ctx, ctx.lifecycle.wait_empty())
                state = self._drain_state(ctx)
                if state is None:
                    return
                if not complete:
                    continue
                stage = "snapshot"
                action, snapshot = state
                self._require_zero(snapshot)
                self.drained = True
                if action == "upgrade_hold":
                    ctx.failures = 0
                    ctx.last_failure = None
                    # 不使用 LocalControl 跨操作共享的 committed/resumed Event。
                    await ctx.changed.wait()
                    continue
                # 最终动作/身份/计数均来自当前上下文，才允许进入原 stopping 顺序。
                state = self._drain_state(ctx)
                if state is None:
                    return
                self._require_zero(state[1])
                if state[0] not in ("stop", "restart", "update"):
                    continue
                mark_stopping = getattr(ctx.lifecycle, "mark_stopping", None)
                if callable(mark_stopping):
                    try:
                        mark_stopping()
                    except Exception:  # noqa: BLE001 - 保留阶段标记的兼容行为
                        logger.exception("mark_stopping 失败（忽略）")
                state = self._drain_state(ctx)
                if state is None:
                    return
                self._require_zero(state[1])
                stage = "response_gate"
                complete = await self._wait_drain_or_change(ctx, ctx.local.wait_response_gate())
                state = self._drain_state(ctx)
                if state is None:
                    return
                if not complete:
                    continue
                stage = "snapshot"
                action, snapshot = state
                self._require_zero(snapshot)
                if action not in ("stop", "restart", "update"):
                    continue
                self._exit_action = action
                self.server.should_exit = True
                return
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - 观测失败不是停服授权
                if not self._owns_drain(ctx):
                    return
                self.drained = False
                failure = (stage, type(exc), str(exc))
                if ctx.last_failure != failure:
                    logger.warning("排空观测失败，尚未确认归零（%s）；保持封口并重试",
                                   stage, exc_info=True)
                    ctx.last_failure = failure
                delay = (0.5, 1.0, 2.0, 5.0)[min(ctx.failures, 3)]
                ctx.failures += 1
                await self._wait_drain_or_change(ctx, asyncio.sleep(delay))

    def _on_force(self, operation_id: str, instance_id: str, first: bool) -> None:
        local, lifecycle = self.local, self.lifecycle
        if local is None or local.operation_id() != operation_id:
            return
        try:
            current = self._current_instance(local, lifecycle)
        except Exception:  # noqa: BLE001
            logger.exception("强制取消回调未能确认当前代，保持封口")
            return
        if current is None or instance_id != current:
            return
        # F0：保留取消意图并唤醒/确保观察者，不绕过零证明，不隐式提交 hold。
        self._arm_drain(operation_id, current)
        logger.warning("受理强制取消意图，仍需确认排空 operation_id=%s instance_id=%s first=%s",
                       operation_id, instance_id, first)

    def _on_resume(self, operation_id: str, instance_id: str) -> None:
        ctx = self._drain_context
        if ctx is None or not self._owns_drain(ctx) or ctx.operation_id != operation_id:
            return
        try:
            current = self._current_instance(ctx.local, ctx.lifecycle)
        except Exception:  # noqa: BLE001
            logger.exception("撤销回调未能确认当前代，等待观察者重验")
            return
        if (current != ctx.instance_id
                or (instance_id or current) not in (current, ctx.local.instance_id)):
            return
        self._retire_drain(ctx)
        self.drained = False
        self._exit_action = None
        logger.warning("预排空已撤销 operation_id=%s instance_id=%s",
                       operation_id, instance_id)

    # -- 信号 ---------------------------------------------------------------
    def _signal_bridge(self, signum: int, frame) -> None:
        """uvicorn 会把本函数装成 SIGTERM/SIGINT 处理器（见 Server.capture_signals）。

        只做两件事：记下"用户要停"，把真正的处理投递到事件循环。重复回调
        （连按两次 Ctrl+C、父进程重复发信号）保持幂等：绝不置 force_exit。
        """
        self._request_stop(signum)

    def _request_stop(self, signum: int) -> None:
        if self._stop_requested:
            logger.info("重复的停止信号 %s 已忽略（幂等）", signum)
            return
        self._stop_requested = True
        loop = self._loop
        if loop is None or loop.is_closed():
            return
        try:
            loop.call_soon_threadsafe(self._schedule_stop_intent, signum)
        except RuntimeError:
            pass

    def _schedule_stop_intent(self, signum: int) -> None:
        asyncio.ensure_future(self._stop_intent(signum))

    async def _stop_intent(self, signum: int) -> None:
        local = self.local
        if local is None:
            self._stop_requested = False
            return
        snapshot = local.snapshot()
        if snapshot.get("operation_id"):
            # 先到先得：已受理的操作（例如 Web 重启）不被信号改成 stop。
            logger.info("已有进行中的操作 %s，信号 stop 不覆盖", snapshot.get("operation_id"))
            return
        receipt = local.begin("stop", "signal-" + secrets.token_hex(8), None, source="signal")
        if not receipt.get("ok"):
            logger.warning("信号 stop 未获受理：%s", receipt.get("reason"))
            # 没有受理任何操作才允许下一次人工信号重试；不自动强退或循环重试。
            if not local.snapshot().get("operation_id"):
                self._stop_requested = False

    # -- 退出码 -------------------------------------------------------------
    def _exit_code(self) -> int:
        if self._exit_action in control.PLANNED_ACTIONS:
            return EXIT_PLANNED_RESTART
        return EXIT_OK


def serve(app, *, host: str, port: int, lifecycle=None, control_dir: Path | None = None,
          instance_id: str | None = None, proxy_headers: bool = False,
          log_level: str = "info", timeout_graceful_shutdown: int | None = None,
          loop: str = "asyncio", http: str = "h11", ws: str = "none",
          log_config=None, access_log: bool = False, authkey: bytes | None = None,
          supervised: bool | None = None) -> int:
    """跑一代 worker，返回退出码（契约第 4 节）。

    control_dir / authkey / instance_id / supervised 缺省时从进程环境读取
    （父进程用 lifecycle_control.prepare_control_secrets() 准备）。
    """
    env = control.read_control_env()
    if control_dir is None:
        control_dir = env.control_dir
    if authkey is None:
        authkey = env.authkey
    if supervised is None:
        supervised = env.supervised
    runner = ManagedWorker(
        app, host=host, port=port, lifecycle=lifecycle, control_dir=control_dir,
        instance_id=instance_id, authkey=authkey, proxy_headers=proxy_headers,
        log_level=log_level, timeout_graceful_shutdown=timeout_graceful_shutdown,
        loop=loop, http=http, ws=ws, log_config=log_config, access_log=access_log,
        supervised=supervised,
    )
    return runner.run()


def _load_app(target: str):
    """加载 "module:attribute" 形式的 ASGI 应用。"""
    module_name, _, attribute = target.partition(":")
    if not module_name or not attribute:
        raise SystemExit(f"--app 必须写成 module:attribute，收到 {target!r}")
    module = importlib.import_module(module_name)
    try:
        return getattr(module, attribute)
    except AttributeError as exc:
        raise SystemExit(f"{module_name} 里没有 {attribute}") from exc


def main(argv: list[str] | None = None) -> int:
    """CLI：供容器 / 脚本在不带父进程监督器时启动单 worker。

        python -m admin.managed_worker --host H --port P [--app admin.server:app]
            [--control-dir DIR] [--proxy-headers] [--log-level info]
            [--timeout-graceful-shutdown N]
    """
    parser = argparse.ArgumentParser(
        prog="python -m admin.managed_worker",
        description="单 worker 运行器：封口 -> 排空 -> 停服 -> 退出码",
    )
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8790)
    parser.add_argument("--app", default="admin.server:app")
    parser.add_argument("--control-dir", default=None,
                        help="私有控制目录（默认按端口与实例派生）")
    parser.add_argument("--instance-id", default=None)
    parser.add_argument("--proxy-headers", action="store_true")
    parser.add_argument("--log-level", default="info")
    parser.add_argument("--timeout-graceful-shutdown", type=int, default=None)
    parser.add_argument("--no-control", action="store_true",
                        help="不建控制端点（容器里由平台替换进程时）")
    args = parser.parse_args(argv)

    if not args.no_control and not control.read_control_env().enabled:
        instance = args.instance_id or secrets.token_hex(16)
        args.instance_id = instance
        directory = (Path(args.control_dir) if args.control_dir else
                     control.default_control_dir("%s-%s" % (args.port, instance[:8])))
        # 自己跑没有人会拉起下一代：standalone 的 can_restart 必须是 False，
        # 由平台（容器/systemd）替换进程。
        os.environ.update(control.prepare_control_secrets(
            directory, instance_id=instance, supervised=False))

    app = _load_app(args.app)
    return serve(
        app, host=args.host, port=args.port, proxy_headers=args.proxy_headers,
        log_level=args.log_level, timeout_graceful_shutdown=args.timeout_graceful_shutdown,
        # CLI 保持原来 "uvicorn admin.server:app ..." 入口的默认：loop/http/ws
        # 交给 Uvicorn 自动选择，访问日志照旧打开。
        loop="auto", http="auto", ws="auto",
        log_config=uvicorn.config.LOGGING_CONFIG, access_log=True,
    )


if __name__ == "__main__":  # pragma: no cover - CLI 入口
    sys.exit(main())
