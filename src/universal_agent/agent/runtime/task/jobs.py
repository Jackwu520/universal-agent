"""后台任务：Agent 在跑长任务时，用户还能继续发指令。

**设计边界（重要）**：这是单进程内的 `asyncio.Task` 管理，不是分布式任务队列。
进程重启后任务丢失。为什么不先上消息队列：V1 的部署形态是单机单进程，
引入 broker 会把"跑起来"变成"先装 Redis"，而真正的持久化需求（跨重启续跑）
需要的是**任务快照 + 恢复语义**，不是消息管道。接口按这个方向留好了：
`submit` 拿的是 `factory(token) -> Awaitable[str]`，未来换成从快照重建一个 factory 即可。
"""

from __future__ import annotations

import asyncio
import contextlib
import secrets
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from enum import StrEnum

from pydantic import Field

from universal_agent.agent.intelligence.contracts.types import StrictModel
from universal_agent.agent.kernel.events.bus import TypedEventBus
from universal_agent.agent.kernel.exceptions.errors import as_agent_error
from universal_agent.agent.kernel.types.cancel import CancelCause, Cancelled, CancelToken

EVENT_JOB_STARTED = "job/started"
EVENT_JOB_FINISHED = "job/finished"

JobBody = Callable[[CancelToken], Awaitable[str]]


class JobState(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"

    @property
    def terminal(self) -> bool:
        return self in (JobState.SUCCEEDED, JobState.FAILED, JobState.CANCELLED)


class JobInfo(StrictModel):
    id: str
    name: str
    state: JobState = JobState.QUEUED
    created: datetime = Field(default_factory=lambda: datetime.now(UTC))
    started: datetime | None = None
    finished: datetime | None = None
    result: str | None = None
    error: dict[str, object] | None = None
    cancel_cause: str | None = None


class JobManager:
    def __init__(self, *, bus: TypedEventBus | None = None) -> None:
        self._bus = bus or TypedEventBus()
        self._jobs: dict[str, JobInfo] = {}
        self._tasks: dict[str, asyncio.Task[None]] = {}
        self._tokens: dict[str, CancelToken] = {}

    def submit(self, name: str, body: JobBody) -> JobInfo:
        job_id = f"job_{secrets.token_hex(4)}"
        info = JobInfo(id=job_id, name=name)
        self._jobs[job_id] = info
        token = CancelToken()
        self._tokens[job_id] = token
        self._tasks[job_id] = asyncio.create_task(self._run(job_id, body, token))
        return info

    async def _run(self, job_id: str, body: JobBody, token: CancelToken) -> None:
        info = self._jobs[job_id]
        info = info.model_copy(update={"state": JobState.RUNNING, "started": datetime.now(UTC)})
        self._jobs[job_id] = info
        await self._bus.emit(EVENT_JOB_STARTED, info)
        try:
            result = await body(token)
            # 协作式取消：body 正常返回但 token 已被取消，仍然按取消处理。
            # 否则"取消后任务继续跑完"会被记成成功，指标与用户认知完全相反。
            if token.cancelled:
                raise Cancelled(token)
        except Cancelled as exc:
            self._jobs[job_id] = info.model_copy(
                update={
                    "state": JobState.CANCELLED,
                    "finished": datetime.now(UTC),
                    "cancel_cause": str(exc.cause),
                }
            )
        except Exception as exc:
            error = as_agent_error(exc)
            self._jobs[job_id] = info.model_copy(
                update={
                    "state": JobState.FAILED,
                    "finished": datetime.now(UTC),
                    "error": dict(error.to_json()),
                }
            )
        else:
            self._jobs[job_id] = info.model_copy(
                update={
                    "state": JobState.SUCCEEDED,
                    "finished": datetime.now(UTC),
                    "result": result,
                }
            )
        finally:
            self._tasks.pop(job_id, None)
            self._tokens.pop(job_id, None)
            await self._bus.emit(EVENT_JOB_FINISHED, self._jobs[job_id])

    def get(self, job_id: str) -> JobInfo | None:
        return self._jobs.get(job_id)

    def list(self) -> list[JobInfo]:
        return list(self._jobs.values())

    def cancel(self, job_id: str, cause: CancelCause = CancelCause.USER) -> bool:
        token = self._tokens.get(job_id)
        if token is None:
            return False
        token.cancel(cause)
        return True

    async def wait(self, job_id: str, *, timeout_s: float | None = None) -> JobInfo:
        task = self._tasks.get(job_id)
        if task is not None:
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(asyncio.shield(task), timeout=timeout_s)
        info = self._jobs.get(job_id)
        if info is None:
            raise KeyError(f"unknown job: {job_id}")
        return info

    async def shutdown(self) -> None:
        for job_id in list(self._tasks):
            self.cancel(job_id, CancelCause.DISPOSED)
        tasks = list(self._tasks.values())
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)


__all__ = [
    "EVENT_JOB_FINISHED",
    "EVENT_JOB_STARTED",
    "JobInfo",
    "JobManager",
    "JobState",
]
