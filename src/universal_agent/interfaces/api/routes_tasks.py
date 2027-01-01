"""FE-04 任务管理接口：任务聚合查询、任务控制、恢复、子代理、事件回放与附件上传。

全部复用既有事实源：
- 任务相位/核验结论来自 `driver.assess_task` / `verify_completion`；
- 暂停/恢复/取消目标走 `SessionGoalService.apply(author=USER, revision=…)`（CAS）；
- 取消当前轮次走 `Agent.cancel(CancelCause.USER)`（不绕过执行引擎）；
- 不另建任务库、不伪造成功：底层做不到的操作（如把 JobManager 任务当后台执行）不实现。
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator
from typing import Any, Literal

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from universal_agent.interfaces.api.auth import require_session, session_visible, task_visible
from universal_agent.interfaces.api.common import require_admin_token, sse_frame
from universal_agent.interfaces.api.product_support import (
    ApiDeps,
    emit_product_event,
    error_bad_request,
    error_conflict,
    page_slice,
    parse_offset_cursor,
    require_loopback,
)
from universal_agent.interfaces.api.product_views import (
    count_tool_calls,
    first_user_text,
    iter_product_event_views,
    last_assistant_summary,
    recovery_view,
    reverify_goal,
    serialize_execution_trace,
    serialize_legacy_goal_view,
    serialize_task,
    serialize_unified_task_view,
    session_workspace,
    task_projection,
)
from universal_agent.interfaces.api.routes_attachments import register_attachment_routes
from universal_agent.interfaces.api.support import _require_trusted_origin, bound_workspace_root
from universal_agent.kernel.cancel import CancelCause
from universal_agent.kernel.errors import SessionError
from universal_agent.kernel.goal import (
    Goal,
    GoalAction,
    GoalError,
    GoalOrigin,
    GoalPhase,
    GoalStaleError,
    VerificationSource,
    VerificationState,
)
from universal_agent.kernel.task import TaskActor, UnifiedTaskStatus
from universal_agent.session.events import SessionEventType
from universal_agent.session.goal import (
    SessionGoalService,
    fold_goal,
)
from universal_agent.task.driver import (
    TaskStatus,
    assess_task,
)
from universal_agent.task.rounds import _resolve_round, _RoundTarget, bound_task_for_session
from universal_agent.task.service import TaskManagementError
from universal_agent.task.verification import shell_sandbox_of

# 不允许无界扫描：单次聚合最多打开这么多会话（按创建时间倒序取最新的）。
_MAX_TASK_SCAN = 400
# 会话事件回放单次上限。
_MAX_EVENT_REPLAY = 2_000


class GoalControlRequest(BaseModel):
    """暂停 / 恢复 / 清除目标：必须带 `goal_id` + `revision`（CAS，不匹配 409 不改状态）。"""

    goal_id: str = Field(min_length=1, max_length=64)
    revision: int = Field(ge=1)
    note: str | None = Field(default=None, max_length=500)


class ReverifyRequest(BaseModel):
    goal_id: str = Field(min_length=1, max_length=64)
    revision: int = Field(ge=1)


class CancelRequest(BaseModel):
    """`/cancel` 的作用范围：只停当前轮次 / 只停后台驱动 / 全停（默认 all，带 body 时生效）。"""

    scope: Literal["turn", "driver", "all"] = "all"
    reason: str | None = Field(default=None, max_length=500)


def _goal_conflict(exc: Exception, current: Any) -> HTTPException:
    current_id = current.id if current is not None else None
    current_rev = current.revision if current is not None else None
    message = getattr(exc, "message", None) or str(exc)
    if isinstance(exc, GoalStaleError) or str(getattr(exc, "code", "")) == "GOAL_STALE":
        return error_conflict(
            "GOAL_REVISION_MISMATCH",
            message,
            current_goal_id=current_id,
            current_revision=current_rev,
        )
    return error_conflict(
        "GOAL_STATE_CONFLICT",
        message,
        current_goal_id=current_id,
        current_revision=current_rev,
    )


def _require_goal_cas(current: Goal | None, goal_id: str, revision: int) -> Goal:
    if current is None:
        raise error_conflict("GOAL_STATE_CONFLICT", "当前会话没有目标")
    if current.id != goal_id:
        raise error_conflict(
            "GOAL_ID_MISMATCH",
            "请求操作的目标 ID 与会话当前目标不一致",
            current_goal_id=current.id,
            current_revision=current.revision,
        )
    if current.revision != revision:
        raise error_conflict(
            "GOAL_REVISION_MISMATCH",
            "请求携带的修订版本已过期，状态未修改",
            current_goal_id=current.id,
            current_revision=current.revision,
        )
    return current


def _require_admin_write(request: Request, state: Any, *, what: str) -> None:
    """管理写入口的统一守卫：可信来源 + 本机回环 + 管理凭据（Q-01 / `_ADMIN_WITH_ORIGIN` 语义）。

    - 可信来源：带 `Origin`/`Referer` 时主机必须是本机回环，跨源一律 403；
    - 回环：与 `_require_admin` 同一口径（`require_loopback`），非回环直接 403；
    - 凭据：header `x-ua-control-token` 或 admin cookie `ua_admin`，常量时间比较，
      空凭据或未装配 `admin_token` 一律拒绝。
    不带 `Origin`/`Referer` 且持有效凭据的本地 CLI / 桌面调用照常放行，不打断既有路径。
    """
    _require_trusted_origin(request)
    require_loopback(request, what=what)
    expected = str(getattr(state, "admin_token", "") or "")
    require_admin_token(request, expected)


def _group_run_handles(state: Any, session_id: str) -> list[Any]:
    """群聊派发中在途参与者句柄（ExternalRunHandle/Agent 均支持 cancel）。"""
    run_state = (getattr(state, "group_runs", None) or {}).get(session_id)
    if not run_state:
        return []
    return list((run_state.get("runners") or {}).values())


def register_task_routes(
    api: Any, deps: ApiDeps, *, exclude_prefixes: tuple[str, ...] = ()
) -> None:
    state = deps.state
    router = APIRouter()
    _ = api

    async def _shared_log(session_id: str) -> tuple[Any, Any]:
        """取（必要时建）该会话的常驻 log：与正在跑的 Agent 共用同一份事件流。

        `rebind=False`：控制类请求不启动 turn，也不该换掉正在运行那一轮的参数。
        目标变更是一次同步 `append`，在单个事件循环里不会与 Agent 的 append 交错。
        """
        rt = deps.get_runtime()
        try:
            log, agent = await deps.resident(rt, session_id, rebind=False)
        except HTTPException:
            raise
        return log, agent

    async def _goal_control(
        request: Request, session_id: str, payload: GoalControlRequest, action: GoalAction
    ) -> dict[str, Any]:
        require_loopback(request, what="修改会话目标状态")
        rt = deps.get_runtime()
        log, _agent = await _shared_log(session_id)
        current = _require_goal_cas(fold_goal(log.events), payload.goal_id, payload.revision)
        service = SessionGoalService(log, clock=rt.clock)
        try:
            goal = service.apply(
                action,
                revision=payload.revision,
                author=GoalOrigin.USER,
                turn=log.last_turn(),
                step=0,
            )
        except GoalError as exc:
            raise _goal_conflict(exc, current) from exc
        await log.flush(durable=True)
        assessment = assess_task(
            log.events,
            workspace=session_workspace(log, rt),
            shell_sandbox=shell_sandbox_of(rt),
        )
        projection = task_projection(log, rt, assessment)
        emit_product_event(
            state,
            "task/changed",
            {
                "session_id": session_id,
                "task_status": projection["status"],
                "goal_id": payload.goal_id if goal is not None else current.id,
                "revision": goal.revision if goal is not None else None,
                "reason": f"goal_{payload.note or action.value}",
                "message": {
                    GoalAction.PAUSE: "任务已暂停",
                    GoalAction.RESUME: "任务已恢复",
                    GoalAction.CLEAR: "任务目标已清除",
                }.get(action, "任务状态变更"),
            },
        )
        result: dict[str, Any] = {
            "goal": goal.model_dump(mode="json") if goal is not None else None,
            "task": projection,
        }
        if action is GoalAction.CLEAR:
            result["cleared"] = True
            result["previous_goal_id"] = current.id
        return result

    @router.post("/sessions/{session_id}/goal/pause")
    async def pause_goal(
        session_id: str, payload: GoalControlRequest, request: Request
    ) -> dict[str, Any]:
        return await _goal_control(request, session_id, payload, GoalAction.PAUSE)

    @router.post("/sessions/{session_id}/goal/resume")
    async def resume_goal(
        session_id: str, payload: GoalControlRequest, request: Request
    ) -> dict[str, Any]:
        return await _goal_control(request, session_id, payload, GoalAction.RESUME)

    @router.post("/sessions/{session_id}/goal/clear")
    async def clear_goal(
        session_id: str, payload: GoalControlRequest, request: Request
    ) -> dict[str, Any]:
        return await _goal_control(request, session_id, payload, GoalAction.CLEAR)

    @router.post("/sessions/{session_id}/goal/reverify")
    async def reverify(
        session_id: str, payload: ReverifyRequest, request: Request
    ) -> dict[str, Any]:
        """重新核验已完成目标：绕过旧核验结论，重新比对权威验收条件与实际环境。"""
        require_loopback(request, what="重新核验目标")
        rt = deps.get_runtime()
        log, _agent = await _shared_log(session_id)
        current = _require_goal_cas(fold_goal(log.events), payload.goal_id, payload.revision)
        if current.phase is not GoalPhase.COMPLETE:
            raise error_conflict(
                "GOAL_STATE_CONFLICT",
                "只有已完成（含未通过核验）的目标可以重新核验",
                current_goal_id=current.id,
                current_revision=current.revision,
            )
        existing = current.verification
        if existing is not None and existing.state is VerificationState.VERIFIED:
            assessment = assess_task(
                log.events,
                workspace=session_workspace(log, rt),
                shell_sandbox=shell_sandbox_of(rt),
            )
            return {
                "goal": current.model_dump(mode="json"),
                "task": task_projection(log, rt, assessment),
                "verified": True,
                "reason": existing.reason,
                "evidence": list(existing.evidence),
            }
        verified, reason, evidence = reverify_goal(log, rt, current)
        service = SessionGoalService(log, clock=rt.clock)
        updated = service.record_verification(
            state=VerificationState.VERIFIED if verified else VerificationState.UNVERIFIED,
            reason=reason,
            evidence=evidence,
            source=VerificationSource.PROGRAM,
        )
        await log.flush(durable=True)
        assessment = assess_task(
            log.events,
            workspace=session_workspace(log, rt),
            shell_sandbox=shell_sandbox_of(rt),
        )
        projection = task_projection(log, rt, assessment)
        emit_product_event(
            state,
            "task/changed",
            {
                "session_id": session_id,
                "task_status": projection["status"],
                "goal_id": current.id,
                "revision": updated.revision if updated is not None else current.revision,
                "reason": "goal_reverified",
                "message": "重新核验通过" if verified else "重新核验未通过",
            },
        )
        return {
            "goal": updated.model_dump(mode="json") if updated is not None else None,
            "task": projection,
            "verified": verified,
            "reason": reason,
            "evidence": evidence,
        }

    def _stop_current(session_id: str, reason: str, *, driver_signalled: bool = False) -> bool:
        # 仅无体、turn、all 停当前句柄；driver 不能从共享表猜测所有权。
        handles = _group_run_handles(state, session_id)
        runner = state.runners.get(session_id)
        if runner is not None:
            handles = [handle for handle in handles if handle is not runner]
            if not driver_signalled:
                handles.append(runner)
        for handle in handles:
            handle.cancel(CancelCause.USER, reason=reason)
        return driver_signalled or bool(handles)

    async def _pause_for_stop(
        rt: Any,
        session_id: str,
        reason: str,
        target: _RoundTarget | None,
        signalled: bool,
    ) -> tuple[bool, bool, Goal | None]:
        """正式任务同步暂停；旧 Goal 只在没有真实后台执行者时由本请求写。"""
        tasks = rt.unified_tasks
        if tasks.archive_blocks_dispatch(session_id):
            return False, False, None
        unified = bound_task_for_session(tasks, session_id)
        if unified is not None:
            if target is not None and not target.matches_task(unified, running=signalled):
                return False, False, None
            if unified.status not in (UnifiedTaskStatus.ACTIVE, UnifiedTaskStatus.BLOCKED):
                return False, False, None
            paused = tasks.pause(unified.id, actor=TaskActor.USER, reason=reason)
            return paused.status is UnifiedTaskStatus.PAUSED, False, None
        if signalled or (target is not None and target.source != "goal"):
            return False, False, None
        try:
            log, _ = await _shared_log(session_id)
        except HTTPException:
            # 群聊、外部会话等没有可写的内置 Goal；不能把截住排队等同于持久暂停。
            return False, False, None
        current = fold_goal(log.events)
        if current is not None and current.phase is GoalPhase.PAUSED and log.has_unflushed:
            # 首次请求的 append 可能已入缓冲但 flush 失败。显式重试只补落盘，
            # 不再追加暂停事件，不把缓存的 PAUSED 当作持久回执。
            if tasks.archive_blocks_dispatch(session_id) or bound_task_for_session(
                tasks, session_id
            ):
                return False, False, None
            if target is not None and not target.matches_pending_pause(rt, log):
                raise HTTPException(409, detail="停止目标已变化，暂停保存状态待核实")
            await log.flush(durable=True)
            latest = fold_goal(log.events)
            return False, latest == current, latest if not log.has_unflushed else None
        if current is None or current.phase is not GoalPhase.ACTIVE:
            return False, False, current
        # 取常驻日志可能等待恢复；按扫描时同一规则复核绑定、项目和最后一条变更。
        resolved = _resolve_round(rt, log, session_id)
        if resolved is None or resolved[1] is not None or (target and target != resolved[0]):
            return False, False, None
        try:
            updated = SessionGoalService(log, clock=rt.clock).apply(
                GoalAction.PAUSE,
                revision=current.revision,
                author=GoalOrigin.USER,
                turn=log.last_turn(),
                step=0,
            )
        except GoalError as exc:
            raise _goal_conflict(exc, current) from exc
        await log.flush(durable=True)
        latest = fold_goal(log.events)
        confirmed = updated is not None and updated.phase is GoalPhase.PAUSED and latest == updated
        return False, confirmed, latest

    @router.post("/sessions/{session_id}/cancel")
    async def cancel(
        session_id: str, request: Request, payload: CancelRequest | None = None
    ) -> dict[str, Any]:
        """取消当前轮次 / 停止后台驱动。

        管理写入：要求可信来源 + 回环 + 管理凭据（无 Origin 的本地 CLI/桌面调用带
        有效凭据照常放行，跨源一律 403）；在鉴权之后才读取运行时并取消。

        不带请求体时保持旧行为与旧响应形状（`{"cancelled": bool}`）：只取消当前在跑的
        轮次（`CancelCause.USER`），后台轮次停掉后由驱动按既有规则落成 paused。
        带请求体时按 `scope` 执行并返回完整结果：

        - `turn`：只取消当前在跑的轮次（不暂停正式任务）；
        - `driver`：只停后台驱动，并把绑定的正式任务落为可恢复的 paused；
        - `all`：取消轮次 + 拒绝该会话待审批 + 暂停绑定任务或无绑定的 active 目标
          （均不是终态取消，不把任务置为 CANCELLED）。
        """
        _require_admin_write(request, state, what="取消会话")
        rt = deps.get_runtime()
        if payload is None:
            return {"cancelled": _stop_current(session_id, "http cancel")}

        scope = payload.scope
        reason = (payload.reason or "http cancel").strip()[:200] or "http cancel"
        driver = state.driver
        driver_inflight = driver is not None and session_id in driver.inflight
        approvals_rejected = 0
        task_paused = goal_paused = driver_stopped = False
        goal = None
        if scope == "turn":
            cancelled = _stop_current(session_id, reason)
        else:
            stop = (
                driver.request_user_stop(session_id, reason) if driver else contextlib.nullcontext()
            )
            with stop as hit:
                target = hit.target if hit else None
                signalled = bool(hit and hit.signalled)
                cancelled = signalled
                if scope == "all":
                    cancelled = _stop_current(session_id, reason, driver_signalled=signalled)
                # 在任何等待之前锁定本轮审批。全停才有权拒绝会话的其他审批。
                broker = state.broker
                ids = (
                    broker.stop_driver_waiters(session_id, state.runners[session_id].cancel_token)
                    if signalled
                    else ()
                )
                if scope == "all":
                    ids = tuple(item.id for item in broker.pending(session_id))
                try:
                    try:
                        task_paused, goal_paused, goal = await _pause_for_stop(
                            rt, session_id, reason, target, signalled
                        )
                    finally:
                        # 各记录独立裁决；单条持久化失败不吞掉其余等待者的停止。
                        decisions = await asyncio.gather(
                            *(
                                broker.resolve(
                                    approval_id,
                                    approved=False,
                                    actor="user",
                                    note="cancelled by user",
                                )
                                for approval_id in ids
                            ),
                            return_exceptions=True,
                        )
                        for decision in decisions:
                            if isinstance(decision, BaseException):
                                raise decision
                            approvals_rejected += int(decision is True)
                except (OSError, SessionError, TaskManagementError) as exc:
                    raise HTTPException(
                        503, detail="停止请求可能部分生效，请重新核对任务和审批状态"
                    ) from exc
                driver_stopped = signalled or (target is not None and (task_paused or goal_paused))
        if goal_paused or task_paused or cancelled or approvals_rejected:
            emit_product_event(
                state,
                "task/changed",
                {
                    "session_id": session_id,
                    "reason": f"cancel_{scope}",
                    "message": "任务已暂停"
                    if task_paused or goal_paused
                    else ("已发送停止请求" if cancelled else "已拒绝待审批请求"),
                },
            )
        return {
            "cancelled": cancelled,
            "scope": scope,
            "driver_inflight": driver_inflight,
            "driver_stopped": driver_stopped,
            "goal_paused": goal_paused,
            "goal": goal.model_dump(mode="json") if goal is not None else None,
            "task_paused": task_paused,
            "approvals_rejected": approvals_rejected,
        }

    # —— 任务聚合查询（以 UnifiedTask / task_id 为唯一事实来源）——

    def _index_task_sessions(logs: dict[str, Any], tasks: list[Any]) -> dict[str, list[str]]:
        """task_id → 关联会话：主会话 + `turn/start` 明确记了该 task_id 的会话。"""
        index: dict[str, list[str]] = {}
        for task in tasks:
            primary = getattr(getattr(task, "links", None), "primary_session_id", None)
            if primary:
                bucket = index.setdefault(task.id, [])
                if primary not in bucket:
                    bucket.append(primary)
        for sid, log in logs.items():
            seen: set[str] = set()
            for event in log.events:
                if event.type is not SessionEventType.TURN_START:
                    continue
                tid = event.data.get("task_id")
                if isinstance(tid, str) and tid not in seen:
                    seen.add(tid)
                    bucket = index.setdefault(tid, [])
                    if sid not in bucket:
                        bucket.append(sid)
        return index

    async def _open_recent_logs(rt: Any, request: Request) -> tuple[dict[str, Any], bool, int]:
        metas = [m for m in await rt.list_sessions() if session_visible(request, m.session_id)]
        truncated = len(metas) > _MAX_TASK_SCAN
        if truncated:
            metas = metas[:_MAX_TASK_SCAN]
        logs: dict[str, Any] = {}
        for meta in metas:
            try:
                logs[meta.session_id] = await rt.open_session(meta.session_id)
            except Exception:
                continue
        return logs, truncated, len(metas) - len(logs)

    async def _include_primary(
        rt: Any, request: Request, logs: dict[str, Any], primary: str
    ) -> None:
        if primary not in logs:
            require_session(request, primary)
            try:
                logs[primary] = await rt.open_session(primary)
            except FileNotFoundError:
                raise HTTPException(404, detail="会话不存在或未授权") from None
            except (OSError, SessionError, ValueError):
                # 日志校验异常可含其他任务的输入片段，不沿用旧会话接口的原文错误。
                raise HTTPException(503, detail="主会话记录暂时不可读，请稍后重试") from None

    @router.get("/task-views")
    async def list_tasks(
        request: Request,
        status: str | None = Query(default=None),
        goal_id: str | None = Query(default=None),
        limit: int = Query(default=50, ge=1, le=200),
        cursor: str | None = Query(default=None),
    ) -> dict[str, Any]:
        """跨会话任务聚合列表：每个 UnifiedTask 一条，旧 Goal-only 会话只读兼容投影。

        事实来源是 `UnifiedTask` list；会话只用于补齐兼容字段与关联子会话。有界扫描最多
        扫描 `_MAX_TASK_SCAN` 个会话，超出时 `truncated=true`。仅按页补读窗外主会话。
        """
        rt = deps.get_runtime()
        parse_offset_cursor(cursor)
        unified_values = {str(item) for item in UnifiedTaskStatus}
        driver_values = {str(item) for item in TaskStatus}
        if status is not None and status not in unified_values | driver_values:
            valid = ", ".join(sorted(unified_values | driver_values))
            raise error_bad_request("INVALID_STATUS", f"未知任务状态 {status!r}；可选：{valid}")
        tasks = [task for task in rt.unified_tasks.list_tasks() if task_visible(request, task)]
        logs, truncated, errors = await _open_recent_logs(rt, request)
        task_sessions = _index_task_sessions(logs, tasks)

        items: list[dict[str, Any]] = []
        bound_sessions: set[str] = set()
        # 正式任务：一任务一条；无主会话的合法任务也照常展示。
        for task in tasks:
            linked = [
                sid
                for sid in task_sessions.get(task.id, [])
                if sid in logs or sid == task.links.primary_session_id
            ]
            bound_sessions.update(linked)
            primary = task.links.primary_session_id
            try:
                items.append(
                    serialize_unified_task_view(
                        task,
                        rt,
                        state,
                        session_ids=linked,
                        log=logs.get(primary) if primary else None,
                    )
                )
            except Exception:
                errors += 1
        # 旧 Goal-only 会话：合成稳定 task_id，不建正式任务；普通聊天不入任务中心。
        for sid, log in logs.items():
            if sid in bound_sessions:
                continue
            try:
                if (
                    assess_task(
                        log.events,
                        workspace=session_workspace(log, rt),
                        shell_sandbox=shell_sandbox_of(rt),
                    ).goal
                    is None
                ):
                    continue
                items.append(serialize_legacy_goal_view(rt, state, log))
            except Exception:
                errors += 1
        if status is not None:
            if status in unified_values:
                items = [item for item in items if item["status"] == status]
            else:
                items = [item for item in items if item.get("task_status") == status]
        if goal_id is not None:
            items = [item for item in items if item.get("goal_id") == goal_id]
        items.sort(
            key=lambda item: (str(item.get("updated_at") or ""), item["task_id"]), reverse=True
        )
        total = len(items)
        page, next_cursor = page_slice(items, limit=limit, cursor=cursor)
        if truncated:
            # 先按任务自身的状态、更新时间分页，再按页补充会话轮次；与单读保持一致。
            by_id = {task.id: task for task in tasks}
            outside = {
                row["primary_session_id"] for row in page if row["source"] == "unified"
            } - logs.keys()
            for sid in sorted(s for s in outside if s):
                try:
                    await _include_primary(rt, request, logs, sid)
                except Exception:
                    errors += 1
            for index, row in enumerate(page):
                sid = row["primary_session_id"]
                if row["source"] == "unified" and sid in outside and sid in logs:
                    page[index] = serialize_unified_task_view(
                        by_id[row["task_id"]],
                        rt,
                        state,
                        session_ids=row["session_ids"],
                        log=logs[sid],
                    )
        return {
            "items": page,
            "total": total,
            "scanned": len(logs),
            "truncated": truncated,
            "errors": errors,
            "next_cursor": next_cursor,
        }

    @router.get("/task-views/{identifier}")
    async def get_task(identifier: str, request: Request) -> dict[str, Any]:
        """按 task_id 读取单条任务视图；兼容旧调用方传 session_id 或 `goal:<session_id>`。"""
        rt = deps.get_runtime()
        service = rt.unified_tasks
        task = service.get(identifier)
        direct = task is not None
        log: Any | None = None
        if task is None and identifier.startswith("goal:"):
            require_session(request, identifier[5:])
            log = await deps.open_session(rt, identifier[5:])
            item = serialize_legacy_goal_view(rt, state, log)
        else:
            if task is None:
                require_session(request, identifier)
                task = service.find_for_session(identifier)
            if task is not None:
                if not task_visible(request, task):
                    raise HTTPException(404, detail="任务不存在或未授权")
                tid, primary, workspace = (
                    task.id,
                    task.links.primary_session_id,
                    task.links.workspace,
                )

                def checked_task() -> Any:
                    current = service.get(tid)
                    if (
                        not request.state.ua_live()
                        or current is None
                        or not task_visible(request, current)
                        or current.links.primary_session_id != primary
                        or current.links.workspace != workspace
                    ):
                        raise HTTPException(404, detail="任务不存在或未授权")
                    if primary:
                        require_session(request, primary)
                    return current

                logs, truncated, _ = await _open_recent_logs(rt, request)
                if truncated and primary:
                    await _include_primary(rt, request, logs, primary)
                task = checked_task()
                log = logs.get(primary) if primary else None
                trace = None
                if direct and primary and log is not None:
                    # 只补当前任务的主会话。没有可核对的项目根时，仍可显示轮次和工具结果。
                    root = None
                    if workspace:
                        with contextlib.suppress(HTTPException, OSError, ValueError):
                            bound = bound_workspace_root(rt, log)
                            if str(bound) == workspace:
                                root = bound
                    trace = await asyncio.to_thread(
                        serialize_execution_trace, tid, primary, log, rt.change_journal, root
                    )
                    task = checked_task()
                linked = [
                    sid
                    for sid in _index_task_sessions(logs, [task]).get(task.id, [])
                    if session_visible(request, sid) and (sid in logs or sid == primary)
                ]
                item = serialize_unified_task_view(task, rt, state, session_ids=linked, log=log)
                if trace is not None:
                    item["execution_trace"] = trace
            else:
                log = await deps.open_session(rt, identifier)
                item = serialize_legacy_goal_view(rt, state, log)
        # 恢复建议针对会话当前 Goal，不能用来恢复同一会话的另一条正式任务。
        item["recovery"] = recovery_view(log, rt) if log is not None and task is None else None
        return item

    @router.get("/sessions/{session_id}/subagents")
    async def list_subagents(session_id: str, request: Request) -> dict[str, Any]:
        """子代理列表：子会话通过 `meta.parent_session` 挂在父会话下（既有事实）。"""
        rt = deps.get_runtime()
        parent_log = await deps.open_session(rt, session_id)
        _ = parent_log
        metas = await rt.list_sessions()
        items: list[dict[str, Any]] = []
        for meta in metas:
            if meta.parent_session != session_id or not session_visible(request, meta.session_id):
                continue
            try:
                log = await rt.open_session(meta.session_id)
                item = serialize_task(rt, state, log)
            except Exception:
                continue
            item["summary"] = last_assistant_summary(log.events)  # 子代理最终结果
            item["objective"] = first_user_text(log.events)  # 委派时写的任务描述
            item["tool_calls"] = count_tool_calls(log.events)
            item["started_at"] = item["created_at"]
            item["ended_at"] = None if item["running"] else item["updated_at"]
            item["status"] = "running" if item["running"] else item["task_status"]
            item["role"] = "subagent"
            # 只读标记来自会话的结构化字段，不从标题反推（标题可被用户/模型改动）。
            item["readonly"] = bool(getattr(meta, "readonly", False))
            items.append(item)
        items.sort(key=lambda item: str(item.get("created_at") or ""), reverse=True)
        return {"parent_session_id": session_id, "count": len(items), "items": items}

    # —— 会话事件回放（SSE 断线恢复；只返回白名单内的产品事件，脱敏后输出） ——

    @router.get("/sessions/{session_id}/recovery")
    async def session_recovery(session_id: str) -> dict[str, Any]:
        """任务恢复诊断：中断原因、未定论工具调用、可采取的恢复动作。"""
        rt = deps.get_runtime()
        log = await deps.open_session(rt, session_id)
        assessment = assess_task(
            log.events,
            workspace=session_workspace(log, rt),
            shell_sandbox=shell_sandbox_of(rt),
        )
        return {
            "session_id": session_id,
            "task": task_projection(log, rt, assessment),
            "recovery": recovery_view(log, rt, assessment),
        }

    @router.get("/sessions/{session_id}/events")
    async def replay_events(
        session_id: str,
        after_seq: int = Query(default=-1, ge=-1),
        limit: int = Query(default=500, ge=1, le=_MAX_EVENT_REPLAY),
    ) -> dict[str, Any]:
        """按 seq 增量拉取产品可见的会话事件：`after_seq` 之后的部分（用于断线/轮询恢复）。"""
        rt = deps.get_runtime()
        log = await deps.open_session(rt, session_id)
        all_events = log.events
        latest = all_events[-1].seq if all_events else -1
        selected = [
            view for _, view in iter_product_event_views(all_events, after_seq) if view is not None
        ]
        has_more = len(selected) > limit
        selected = selected[:limit]
        return {
            "session_id": session_id,
            "latest_seq": latest,
            "after_seq": after_seq,
            "has_more": has_more,
            "events": selected,
        }

    @router.get("/sessions/{session_id}/events/stream")
    async def stream_session_events(
        session_id: str,
        request: Request,
        after_seq: int = Query(default=-1, ge=-1),
        follow: bool = Query(default=True),
    ) -> StreamingResponse:
        """会话事件 SSE：每帧带 `id: <seq>`，断线后可用 `after_seq`（或 `Last-Event-ID`）续传。

        只转发 `product_event_view` 白名单内的事件（系统提示词、内部指令正文、摘要正文
        与未脱敏工具参数一律不出现在帧里）。
        """
        rt = deps.get_runtime()
        await deps.open_session(rt, session_id)
        header_seq = request.headers.get("last-event-id")
        if header_seq is not None and after_seq < 0:
            with contextlib.suppress(ValueError):
                after_seq = int(header_seq)

        def current_log() -> Any | None:
            cached = state.residents.get(session_id)
            if cached is not None:
                return cached[0]
            return None

        async def generator() -> AsyncIterator[bytes]:
            cursor = after_seq
            fresh = await deps.open_session(rt, session_id)
            idle_ticks = 0
            while True:
                log = current_log() or fresh
                emitted = 0
                for event, view in iter_product_event_views(list(log.events), cursor):
                    if view is None:
                        cursor = event.seq
                        continue
                    cursor = event.seq
                    yield sse_frame(view["type"], view["data"], event_id=event.seq).encode()
                    emitted += 1
                if not follow:
                    break
                if emitted:
                    idle_ticks = 0
                    continue
                idle_ticks += 1
                if idle_ticks % 20 == 0:
                    if await request.is_disconnected():
                        break
                    yield b": keepalive\n\n"
                await asyncio.sleep(0.25)

        return StreamingResponse(
            generator(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
        )

    register_attachment_routes(router, deps)

    # 合并适配：后端 main 已提供 /tasks 系列（统一任务接口），剔除重复路由。
    if exclude_prefixes:
        router.routes = [
            r
            for r in router.routes
            if not any(getattr(r, "path", "").startswith(p) for p in exclude_prefixes)
        ]
    api.include_router(router)


__all__ = ["register_task_routes"]
