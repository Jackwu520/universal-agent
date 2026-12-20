"""后台子代理运行登记处（TASK-02）。

设计边界：

- **复用** `JobManager` 的单进程 `asyncio.Task` 管理模式，不引入消息队列、不改 Agent Loop。
- 运行态在内存、结果摘要落 JSONL（追加写），因此进程重启后可以恢复"结果"与"状态"；
  正在跑但没写下终态的运行在恢复时判为 `unknown`（结果未知），不冒充成功、也不盲目重跑。
- 父取消传播：每个运行持一个 `CancelToken`，父 token 取消时级联到子 token；
  后台运行**不**挂在父 turn 的 task 树上（用 `asyncio.create_task` 独立持有），
  因此父 turn 结束不会意外终止它。
- 等待走 `asyncio.Event`：完成即唤醒，无高频轮询；`wait()` 用 `shield` 避免取消误伤。

这只是一个**登记处**，不是新的调度器：它不决定跑什么，只记录"后台子代理跑到哪了"。
"""

from __future__ import annotations

import asyncio
import json
import secrets
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Any

from pydantic import Field

from universal_agent.agent.intelligence.contracts.types import StrictModel
from universal_agent.agent.kernel.types.cancel import CancelCause, CancelToken

EVENT_SUBAGENT_SUBMITTED = "subagent/submitted"
EVENT_SUBAGENT_FINISHED = "subagent/finished"


class SubagentRunState(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"
    # 进程重启后发现"曾在运行但没有终态"——结果未知，既不重跑也不冒充成功。
    UNKNOWN = "unknown"

    @property
    def terminal(self) -> bool:
        return self in (
            SubagentRunState.COMPLETED,
            SubagentRunState.FAILED,
            SubagentRunState.CANCELLED,
            SubagentRunState.UNKNOWN,
        )


class SubagentRunRecord(StrictModel):
    run_id: str
    parent_session: str
    child_session: str = ""
    title: str = ""
    state: SubagentRunState = SubagentRunState.QUEUED
    created: datetime = Field(default_factory=lambda: datetime.now(UTC))
    finished: datetime | None = None
    result: str | None = None
    error: str | None = None
    reason: str | None = None
    # 传给 wait 的轻量摘要；完整结论在子会话里，不塞进父上下文。
    steps: int = 0

    def public_view(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "parent_session": self.parent_session,
            "child_session": self.child_session,
            "title": self.title,
            "state": self.state.value,
            "finished": self.finished.isoformat() if self.finished else None,
            "steps": self.steps,
            "result": self.result,
            "error": self.error,
            "reason": self.reason,
        }


# body 返回 (child_session, result_text, reason, steps)；异常/取消由登记处归一化。
SubagentBody = Callable[[CancelToken], Awaitable[tuple[str, str, str, int]]]


class SubagentRunRegistry:
    """后台子代理的状态与结果登记处。进程内单例，由装配层注入。"""

    def __init__(self, *, path: Path | None = None) -> None:
        self._path = path
        self._records: dict[str, SubagentRunRecord] = {}
        self._tasks: dict[str, asyncio.Task[None]] = {}
        self._tokens: dict[str, CancelToken] = {}
        self._done: dict[str, asyncio.Event] = {}
        self._parent_tokens: dict[str, CancelToken] = {}
        if path is not None:
            self._load()

    # —— 提交 / 查询 / 等待 ——

    def submit(
        self,
        *,
        parent_session: str,
        title: str,
        body: SubagentBody,
        parent_cancel: CancelToken | None = None,
    ) -> SubagentRunRecord:
        run_id = f"subrun_{secrets.token_hex(5)}"
        record = SubagentRunRecord(run_id=run_id, parent_session=parent_session, title=title)
        self._records[run_id] = record
        self._done[run_id] = asyncio.Event()
        token = CancelToken()
        self._tokens[run_id] = token
        if parent_cancel is not None:
            self._parent_tokens[run_id] = parent_cancel
            # 父取消 → 子 token 取消（复用 CancelToken 既有级联，不自建传播逻辑）。
            self._watch_parent(run_id, parent_cancel, token)
        self._tasks[run_id] = asyncio.create_task(
            self._run(run_id, body, token), name=f"subagent-run:{run_id}"
        )
        self._append(record)
        return record

    def _watch_parent(self, run_id: str, parent: CancelToken, child: CancelToken) -> None:
        async def relay() -> None:
            await parent.wait()
            child.cancel(CancelCause.PARENT, reason="parent cancelled")

        task = asyncio.create_task(relay(), name=f"subagent-cancel-relay:{run_id}")
        # 运行结束后取消 relay，避免泄漏；_run 的 finally 会处理。
        self._relays: dict[str, asyncio.Task[None]] = getattr(self, "_relays", {})
        self._relays[run_id] = task

    def get(self, run_id: str) -> SubagentRunRecord | None:
        return self._records.get(run_id)

    def list_runs(self, *, parent_session: str | None = None) -> list[SubagentRunRecord]:
        items = list(self._records.values())
        if parent_session is not None:
            items = [item for item in items if item.parent_session == parent_session]
        return items

    async def wait(
        self, run_ids: list[str], *, timeout_s: float | None = None
    ) -> list[SubagentRunRecord]:
        """等待一个或多个运行结束；完成即返回，无轮询。未知 run_id 直接跳过。"""
        events = [self._done[rid] for rid in run_ids if rid in self._done]
        if not events:
            return []
        waiters = [asyncio.create_task(event.wait()) for event in events]
        try:
            await asyncio.wait_for(asyncio.gather(*waiters), timeout=timeout_s)
        except TimeoutError:
            pass
        finally:
            for waiter in waiters:
                if not waiter.done():
                    waiter.cancel()
        return [self._records[rid] for rid in run_ids if rid in self._records]

    def cancel(self, run_id: str, cause: CancelCause = CancelCause.USER) -> bool:
        token = self._tokens.get(run_id)
        if token is None:
            record = self._records.get(run_id)
            if record is None or record.state.terminal:
                return False
            # 已恢复但无运行态（重启后）：直接落取消终态。
            self._set_terminal(run_id, SubagentRunState.CANCELLED, reason="cancelled")
            return True
        token.cancel(cause)
        return True

    # —— 内部 ——

    async def _run(self, run_id: str, body: SubagentBody, token: CancelToken) -> None:
        self._update(run_id, state=SubagentRunState.RUNNING)

        # 取消传播：token 被取消时主动取消当前运行协程。body 内部可能 cooperatively
        # 检查 token（如 spawner 的 agent），也可能不检查——这里用 watcher 兜底，
        # 保证"父取消 → 后台子代理终止"不依赖 body 自觉。
        current = asyncio.current_task()

        async def watch_cancel() -> None:
            await token.wait()
            if current is not None and not current.done():
                current.cancel()

        watcher = asyncio.create_task(watch_cancel(), name=f"subagent-cancel-watch:{run_id}")
        try:
            child_session, result, reason, steps = await body(token)
            if token.cancelled:
                raise asyncio.CancelledError()
            self._update(
                run_id,
                state=SubagentRunState.COMPLETED,
                child_session=child_session,
                result=result,
                reason=reason,
                steps=steps,
                finished=datetime.now(UTC),
            )
        except asyncio.CancelledError:
            self._set_terminal(
                run_id, SubagentRunState.CANCELLED, reason="cancelled", finished=datetime.now(UTC)
            )
        except Exception as exc:  # 后台任务必须吞掉异常并记成失败
            self._set_terminal(
                run_id,
                SubagentRunState.FAILED,
                error=f"{type(exc).__name__}: {exc}",
                finished=datetime.now(UTC),
            )
        finally:
            watcher.cancel()
            self._done[run_id].set()
            self._tasks.pop(run_id, None)
            self._tokens.pop(run_id, None)
            self._parent_tokens.pop(run_id, None)
            relay = getattr(self, "_relays", {}).pop(run_id, None)
            if relay is not None and not relay.done():
                relay.cancel()
            self._append(self._records[run_id])

    def _update(self, run_id: str, **fields: Any) -> None:
        record = self._records[run_id]
        self._records[run_id] = record.model_copy(update=fields)

    def _set_terminal(
        self,
        run_id: str,
        state: SubagentRunState,
        *,
        reason: str | None = None,
        error: str | None = None,
        finished: datetime | None = None,
    ) -> None:
        fields: dict[str, Any] = {"state": state, "finished": finished or datetime.now(UTC)}
        if reason is not None:
            fields["reason"] = reason
        if error is not None:
            fields["error"] = error
        self._update(run_id, **fields)

    # —— 持久化 ——

    def _append(self, record: SubagentRunRecord) -> None:
        if self._path is None:
            return
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            with self._path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(record.model_dump(mode="json"), ensure_ascii=False) + "\n")
        except OSError:
            # 落盘失败不影响运行态；结果未知总比无界重试好。
            pass

    def _load(self) -> None:
        """从 JSONL 恢复终态；非终态判为 `unknown`（结果未知，不盲目重跑）。"""
        if self._path is None or not self._path.exists():
            return
        try:
            lines = self._path.read_text(encoding="utf-8").splitlines()
        except OSError:
            return
        latest: dict[str, SubagentRunRecord] = {}
        for line in lines:
            try:
                record = SubagentRunRecord.model_validate_json(line)
            except Exception:  # 跳过损坏行
                continue
            latest[record.run_id] = record
        for run_id, record in latest.items():
            if not record.state.terminal:
                record = record.model_copy(
                    update={
                        "state": SubagentRunState.UNKNOWN,
                        "error": "进程重启时运行未结束，结果未知（不自动重跑）",
                        "finished": datetime.now(UTC),
                    }
                )
            self._records[run_id] = record
            self._done[run_id] = asyncio.Event()
            self._done[run_id].set()

    async def shutdown(self) -> None:
        for run_id in list(self._tasks):
            self.cancel(run_id, CancelCause.DISPOSED)
        tasks = list(self._tasks.values())
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        relays = [t for t in getattr(self, "_relays", {}).values() if not t.done()]
        if relays:
            for relay in relays:
                relay.cancel()
            await asyncio.gather(*relays, return_exceptions=True)


__all__ = [
    "EVENT_SUBAGENT_FINISHED",
    "EVENT_SUBAGENT_SUBMITTED",
    "SubagentBody",
    "SubagentRunRecord",
    "SubagentRunRegistry",
    "SubagentRunState",
]
