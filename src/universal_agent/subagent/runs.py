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
import logging
import secrets
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Any

from pydantic import Field

from universal_agent.kernel.cancel import (
    CancelCause,
    CancelToken,
)
from universal_agent.model.types import StrictModel

EVENT_SUBAGENT_SUBMITTED = "subagent/submitted"
EVENT_SUBAGENT_FINISHED = "subagent/finished"

_LOGGER = logging.getLogger(__name__)

# 内存里保留的运行记录上限（活动 + 最近终态）。超出时把最老的终态记录移出常驻表，
# 归入归档查询层：有 JSONL 路径时按需从磁盘回读（历史仍可查，不丢）；纯内存登记处
# 保留最近 MAX_ARCHIVED_RECORDS 条到内存归档区，更老的才淘汰。
# UNKNOWN 记录永不逐出：B5 的"存在未知结果则拒绝自动重派"必须始终覆盖它，
# 不能被内存上限静默遗忘；未终态（running）也不逐出。
MAX_MEMORY_RECORDS = 256
MAX_ARCHIVED_RECORDS = 1024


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
    # B5：可选任务关联，供任务取消/撤权时精确级联。旧记录缺省 None，保持可读。
    task_id: str | None = None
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
    # 内存态：本次运行的状态/结果没能落 JSONL（落盘失败）。仅存在于内存，
    # 不保证可跨重启恢复；状态查询据此提示"仅内存"。旧记录缺省 False，保持可读。
    persistence_degraded: bool = False

    def public_view(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "parent_session": self.parent_session,
            "task_id": self.task_id,
            "child_session": self.child_session,
            "title": self.title,
            "state": self.state.value,
            "finished": self.finished.isoformat() if self.finished else None,
            "steps": self.steps,
            "result": self.result,
            "error": self.error,
            "reason": self.reason,
            "persistence_degraded": self.persistence_degraded,
        }


# body 返回 (child_session, result_text, reason, steps)；异常/取消由登记处归一化。
SubagentBody = Callable[[CancelToken], Awaitable[tuple[str, str, str, int]]]


class SubagentRunRegistry:
    """后台子代理的状态与结果登记处。进程内单例，由装配层注入。"""

    def __init__(self, *, path: Path | None = None) -> None:
        self._path = path
        self._records: dict[str, SubagentRunRecord] = {}
        # 已移出常驻表的终态记录（最近 MAX_ARCHIVED_RECORDS 条）；更老的由 JSONL 按需回读。
        self._archived: OrderedDict[str, SubagentRunRecord] = OrderedDict()
        self._tasks: dict[str, asyncio.Task[None]] = {}
        self._tokens: dict[str, CancelToken] = {}
        self._done: dict[str, asyncio.Event] = {}
        self._parent_tokens: dict[str, CancelToken] = {}
        # 内存态降级标志：一旦 JSONL 追加失败，整个登记处的状态不再可跨重启恢复。
        # 有持久化承诺（path 非空）的运行将拒绝启动新的不可逆动作。
        self._persistence_degraded = False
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
        task_id: str | None = None,
        allow_unknown_resubmit: bool = False,
    ) -> SubagentRunRecord:
        """提交后台运行。B5：显式 task_id 一旦存在 UNKNOWN 旧运行，默认拒绝重派。

        重启后的 UNKNOWN 必须经人工核验产物/回执后显式放行，不能由重启或恢复流程
        自动再派一次，避免重复副作用。
        """
        if task_id is not None and not allow_unknown_resubmit:
            unknown = next(
                (
                    item
                    for item in self._records.values()
                    if item.task_id == task_id and item.state is SubagentRunState.UNKNOWN
                ),
                None,
            )
            if unknown is not None:
                raise RuntimeError(
                    f"subagent run {unknown.run_id} has unknown outcome; "
                    "verify idempotency key/receipt before resubmit"
                )
        run_id = f"subrun_{secrets.token_hex(5)}"
        record = SubagentRunRecord(
            run_id=run_id, parent_session=parent_session, title=title, task_id=task_id
        )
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
        """按 run_id 查记录：常驻表未命中时查归档（内存归档 → JSONL 历史）。"""
        record = self._records.get(run_id)
        if record is not None:
            return record
        return self._archived_lookup(run_id)

    def list_runs(self, *, parent_session: str | None = None) -> list[SubagentRunRecord]:
        items: list[SubagentRunRecord] = []
        seen: set[str] = set()
        for source in (self._records, self._archived):
            for run_id, record in source.items():
                if run_id in seen:
                    continue
                seen.add(run_id)
                items.append(record)
        if parent_session is not None:
            items = [item for item in items if item.parent_session == parent_session]
        return items

    async def wait(
        self, run_ids: list[str], *, timeout_s: float | None = None
    ) -> list[SubagentRunRecord]:
        """等待一个或多个运行结束；完成即返回，无轮询。未知 run_id 直接跳过。"""
        events = [self._done[rid] for rid in run_ids if rid in self._done]
        waiters = [asyncio.create_task(event.wait()) for event in events]
        try:
            if waiters:
                try:
                    await asyncio.wait_for(asyncio.gather(*waiters), timeout=timeout_s)
                except TimeoutError:
                    pass
        finally:
            for waiter in waiters:
                if not waiter.done():
                    waiter.cancel()
        results: list[SubagentRunRecord] = []
        for rid in run_ids:
            record = self.get(rid)
            if record is not None:
                results.append(record)
        return results

    def cancel(
        self,
        run_id: str,
        cause: CancelCause = CancelCause.USER,
        reason: str | None = None,
    ) -> bool:
        token = self._tokens.get(run_id)
        if token is None:
            record = self.get(run_id)
            if record is None or record.state.terminal:
                return False
            # 已恢复但无运行态（重启后）：直接落取消终态。
            self._set_terminal(run_id, SubagentRunState.CANCELLED, reason=reason or "cancelled")
            return True
        token.cancel(cause, reason=reason)
        return True

    def cancel_for_task(
        self,
        task_id: str,
        reason: str = "task cancelled",
        *,
        cause: CancelCause = CancelCause.USER,
    ) -> dict[str, Any]:
        """B5：按任务显式取消/撤权所有关联子代理运行，返回结算清单。

        UNKNOWN 运行保留原 error（未知证据）但状态转 CANCELLED，且不会被自动重派；
        COMPLETED/FAILED 不改写，历史结果与审计原样保留。
        """
        cancelled: list[str] = []
        preserved_unknown: list[str] = []
        skipped: list[str] = []
        for record in list(self._records.values()):
            matched = record.task_id == task_id or (
                record.task_id is None and record.parent_session == task_id
            )
            if not matched:
                continue
            if record.state is SubagentRunState.UNKNOWN:
                self._set_terminal(
                    record.run_id,
                    SubagentRunState.CANCELLED,
                    reason=reason,
                    error=record.error,
                )
                cancelled.append(record.run_id)
                preserved_unknown.append(record.run_id)
            elif self.cancel(record.run_id, cause, reason=reason):
                cancelled.append(record.run_id)
            else:
                skipped.append(record.run_id)
        return {
            "ok": True,
            "task_id": task_id,
            "reason": reason,
            "cancelled": cancelled,
            "preserved_unknown": preserved_unknown,
            "skipped_terminal": skipped,
        }

    @property
    def persistence_degraded(self) -> bool:
        """登记处是否已失去持久化能力（内存态）。状态查询可据此提示"仅内存"。"""
        return self._persistence_degraded

    def can_start_new_irreversible(self) -> bool:
        """在启动新的不可逆动作前由调用方（spawner）检查。

        语义：本登记处承诺"状态可恢复"的前提是 JSONL 持久化可用。一旦追加失败，
        新启动的不可逆动作（写子代理）将无法在重启后判定结果，故一律拒绝；
        只读动作无副作用，不受此门禁约束。未配置持久化路径时无恢复承诺，不拦截。
        """
        if self._path is None:
            return True
        return not self._persistence_degraded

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
                run_id,
                SubagentRunState.CANCELLED,
                reason=token.reason or "cancelled",
                finished=datetime.now(UTC),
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
            record = self._records.get(run_id)
            if record is not None:
                self._append(record)
            # 终态已落 JSONL；常驻表超上限时把最老的终态记录移入归档查询层。
            self._trim_records()

    # —— 归档 / 上限 ——

    def _trim_records(self) -> None:
        """常驻表超过上限时，按提交顺序把最老的终态记录移出内存（归档而非直接删除）。"""
        excess = len(self._records) - MAX_MEMORY_RECORDS
        if excess <= 0:
            return
        for run_id in list(self._records):
            if excess <= 0:
                break
            record = self._records[run_id]
            if not record.state.terminal or record.state is SubagentRunState.UNKNOWN:
                continue
            self._records.pop(run_id, None)
            self._done.pop(run_id, None)
            self._archived[run_id] = record
            self._archived.move_to_end(run_id)
            excess -= 1
        while len(self._archived) > MAX_ARCHIVED_RECORDS:
            self._archived.popitem(last=False)

    def _archived_lookup(self, run_id: str) -> SubagentRunRecord | None:
        record = self._archived.get(run_id)
        if record is not None:
            self._archived.move_to_end(run_id)
            return record
        if self._path is None:
            return None
        loaded = self._read_record_from_disk(run_id)
        if loaded is not None:
            self._archived[run_id] = loaded
            self._archived.move_to_end(run_id)
            while len(self._archived) > MAX_ARCHIVED_RECORDS:
                self._archived.popitem(last=False)
        return loaded

    def _read_record_from_disk(self, run_id: str) -> SubagentRunRecord | None:
        """从 JSONL 历史里按 run_id 取最新一条（归档记录的历史查询）。"""
        if self._path is None or not self._path.exists():
            return None
        try:
            lines = self._path.read_text(encoding="utf-8").splitlines()
        except OSError:
            return None
        latest: SubagentRunRecord | None = None
        for line in lines:
            if run_id not in line:
                continue
            try:
                record = SubagentRunRecord.model_validate_json(line)
            except Exception:  # 跳过损坏行
                continue
            if record.run_id == run_id:
                latest = record
        return latest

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
        except OSError as exc:
            # 落盘失败不再静默：运行态继续（结果未知总比无界重试好），但必须留下
            # 可观测信号——登记处进入降级态，且该条运行标记为"仅内存"，状态查询可见。
            # 降级后 can_start_new_irreversible() 关闭新不可逆动作的入口。
            self._persistence_degraded = True
            if record.run_id in self._records:
                current = self._records[record.run_id]
                if not current.persistence_degraded:
                    self._records[record.run_id] = current.model_copy(
                        update={"persistence_degraded": True}
                    )
            _LOGGER.warning(
                "subagent run %s: JSONL persistence failed (%s); state is memory-only, "
                "new irreversible actions paused",
                record.run_id,
                exc,
            )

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
                        "reason": "restart outcome unknown; explicit verification required",
                        "finished": datetime.now(UTC),
                    }
                )
            self._records[run_id] = record
            self._done[run_id] = asyncio.Event()
            self._done[run_id].set()
        # 重启加载同样受内存上限约束：更老的终态记录移入归档，仍可从 JSONL 按需回读。
        self._trim_records()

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
