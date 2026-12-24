"""团队语义工具：`agent_tree` / `agent_stop` / `agent_send` / `agent_compact`。

诚实 MVP 的边界（2026-12-24 已拍板）：

- `agent_tree`：只读聚合当前会话的**后代**（子会话 + 后台 run 状态），不列无关会话。
- `agent_stop`：只能停本会话派出的后台子代理（父可停子）；阻塞型子代理随父轮次
  执行，没有独立运行记录，明确报不可单独停止。
- `agent_send`：只向**运行中**的后台/在架子代理注入一条消息（`Agent.steer`），
  下一步即生效；已结束的子会话明确报不可用（不假装能续跑一次性 turn 模型）。
- `agent_compact`：不改压缩算法。没有安全的主动压缩通路时明确报不可用；子代理会
  在 step 边界按预算自动压缩。

全部子代理禁用（`is_subagent` → `TOOL_BLOCKED`）：子代理不能管理子代理。
"""

from __future__ import annotations

from collections import deque
from datetime import datetime
from typing import Any, Protocol, runtime_checkable

from pydantic import BaseModel, Field, model_validator

from universal_agent.kernel.cancel import CancelCause
from universal_agent.kernel.errors import ErrorCode
from universal_agent.security.permission import DangerLevel
from universal_agent.subagent.runs import SubagentRunRecord
from universal_agent.tool.types import (
    ToolContext,
    ToolDefinition,
    ToolOutcome,
)

_RESULT_CLIP = 500
_ERROR_CLIP = 300


class SessionMetaView(Protocol):
    """团队工具读取的最小会话元数据视图（结构类型，不跨域 import session.store）。"""

    session_id: str
    title: str | None
    created: datetime
    parent_session: str | None
    readonly: bool


@runtime_checkable
class SessionListerLike(Protocol):
    """只读列举会话元数据的最小接口。"""

    async def list_meta(self) -> list[SessionMetaView]: ...


@runtime_checkable
class TeamRunRegistryLike(Protocol):
    """团队工具需要的后台运行登记处接口（结构类型，避免绑死实现）。"""

    def get(self, run_id: str) -> SubagentRunRecord | None: ...

    def list_runs(self, *, parent_session: str | None = None) -> list[SubagentRunRecord]: ...

    def cancel(self, run_id: str, cause: CancelCause, reason: str | None = None) -> bool: ...


def _clip(text: str | None, limit: int) -> str | None:
    if text is None:
        return None
    if len(text) <= limit:
        return text
    return text[: limit - 1] + "…"


def _blocked_for_subagent(ctx: ToolContext) -> ToolOutcome | None:
    if ctx.services.get("is_subagent"):
        return ToolOutcome(
            content="子代理不能管理子代理（agent_* 仅父会话可用）。",
            is_error=True,
            code=str(ErrorCode.TOOL_BLOCKED),
        )
    return None


def _run_view(record: SubagentRunRecord) -> dict[str, Any]:
    return {
        "run_id": record.run_id,
        "parent_session": record.parent_session,
        "child_session": record.child_session,
        "state": record.state.value,
        "title": record.title,
        "steps": record.steps,
        "result": _clip(record.result, _RESULT_CLIP),
        "error": _clip(record.error, _ERROR_CLIP),
        "reason": record.reason,
    }


def _registry(ctx: ToolContext) -> tuple[TeamRunRegistryLike | None, ToolOutcome | None]:
    raw = ctx.services.get("subagent_runs")
    if not isinstance(raw, TeamRunRegistryLike):
        return None, ToolOutcome(
            content="后台子代理登记处在当前运行中不可用（未装配 subagent_runs）。",
            is_error=True,
            code=str(ErrorCode.TOOL_BLOCKED),
        )
    return raw, None


# —— 参数模型 ——


class AgentTreeArgs(BaseModel):
    depth: int = Field(default=3, ge=1, le=5, description="向下展开的层数（1 = 只看直接子会话）。")
    max_nodes: int = Field(default=100, ge=1, le=200, description="最多返回多少个会话节点。")


class AgentStopArgs(BaseModel):
    run_id: str = Field(
        default="", description="后台子代理 run_id（与 child_session 至少给一个）。"
    )
    child_session: str = Field(default="", description="子代理会话 id（与 run_id 至少给一个）。")
    reason: str = Field(default="", max_length=200, description="停止原因（写入取消记录）。")

    @model_validator(mode="after")
    def _require_target(self) -> AgentStopArgs:
        if not self.run_id.strip() and not self.child_session.strip():
            raise ValueError("run_id 与 child_session 至少提供一个")
        return self


class AgentSendArgs(BaseModel):
    child_session: str = Field(
        default="", description="目标子代理会话 id（与 run_id 至少给一个）。"
    )
    run_id: str = Field(
        default="", description="后台子代理 run_id（与 child_session 至少给一个）。"
    )
    message: str = Field(
        min_length=1, max_length=4000, description="注入给运行中子代理的消息（下一步即生效）。"
    )

    @model_validator(mode="after")
    def _require_target(self) -> AgentSendArgs:
        if not self.child_session.strip() and not self.run_id.strip():
            raise ValueError("child_session 与 run_id 至少提供一个")
        return self


class AgentCompactArgs(BaseModel):
    run_id: str = Field(
        default="", description="后台子代理 run_id（与 child_session 至少给一个）。"
    )
    child_session: str = Field(default="", description="子代理会话 id（与 run_id 至少给一个）。")

    @model_validator(mode="after")
    def _require_target(self) -> AgentCompactArgs:
        if not self.child_session.strip() and not self.run_id.strip():
            raise ValueError("run_id 与 child_session 至少提供一个")
        return self


# —— 工具实现 ——


def build_agent_tree_tool() -> ToolDefinition:
    async def agent_tree(ctx: ToolContext, args: AgentTreeArgs) -> ToolOutcome:
        blocked = _blocked_for_subagent(ctx)
        if blocked is not None:
            return blocked
        raw_store = ctx.services.get("session_store")
        if not isinstance(raw_store, SessionListerLike):
            return ToolOutcome(
                content="会话存储在运行中不可用（未装配 session_store），无法列出子会话。",
                is_error=True,
                code=str(ErrorCode.TOOL_BLOCKED),
            )
        try:
            metas = list(await raw_store.list_meta())
        except Exception as exc:  # 列表读取失败如实报错，不返回半棵树
            return ToolOutcome(
                content=f"读取会话列表失败：{type(exc).__name__}: {exc}",
                is_error=True,
                code=str(ErrorCode.TOOL_FAILED),
            )
        by_id: dict[str, SessionMetaView] = {meta.session_id: meta for meta in metas}
        children: dict[str, list[SessionMetaView]] = {}
        for meta in metas:
            if meta.parent_session:
                children.setdefault(meta.parent_session, []).append(meta)
        for items in children.values():
            items.sort(key=lambda meta: meta.created)
        all_runs: list[SubagentRunRecord] = []
        raw_runs = ctx.services.get("subagent_runs")
        if isinstance(raw_runs, TeamRunRegistryLike):
            all_runs = list(raw_runs.list_runs())

        nodes: list[dict[str, Any]] = []
        levels: dict[str, int] = {}
        visited: set[str] = set()
        truncated = False
        queue: deque[tuple[str, int]] = deque([(ctx.session_id, 0)])
        while queue:
            sid, level = queue.popleft()
            if sid in visited:
                continue
            if len(nodes) >= args.max_nodes:
                truncated = True
                break
            visited.add(sid)
            levels[sid] = level
            node_meta = by_id.get(sid)
            node_runs = [
                _run_view(record)
                for record in all_runs
                if record.parent_session == sid or record.child_session == sid
            ]
            nodes.append(
                {
                    "session_id": sid,
                    "title": node_meta.title if node_meta is not None else None,
                    "created": node_meta.created.isoformat() if node_meta is not None else None,
                    "readonly": bool(node_meta.readonly) if node_meta is not None else False,
                    "parent_session": node_meta.parent_session if node_meta is not None else None,
                    "runs": node_runs,
                }
            )
            kids = children.get(sid, [])
            if not kids:
                continue
            if level + 1 > args.depth:
                truncated = True
                continue
            for kid in kids:
                queue.append((kid.session_id, level + 1))

        tree_runs: list[dict[str, Any]] = []
        seen_run_ids: set[str] = set()
        for record in all_runs:
            if record.parent_session not in visited and record.child_session not in visited:
                continue
            if record.run_id in seen_run_ids:
                continue
            seen_run_ids.add(record.run_id)
            tree_runs.append(_run_view(record))

        header = (
            f"团队树（根会话 {ctx.session_id}）：{len(nodes)} 个会话节点，"
            f"{len(tree_runs)} 个后台 run" + ("（已截断）" if truncated else "")
        )
        lines = [header]
        for node in nodes:
            sid = str(node["session_id"])
            indent = "  " * levels.get(sid, 0)
            flags: list[str] = []
            if node["readonly"]:
                flags.append("[只读]")
            if sid == ctx.session_id:
                flags.append("[当前]")
            suffix = f" {' '.join(flags)}" if flags else ""
            lines.append(f"{indent}- {node['title'] or '（无标题）'} [{sid}]{suffix}")
            if isinstance(node["created"], str):
                lines.append(f"{indent}  创建：{node['created']}")
            for run in node["runs"]:
                run_state = run["state"]
                lines.append(
                    f"{indent}  ↳ run {run['run_id']} state={run_state} "
                    f"title={run['title'] or '（无标题）'} steps={run['steps']}"
                )
        value: dict[str, Any] = {
            "root": ctx.session_id,
            "nodes": nodes,
            "runs": tree_runs,
            "truncated": truncated,
        }
        return ToolOutcome(content="\n".join(lines), is_error=False, value=value)

    return ToolDefinition(
        name="agent_tree",
        priority=20,
        category="delegation",
        always_visible=False,
        description=(
            "只读聚合当前会话派出的子代理树：子会话（含标题/创建时间/只读标记）与后台 run 状态。"
            "只包含当前会话的后代；depth 控制展开层数，max_nodes 控制节点上限（截断时 truncated=true）。"
        ),
        args_model=AgentTreeArgs,
        handler=agent_tree,
        danger=DangerLevel.READ,
        concurrency_safe=True,
        timeout_s=30.0,
    )


def build_agent_stop_tool() -> ToolDefinition:
    async def _child_session_exists(ctx: ToolContext, child_session: str) -> bool:
        raw_store = ctx.services.get("session_store")
        if not isinstance(raw_store, SessionListerLike):
            return False
        try:
            metas = await raw_store.list_meta()
        except Exception:
            return False
        return any(
            meta.session_id == child_session and meta.parent_session == ctx.session_id
            for meta in metas
        )

    async def agent_stop(ctx: ToolContext, args: AgentStopArgs) -> ToolOutcome:
        blocked = _blocked_for_subagent(ctx)
        if blocked is not None:
            return blocked
        registry, error = _registry(ctx)
        if error is not None:
            return error
        assert registry is not None
        record: SubagentRunRecord | None
        if args.run_id.strip():
            record = registry.get(args.run_id.strip())
            if record is None:
                return ToolOutcome(
                    content=f"未知 run_id={args.run_id}。",
                    is_error=True,
                    code=str(ErrorCode.TOOL_NOT_FOUND),
                )
        else:
            target = args.child_session.strip()
            matching = [item for item in registry.list_runs() if item.child_session == target]
            if not matching:
                if await _child_session_exists(ctx, target):
                    return ToolOutcome(
                        content=(
                            "该子代理不是后台运行（阻塞型子代理随父轮次执行，无法单独停止）。"
                        ),
                        is_error=True,
                        code=str(ErrorCode.TOOL_BLOCKED),
                    )
                return ToolOutcome(
                    content=f"找不到子会话 {target} 对应的后台子代理运行记录。",
                    is_error=True,
                    code=str(ErrorCode.TOOL_NOT_FOUND),
                )
            record = next(
                (item for item in reversed(matching) if not item.state.terminal),
                matching[-1],
            )
        if record.parent_session != ctx.session_id:
            return ToolOutcome(
                content="只能停止本会话派出的子代理。",
                is_error=True,
                code=str(ErrorCode.TOOL_DENIED),
            )
        if record.state.terminal:
            return ToolOutcome(
                content=f"子代理已结束（state={record.state.value}），无需停止。",
                is_error=False,
                value={"changed": False, "run_id": record.run_id, "state": record.state.value},
            )
        reason = args.reason.strip() or "stopped by parent agent"
        changed = bool(registry.cancel(record.run_id, CancelCause.USER, reason=reason))
        latest = registry.get(record.run_id) or record
        if not changed:
            return ToolOutcome(
                content=f"子代理已结束（state={latest.state.value}），无需停止。",
                is_error=False,
                value={"changed": False, "run_id": record.run_id, "state": latest.state.value},
            )
        return ToolOutcome(
            content=(
                f"已请求停止后台子代理 {record.run_id}（当前 state={latest.state.value}）；"
                "运行会异步收尾，稍后用 task_status 确认终态。"
            ),
            is_error=False,
            value={"changed": True, "run_id": record.run_id, "state": latest.state.value},
        )

    return ToolDefinition(
        name="agent_stop",
        priority=20,
        category="delegation",
        always_visible=False,
        description=(
            "停止本会话派出的后台子代理（按 run_id 或 child_session 定位）。"
            "只能停本会话派出的（父可停子）；已结束的子代理返回 changed=false；"
            "阻塞型子代理随父轮次执行，不能单独停止。"
        ),
        args_model=AgentStopArgs,
        handler=agent_stop,
        danger=DangerLevel.WRITE,
        concurrency_safe=False,
        timeout_s=30.0,
    )


def _resolve_send_target(
    ctx: ToolContext, args: AgentSendArgs
) -> tuple[str | None, ToolOutcome | None]:
    target = args.child_session.strip()
    if target:
        return target, None
    registry, error = _registry(ctx)
    if error is not None:
        return None, error
    assert registry is not None
    record = registry.get(args.run_id.strip())
    if record is None:
        return None, ToolOutcome(
            content=f"未知 run_id={args.run_id}。",
            is_error=True,
            code=str(ErrorCode.TOOL_NOT_FOUND),
        )
    if record.parent_session != ctx.session_id:
        return None, ToolOutcome(
            content="只能向本会话派出的子代理发送消息。",
            is_error=True,
            code=str(ErrorCode.TOOL_DENIED),
        )
    if not record.child_session:
        return None, ToolOutcome(
            content=(
                "该 run 尚未登记子会话 id（运行中的后台 run 不回填 child_session），"
                "无法按 run_id 定位；请改用 child_session 指定目标。"
            ),
            is_error=True,
            code=str(ErrorCode.TOOL_NOT_FOUND),
        )
    return record.child_session, None


def build_agent_send_tool() -> ToolDefinition:
    async def agent_send(ctx: ToolContext, args: AgentSendArgs) -> ToolOutcome:
        blocked = _blocked_for_subagent(ctx)
        if blocked is not None:
            return blocked
        target, error = _resolve_send_target(ctx, args)
        if error is not None:
            return error
        assert target is not None
        steer = ctx.services.get("subagent_steer")
        if not callable(steer):
            return ToolOutcome(
                content="子代理消息注入在当前运行中不可用（未装配 subagent_steer）。",
                is_error=True,
                code=str(ErrorCode.TOOL_BLOCKED),
            )
        try:
            result = await steer(target, args.message, requester_session=ctx.session_id)
        except Exception as exc:
            return ToolOutcome(
                content=f"消息注入失败：{type(exc).__name__}: {exc}",
                is_error=True,
                code=str(ErrorCode.TOOL_FAILED),
            )
        payload = result if isinstance(result, dict) else {}
        if payload.get("ok") and payload.get("delivered"):
            return ToolOutcome(
                content=f"已向运行中的子代理 {target} 注入消息，下一步即生效。",
                is_error=False,
                value={"delivered": True, "child_session": target, "session_id": target},
            )
        code = str(payload.get("error") or "unknown")
        if code == "not_running":
            return ToolOutcome(
                content="子代理不在运行中：已结束的子会话不能直接续发消息，请用 task 重新派发。",
                is_error=True,
                code=str(ErrorCode.TOOL_FAILED),
                value={"delivered": False, "child_session": target, "error": code},
            )
        if code == "not_owner":
            return ToolOutcome(
                content="只能向本会话派出的子代理发送消息。",
                is_error=True,
                code=str(ErrorCode.TOOL_DENIED),
                value={"delivered": False, "child_session": target, "error": code},
            )
        if code == "not_found":
            return ToolOutcome(
                content=f"找不到子代理会话 {target}。",
                is_error=True,
                code=str(ErrorCode.TOOL_NOT_FOUND),
                value={"delivered": False, "child_session": target, "error": code},
            )
        if code == "unavailable":
            return ToolOutcome(
                content="子代理消息注入在当前运行中不可用。",
                is_error=True,
                code=str(ErrorCode.TOOL_BLOCKED),
                value={"delivered": False, "child_session": target, "error": code},
            )
        return ToolOutcome(
            content=f"消息注入失败：{code}",
            is_error=True,
            code=str(ErrorCode.TOOL_FAILED),
            value={"delivered": False, "child_session": target, "error": code},
        )

    return ToolDefinition(
        name="agent_send",
        priority=20,
        category="delegation",
        always_visible=False,
        description=(
            "向运行中的后台子代理注入一条消息（Agent.steer，下一步即生效）。"
            "只能发给本会话派出且仍在运行的子代理；已结束的子会话不能续发消息，"
            "请用 task 重新派发。按 run_id 定位需要该 run 已登记 child_session，否则请用 child_session。"
        ),
        args_model=AgentSendArgs,
        handler=agent_send,
        danger=DangerLevel.EXEC,
        concurrency_safe=False,
        timeout_s=30.0,
    )


def _unavailable_compact() -> ToolOutcome:
    return ToolOutcome(
        content=(
            "当前版本不支持主动压缩运行中的子代理；已结束的子会话不再进入模型请求，无需压缩。"
            "子代理会在 step 边界按预算自动压缩。"
        ),
        is_error=False,
        value={"compacted": False, "reason": "unavailable"},
    )


def build_agent_compact_tool() -> ToolDefinition:
    async def agent_compact(ctx: ToolContext, args: AgentCompactArgs) -> ToolOutcome:
        blocked = _blocked_for_subagent(ctx)
        if blocked is not None:
            return blocked
        target = args.child_session.strip()
        if not target:
            registry, error = _registry(ctx)
            if error is not None:
                return _unavailable_compact()
            assert registry is not None
            record = registry.get(args.run_id.strip())
            if record is None:
                return ToolOutcome(
                    content=f"未知 run_id={args.run_id}。",
                    is_error=True,
                    code=str(ErrorCode.TOOL_NOT_FOUND),
                )
            if record.parent_session != ctx.session_id:
                return ToolOutcome(
                    content="只能操作本会话派出的子代理。",
                    is_error=True,
                    code=str(ErrorCode.TOOL_DENIED),
                )
            if not record.child_session:
                # 运行中的后台 run 未登记 child_session → 没有可定位的运行中 Agent 通路。
                return _unavailable_compact()
            target = record.child_session
        compact = ctx.services.get("subagent_compact")
        if not callable(compact):
            return _unavailable_compact()
        try:
            result = await compact(target, requester_session=ctx.session_id)
        except Exception as exc:
            return ToolOutcome(
                content=f"压缩子代理失败：{type(exc).__name__}: {exc}",
                is_error=True,
                code=str(ErrorCode.TOOL_FAILED),
            )
        payload = result if isinstance(result, dict) else {}
        if payload.get("ok") and payload.get("compacted"):
            return ToolOutcome(
                content=f"已请求压缩子代理 {target} 的上下文。",
                is_error=False,
                value={"compacted": True, "child_session": target},
            )
        code = str(payload.get("error") or payload.get("reason") or "unavailable")
        if code == "not_owner":
            return ToolOutcome(
                content="只能操作本会话派出的子代理。",
                is_error=True,
                code=str(ErrorCode.TOOL_DENIED),
            )
        if code == "not_found":
            return ToolOutcome(
                content=f"找不到子代理会话 {target}。",
                is_error=True,
                code=str(ErrorCode.TOOL_NOT_FOUND),
            )
        return _unavailable_compact()

    return ToolDefinition(
        name="agent_compact",
        priority=20,
        category="delegation",
        always_visible=False,
        description=(
            "请求压缩子代理上下文。子代理是一次性跑完一个 turn 的模型：没有安全通路时"
            "明确返回 compacted=false（不假装成功）；子代理会在 step 边界按预算自动压缩，"
            "已结束的子会话不再进入模型请求，无需压缩。"
        ),
        args_model=AgentCompactArgs,
        handler=agent_compact,
        danger=DangerLevel.WRITE,
        concurrency_safe=False,
        timeout_s=30.0,
    )


def build_agent_team_tools() -> list[ToolDefinition]:
    return [
        build_agent_tree_tool(),
        build_agent_stop_tool(),
        build_agent_send_tool(),
        build_agent_compact_tool(),
    ]


__all__ = [
    "AgentCompactArgs",
    "AgentSendArgs",
    "AgentStopArgs",
    "AgentTreeArgs",
    "SessionListerLike",
    "SessionMetaView",
    "TeamRunRegistryLike",
    "build_agent_compact_tool",
    "build_agent_send_tool",
    "build_agent_stop_tool",
    "build_agent_team_tools",
    "build_agent_tree_tool",
]
