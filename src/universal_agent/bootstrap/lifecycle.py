"""Runtime 后台常驻组件的统一生命周期管理。

**为什么需要这一层**：`Runtime.create()` 只负责把依赖装配出来，不负责"什么时候
把后台循环跑起来"。此前 reminders 在 API lifespan 与 CLI `_chat` 各启动一次，
PersistentTaskDriver 只在 API lifespan 启动；后续的常驻组件如果继续照这个模式加，
每个入口都会长出自己的一套启动顺序与清理逻辑，最后没人说得清"停的时候到底停了什么"。

这里只做三件确定的事：

1. **唯一启动/停止入口**：所有常驻组件通过 `register()` 登记 `start`/`stop`
   （可选的 `begin_shutdown` 用于"立刻拒收新任务"），由宿主在合适的时机只调用
   一次 `start()` / `stop()`。`Runtime.create()` 不会自动启动它——单轮 CLI 等
   不需要后台服务的场景必须保持零常驻任务。
2. **幂等与失败清理**：同一宿主重复 `start()` 不会造出第二个后台循环；启动中途
   失败时，按停止顺序收掉已经启动的组件，再把异常原样抛出；停止后拒绝再次注册/启动。
3. **确定的停止顺序**：先让所有组件进入关闭态（`begin_shutdown`，不再接收新的
   后台任务），再按阶段停止——**事件生产（提醒等）在前，任务执行（驱动等）在后**，
   最后由 `Runtime.close()` 释放执行器、MCP、存储等资源。单个组件停止抛错不阻断
   其余组件收尾（记录日志），因为收尾路径卡住一个比漏收一个更难查。

**不是万能多进程锁**：这里的"同一宿主"仅指同一个 `Runtime` 实例。跨进程的
双写者问题（两个后端进程/后端+CLI）不由本模块解决，仍按 GATE-5 单进程单写者
口径约束（见 `AGENTS.md` / 审计报告）。
"""

from __future__ import annotations

import inspect
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

_LOGGER = logging.getLogger(__name__)


class ServicePhase(StrEnum):
    """停止阶段的先后顺序（枚举定义顺序即停止顺序）。"""

    # 事件生产者：提醒调度等。先停它们，避免在其它资源释放后继续产生通知。
    EVENT_PRODUCER = "event_producer"
    # 任务执行者：持续任务驱动等。后停，停止时保留目标的可恢复状态。
    TASK_EXECUTION = "task_execution"


_STOP_ORDER: tuple[ServicePhase, ...] = (
    ServicePhase.EVENT_PRODUCER,
    ServicePhase.TASK_EXECUTION,
)


class LifecycleState(StrEnum):
    IDLE = "idle"
    RUNNING = "running"
    STOPPED = "stopped"
    FAILED = "failed"


class LifecycleError(RuntimeError):
    """生命周期状态不允许当前操作（重复注册、启动失败后重试、停止后启动等）。"""


@dataclass(frozen=True, slots=True)
class ManagedService:
    name: str
    phase: ServicePhase
    start: Callable[[], None]
    stop: Callable[[], Awaitable[None]]
    begin_shutdown: Callable[[], None] | None = None


class RuntimeLifecycle:
    """一个 Runtime 宿主内的常驻后台组件管理器。"""

    def __init__(self) -> None:
        self._services: list[ManagedService] = []
        self._state = LifecycleState.IDLE
        # 启动恢复钩子：在常驻循环启动前只 await 一次，做幂等的中断接续。
        # 不登记为 ManagedService（它没有 stop 语义），失败也不阻断启动。
        self._startup_recovery: Callable[[], Awaitable[Any]] | None = None

    def set_startup_recovery(self, fn: Callable[[], Awaitable[Any]] | None) -> None:
        """登记一次性启动恢复动作；必须在 start() 之前调用。"""
        if self._state is not LifecycleState.IDLE:
            raise LifecycleError(f"lifecycle is {self._state.value}; cannot set startup recovery")
        self._startup_recovery = fn

    @property
    def state(self) -> LifecycleState:
        return self._state

    @property
    def service_names(self) -> tuple[str, ...]:
        return tuple(service.name for service in self._services)

    @property
    def started(self) -> bool:
        return self._state is LifecycleState.RUNNING

    def register(
        self,
        name: str,
        phase: ServicePhase,
        *,
        start: Callable[[], None],
        stop: Callable[[], Awaitable[None]],
        begin_shutdown: Callable[[], None] | None = None,
    ) -> None:
        """登记一个常驻组件；必须在 `start()` 之前调用，不允许重名。"""
        if self._state is not LifecycleState.IDLE:
            raise LifecycleError(
                f"lifecycle is {self._state.value}; cannot register service {name!r}"
            )
        if any(service.name == name for service in self._services):
            raise LifecycleError(f"service {name!r} already registered")
        self._services.append(
            ManagedService(
                name=name,
                phase=phase,
                start=start,
                stop=stop,
                begin_shutdown=begin_shutdown,
            )
        )

    async def start(self) -> None:
        """按注册顺序启动全部组件；重复调用幂等。启动失败先清理已启动组件再抛出。"""
        if self._state is LifecycleState.RUNNING:
            return
        if self._state is not LifecycleState.IDLE:
            raise LifecycleError(
                f"cannot start lifecycle in state {self._state.value}; create a new Runtime"
            )
        # 先做幂等启动恢复（接续中断的会话/绑定/认领），让驱动一启动就能扫到
        # 已恢复绑定的任务；恢复失败只记日志，不阻断常驻组件启动，下次启动重试。
        if self._startup_recovery is not None:
            try:
                await self._startup_recovery()
            except Exception:
                _LOGGER.exception("startup recovery failed; continuing startup")
        started: list[ManagedService] = []
        try:
            for service in self._services:
                service.start()
                started.append(service)
        except BaseException:
            _LOGGER.exception(
                "lifecycle start failed; cleaning up %d started service(s)", len(started)
            )
            self._state = LifecycleState.FAILED
            await self._stop_services(started)
            raise
        self._state = LifecycleState.RUNNING

    async def stop(self) -> None:
        """停止全部组件：先拒收新任务，再按阶段顺序停止；幂等。"""
        if self._state is LifecycleState.STOPPED:
            return
        if self._state is LifecycleState.IDLE:
            self._state = LifecycleState.STOPPED
            return
        if self._state is LifecycleState.FAILED:
            # 启动失败路径已经清理过已启动的组件，这里只需钉死终态。
            self._state = LifecycleState.STOPPED
            return
        self._state = LifecycleState.STOPPED  # 先钉死终态：关闭期间拒绝新的注册/启动
        services = list(self._services)
        # 先让所有组件同步进入"不再接收新任务"的状态，再逐个 await 停止。
        for service in services:
            if service.begin_shutdown is None:
                continue
            try:
                service.begin_shutdown()
            except Exception:
                _LOGGER.exception("service %s begin_shutdown failed", service.name)
        await self._stop_services(services)

    async def _stop_services(self, services: list[ManagedService]) -> None:
        ordered = sorted(services, key=lambda service: _STOP_ORDER.index(service.phase))
        for service in ordered:
            try:
                await service.stop()
            except Exception:
                _LOGGER.exception("service %s stop failed", service.name)


class StartupCleanup:
    """启动期资源登记与失败回滚（一次性；不替代 Runtime 的常规生命周期）。

    只解决一件事：构造函数在造到一半失败时，把**本次已创建且归自己所有**的资源按
    创建顺序的逆序释放。不是通用服务容器——不启动、不注册、不做依赖解析。

    - `track(name, closer)`：登记 owned 资源；`aclose()` 时按 LIFO 逐个释放，
      单步抛错只记日志，不阻断其余步骤，也不向外抛清理异常。
    - `attach(close)`：Runtime 构造成功后把所有权移交给 Runtime，丢弃逐项登记，
      改由 `Runtime.close()` 统一回收（避免同一资源被关两次）。
    - `commit()`：启动成功后解除清理；`aclose()` 幂等。
    """

    def __init__(self) -> None:
        self._steps: list[tuple[str, Callable[[], object]]] = []
        self._attached: Callable[[], object] | None = None
        self._finished = False

    def track(self, name: str, closer: Callable[[], object]) -> None:
        if self._finished or self._attached is not None:
            raise LifecycleError("startup cleanup already handed over; cannot track more resources")
        self._steps.append((name, closer))

    def attach(self, close: Callable[[], object]) -> None:
        if self._finished:
            raise LifecycleError("startup cleanup already finished")
        self._steps.clear()
        self._attached = close

    def commit(self) -> None:
        self._steps.clear()
        self._attached = None
        self._finished = True

    async def aclose(self) -> None:
        if self._finished:
            return
        self._finished = True
        attached, self._attached = self._attached, None
        if attached is not None:
            await self._run("runtime", attached)
            return
        steps, self._steps = self._steps, []
        for name, closer in reversed(steps):
            await self._run(name, closer)

    @staticmethod
    async def _run(name: str, closer: Callable[[], object]) -> None:
        try:
            result = closer()
            if inspect.isawaitable(result):
                await result
        except Exception:
            _LOGGER.exception("startup cleanup step %s failed", name)


__all__ = [
    "LifecycleError",
    "LifecycleState",
    "ManagedService",
    "RuntimeLifecycle",
    "ServicePhase",
    "StartupCleanup",
]
