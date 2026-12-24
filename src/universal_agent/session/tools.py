"""会话互访工具：同工作区会话的只读查看、检索与经审批的发送。

边界（全部 fail-closed）：

- **仅同工作区**：目标会话的 `cwd` 规范化后必须等于当前会话的 `cwd`（Windows 大小写
  不敏感），跨工作区一律拒绝；当前会话没有 `cwd` 时所有工具都不可用。
- **防路径穿越**：`session_id` 不接受用户输入直接拼路径。先用 `store.list_meta()`
  精确匹配一个已存在的会话，再用 meta 里的 `session_id` 调 `store.load()`。
- **只读工具不写日志**；唯一写动作 `session_send` 静态声明 `DESTRUCTIVE`（R4 逐次
  确认，默认 ALLOW 也必弹审批），且真正的发送经装配层注入的 `session_send` 回调
  完成（API 宿主复用常驻会话缓存，避免同一会话两个写入者）。
- **子代理禁用**：`is_subagent` 为真时全部 `session_*` 拒绝（子代理不能互访父/兄弟
  会话）。
"""

from __future__ import annotations

import json
import os
from collections.abc import Sequence
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

from pydantic import BaseModel, Field

from universal_agent.kernel.errors import (
    ErrorCode,
    SessionError,
)
from universal_agent.kernel.ids import SessionId
from universal_agent.security.permission import DangerLevel
from universal_agent.session.events import (
    SessionEvent,
    SessionEventType,
)
from universal_agent.session.store import SessionMeta
from universal_agent.session.surface import fold_surface_nodes
from universal_agent.tool.types import (
    ToolContext,
    ToolDefinition,
    ToolOutcome,
)

# 工具输出给模型的文本上限：会话内容可能很长，超过就截断并注明，避免把父上下文撑爆。
_OUTPUT_CLIP = 8000
# session_search 扫描边界：最多扫多少个同工作区会话、每个会话最多看多少条事件。
_SEARCH_MAX_SESSIONS = 50
_SEARCH_MAX_EVENTS = 2000
_SEARCH_SNIPPET_CONTEXT = 60
_SEARCH_SNIPPET_CLIP = 160


@runtime_checkable
class SessionStoreLike(Protocol):
    """会话存储的最小只读接口（结构类型，避免工具绑死具体实现）。"""

    async def list_meta(self) -> list[SessionMeta]: ...

    async def read_meta(self, session_id: SessionId) -> SessionMeta: ...

    async def load(self, session_id: SessionId) -> list[SessionEvent]: ...


def _clip(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[: limit - 1] + "…"


def _clip_output(text: str) -> str:
    if len(text) <= _OUTPUT_CLIP:
        return text
    suffix = "…（输出过长已截断，请缩小 limit/max_chars 分段读取）"
    return text[: _OUTPUT_CLIP - len(suffix)] + suffix


def _blocked_for_subagent(ctx: ToolContext) -> ToolOutcome | None:
    if ctx.services.get("is_subagent"):
        return ToolOutcome(
            content="子代理不能访问其他会话（session_* 仅父会话可用）。",
            is_error=True,
            code=str(ErrorCode.TOOL_BLOCKED),
        )
    return None


def _norm_workspace(raw: str | None) -> str | None:
    """规范化工作区路径：空/无效 → None；resolve 后按平台统一大小写。"""
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None
    try:
        resolved = Path(text).expanduser().resolve()
    except (OSError, RuntimeError, ValueError):
        return None
    return os.path.normcase(str(resolved))


def _store(ctx: ToolContext) -> tuple[SessionStoreLike | None, ToolOutcome | None]:
    raw = ctx.services.get("session_store")
    if not isinstance(raw, SessionStoreLike):
        return None, ToolOutcome(
            content="会话存储在当前运行中不可用（未装配 session_store）。",
            is_error=True,
            code=str(ErrorCode.TOOL_BLOCKED),
        )
    return raw, None


def _no_workspace() -> ToolOutcome:
    return ToolOutcome(
        content="当前会话没有工作区信息，无法访问同工作区会话。",
        is_error=True,
        code=str(ErrorCode.TOOL_BLOCKED),
    )


async def _current_workspace(store: SessionStoreLike, ctx: ToolContext) -> str | None:
    try:
        meta = await store.read_meta(SessionId(ctx.session_id))
    except (SessionError, OSError, ValueError, KeyError):
        return None
    return _norm_workspace(getattr(meta, "cwd", None))


async def _list_metas(
    store: SessionStoreLike,
) -> tuple[list[SessionMeta] | None, ToolOutcome | None]:
    try:
        metas = list(await store.list_meta())
    except (SessionError, OSError, ValueError):
        return None, ToolOutcome(
            content="读取会话列表失败。",
            is_error=True,
            code=str(ErrorCode.TOOL_FAILED),
        )
    return metas, None


async def _load_events(
    store: SessionStoreLike, session_id: str
) -> tuple[list[SessionEvent] | None, ToolOutcome | None]:
    try:
        events = await store.load(SessionId(session_id))
    except SessionError as exc:
        return None, ToolOutcome(
            content=f"读取会话失败：{exc}",
            is_error=True,
            code=str(ErrorCode.TOOL_FAILED),
        )
    except (OSError, ValueError) as exc:
        return None, ToolOutcome(
            content=f"读取会话失败：{type(exc).__name__}: {exc}",
            is_error=True,
            code=str(ErrorCode.TOOL_FAILED),
        )
    return list(events), None


async def _resolve_peer(
    store: SessionStoreLike, ctx: ToolContext, target_session_id: str
) -> tuple[SessionMeta | None, ToolOutcome | None]:
    """把用户给的 session_id 解析成同工作区的已存在会话。

    先精确匹配 `list_meta()` 里的 `session_id`（防路径穿越），再比较规范化 cwd。
    """
    current = await _current_workspace(store, ctx)
    if current is None:
        return None, _no_workspace()
    metas, error = await _list_metas(store)
    if error is not None:
        return None, error
    assert metas is not None
    target = next((meta for meta in metas if meta.session_id == target_session_id), None)
    if target is None:
        return None, ToolOutcome(
            content=f"找不到会话 {target_session_id}。",
            is_error=True,
            code=str(ErrorCode.TOOL_NOT_FOUND),
        )
    target_ws = _norm_workspace(target.cwd)
    if target_ws is None:
        return None, ToolOutcome(
            content="目标会话没有工作区信息，禁止访问（仅允许同工作区会话）。",
            is_error=True,
            code=str(ErrorCode.TOOL_DENIED),
        )
    if target_ws != current:
        return None, ToolOutcome(
            content="目标会话属于其他工作区，禁止访问（仅允许同工作区会话）。",
            is_error=True,
            code=str(ErrorCode.TOOL_DENIED),
        )
    return target, None


def _opt_int(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value


def _event_text(event: SessionEvent) -> str:
    try:
        message = event.message()
    except SessionError:
        return ""
    text = getattr(message, "text", "")
    return text if isinstance(text, str) else ""


def _event_summary(event: SessionEvent) -> str:
    """把控制面/消息事件压成一行短摘要（≤ 200 字），供 session_history 阅读。"""
    etype = event.type
    data = event.data
    turn = _opt_int(data.get("turn"))
    step = _opt_int(data.get("step"))
    summary = str(etype)
    if etype is SessionEventType.SESSION_CREATED:
        title = data.get("title")
        summary = f"会话创建：{title or '（无标题）'}"
    elif etype is SessionEventType.TURN_START:
        permission = data.get("permission")
        suffix = f"（权限档位 {permission}）" if isinstance(permission, str) and permission else ""
        summary = f"第 {turn} 轮开始{suffix}"
    elif etype is SessionEventType.TURN_END:
        summary = f"第 {turn} 轮结束（{data.get('reason', 'unknown')}）"
    elif etype is SessionEventType.STEP_START:
        summary = f"第 {turn} 轮第 {step} 步开始"
    elif etype is SessionEventType.STEP_END:
        finish = data.get("finish")
        suffix = f"（{finish}）" if isinstance(finish, str) and finish else ""
        summary = f"第 {turn} 轮第 {step} 步结束{suffix}"
    elif etype is SessionEventType.TOOL_CALL:
        summary = f"调用工具 {data.get('name', '?')}"
    elif etype is SessionEventType.TOOL_START:
        summary = f"工具开始执行（{data.get('tool_call_id', '?')}）"
    elif etype is SessionEventType.TOOL_RESULT:
        mark = "✗" if event.tool_result_code() is not None else "✓"
        summary = f"{mark} 工具结果：{_event_text(event) or '（无文本）'}"
    elif etype is SessionEventType.USER_MESSAGE:
        summary = f"用户：{_event_text(event)}"
    elif etype is SessionEventType.ASSISTANT_MESSAGE:
        summary = f"助手：{_event_text(event)}"
    elif etype is SessionEventType.DEVELOPER_MESSAGE:
        summary = f"内部指令：{_event_text(event)}"
    elif etype is SessionEventType.SYSTEM_MESSAGE:
        summary = f"系统消息：{_event_text(event)}"
    elif etype is SessionEventType.COMPACTION:
        summary = (
            f"上下文压缩：seq {data.get('start_seq', '?')}..{data.get('end_seq', '?')}"
            f"（{data.get('before_chars', '?')}→{data.get('after_chars', '?')} 字）"
        )
    elif etype is SessionEventType.CONTEXT_TRIMMED:
        summary = (
            f"上下文裁剪：省略 {data.get('units', '?')} 组（原因 {data.get('reason', 'budget')}）"
        )
    elif etype is SessionEventType.APPROVAL_ASKED:
        summary = f"审批请求：{data.get('tool', '?')}（{data.get('danger', '?')}）"
    elif etype is SessionEventType.APPROVAL_DECIDED:
        summary = f"审批结果：{'批准' if data.get('approved') else '拒绝'}"
    elif etype is SessionEventType.TODO_UPDATE:
        todos = data.get("todos")
        count = len(todos) if isinstance(todos, list) else 0
        summary = f"计划更新（{count} 项）"
    elif etype is SessionEventType.GOAL_CHANGE:
        summary = f"目标变更：{data.get('operation', '?')}"
    elif etype is SessionEventType.LLM_RETRY:
        summary = f"模型重试第 {data.get('attempt', '?')} 次（{data.get('code', '?')}）"
    elif etype is SessionEventType.TASK_MEMORY:
        summary = f"任务记忆：{data.get('operation', 'put')} {data.get('kind', '')}"
    elif etype is SessionEventType.TASK_LIFECYCLE:
        summary = f"任务生命周期：{data.get('operation', '?')}"
    elif etype is SessionEventType.CONTEXT_DIAGNOSTIC:
        summary = f"上下文诊断：{data.get('reason') or 'ok'}"
    collapsed = " ".join(summary.split())
    return _clip(collapsed, 200)


# —— 参数模型 ——


class SessionListArgs(BaseModel):
    limit: int = Field(default=50, ge=1, le=200, description="最多返回多少个会话。")
    include_subagents: bool = Field(
        default=False, description="是否把子代理会话（parent_session 非空）也列出来。"
    )


class SessionReadArgs(BaseModel):
    session_id: str = Field(min_length=1, description="目标会话 id（同工作区）。")
    limit: int = Field(default=30, ge=1, le=200, description="只取最近多少条可见消息。")
    max_chars: int = Field(
        default=1500, ge=100, le=4000, description="单条消息文本的截断上限（字符）。"
    )


class SessionSearchArgs(BaseModel):
    query: str = Field(min_length=1, max_length=200, description="关键字（大小写不敏感子串匹配）。")
    session_id: str = Field(
        default="", description="限定在某个会话内检索；留空表示同工作区全部会话。"
    )
    limit: int = Field(default=20, ge=1, le=100, description="最多返回多少条命中。")


class SessionHistoryArgs(BaseModel):
    session_id: str = Field(min_length=1, description="目标会话 id（同工作区）。")
    limit: int = Field(default=50, ge=1, le=200, description="只取最近多少条事件。")
    event_types: list[str] | None = Field(
        default=None,
        description='只看这些事件类型（如 ["tool/call", "turn/end"]，也可写短名 "tool_call"）；留空看全部。',
    )


class SessionSendArgs(BaseModel):
    session_id: str = Field(min_length=1, description="目标会话 id（同工作区、非只读）。")
    message: str = Field(
        min_length=1,
        max_length=4000,
        description="发给目标会话的一条用户消息（会触发它运行一轮）。",
    )


# —— 工具实现 ——


def build_session_list_tool() -> ToolDefinition:
    async def session_list(ctx: ToolContext, args: SessionListArgs) -> ToolOutcome:
        blocked = _blocked_for_subagent(ctx)
        if blocked is not None:
            return blocked
        store, error = _store(ctx)
        if error is not None:
            return error
        assert store is not None
        current = await _current_workspace(store, ctx)
        if current is None:
            return _no_workspace()
        metas, error = await _list_metas(store)
        if error is not None:
            return error
        assert metas is not None
        matched = [
            meta
            for meta in metas
            if _norm_workspace(meta.cwd) == current
            and (args.include_subagents or not meta.parent_session)
        ]
        matched.sort(key=lambda meta: meta.created, reverse=True)
        selected = matched[: args.limit]
        sessions: list[dict[str, Any]] = []
        lines = [f"同工作区会话（共 {len(matched)} 个，显示 {len(selected)} 个）："]
        for meta in selected:
            is_current = meta.session_id == ctx.session_id
            flags: list[str] = []
            if meta.parent_session:
                flags.append("子会话")
            if meta.readonly:
                flags.append("只读")
            if is_current:
                flags.append("当前")
            sessions.append(
                {
                    "session_id": meta.session_id,
                    "title": meta.title,
                    "created": meta.created.isoformat(),
                    "cwd": meta.cwd,
                    "parent_session": meta.parent_session,
                    "readonly": meta.readonly,
                    "personal": meta.personal,
                    "current": is_current,
                }
            )
            suffix = f" | {' '.join(f'[{flag}]' for flag in flags)}" if flags else ""
            lines.append(
                f"- {meta.session_id} | {meta.title or '（无标题）'} | "
                f"{meta.created.isoformat(timespec='minutes')}{suffix}"
            )
        value: dict[str, Any] = {"sessions": sessions, "total": len(matched)}
        return ToolOutcome(
            content="\n".join(lines),
            is_error=False,
            value=value,
        )

    return ToolDefinition(
        name="session_list",
        priority=20,
        category="session",
        always_visible=False,
        description=(
            "列出与当前会话同一工作区的其他会话（只含元数据，不含消息正文）。"
            "默认不含子代理会话（include_subagents=true 才列出）。"
            "跨工作区的会话不会出现，也无法通过本工具访问。"
        ),
        args_model=SessionListArgs,
        handler=session_list,
        danger=DangerLevel.READ,
        concurrency_safe=True,
        timeout_s=15.0,
    )


def build_session_read_tool() -> ToolDefinition:
    async def session_read(ctx: ToolContext, args: SessionReadArgs) -> ToolOutcome:
        blocked = _blocked_for_subagent(ctx)
        if blocked is not None:
            return blocked
        store, error = _store(ctx)
        if error is not None:
            return error
        assert store is not None
        meta, error = await _resolve_peer(store, ctx, args.session_id)
        if error is not None:
            return error
        assert meta is not None
        events, error = await _load_events(store, meta.session_id)
        if error is not None:
            return error
        assert events is not None
        nodes = fold_surface_nodes(events)
        total = len(nodes)
        tail = nodes[-args.limit :]
        messages: list[dict[str, Any]] = []
        for seq, message in tail:
            raw = getattr(message, "text", "")
            text = raw if isinstance(raw, str) else ""
            truncated = len(text) > args.max_chars
            if truncated:
                text = _clip(text, args.max_chars)
            messages.append(
                {
                    "seq": seq,
                    "role": str(message.role),
                    "text": text,
                    "truncated": truncated,
                }
            )
        value: dict[str, Any] = {
            "session_id": meta.session_id,
            "title": meta.title,
            "total_messages": total,
            "messages": messages,
        }
        return ToolOutcome(
            content=_clip_output(json.dumps(value, ensure_ascii=False)),
            is_error=False,
            value=value,
        )

    return ToolDefinition(
        name="session_read",
        priority=20,
        category="session",
        always_visible=False,
        description=(
            "读取同工作区某个会话的可见消息（模型实际看到的 surface 折叠结果），"
            "只取最近 limit 条，单条超过 max_chars 会截断。可用于了解另一个会话聊到哪了。"
        ),
        args_model=SessionReadArgs,
        handler=session_read,
        danger=DangerLevel.READ,
        concurrency_safe=True,
        timeout_s=30.0,
    )


def _snippet(text: str, index: int, query_len: int) -> str:
    start = max(0, index - _SEARCH_SNIPPET_CONTEXT)
    end = min(len(text), index + query_len + _SEARCH_SNIPPET_CONTEXT)
    snippet = " ".join(text[start:end].split())
    if start > 0:
        snippet = "…" + snippet
    if end < len(text):
        snippet = snippet + "…"
    return _clip(snippet, _SEARCH_SNIPPET_CLIP)


def build_session_search_tool() -> ToolDefinition:
    async def session_search(ctx: ToolContext, args: SessionSearchArgs) -> ToolOutcome:
        blocked = _blocked_for_subagent(ctx)
        if blocked is not None:
            return blocked
        store, error = _store(ctx)
        if error is not None:
            return error
        assert store is not None
        needle = args.query.lower()
        candidates: list[SessionMeta] = []
        truncated = False
        if args.session_id:
            meta, error = await _resolve_peer(store, ctx, args.session_id)
            if error is not None:
                return error
            assert meta is not None
            candidates = [meta]
        else:
            current = await _current_workspace(store, ctx)
            if current is None:
                return _no_workspace()
            metas, error = await _list_metas(store)
            if error is not None:
                return error
            assert metas is not None
            same_ws = [meta for meta in metas if _norm_workspace(meta.cwd) == current]
            same_ws.sort(key=lambda meta: meta.created, reverse=True)
            if len(same_ws) > _SEARCH_MAX_SESSIONS:
                truncated = True
            candidates = same_ws[:_SEARCH_MAX_SESSIONS]
        matches: list[dict[str, Any]] = []
        scanned = 0
        stop = False
        for meta in candidates:
            if stop:
                break
            try:
                events = await store.load(SessionId(meta.session_id))
            except (SessionError, OSError, ValueError):
                continue
            scanned += 1
            # 先完整折叠 surface（压缩/裁剪的遮蔽区间可能引用更早的 seq，不能先截断事件），
            # 再只匹配最近 2000 条可见消息，给单会话的扫描量一个上界。
            nodes = fold_surface_nodes(events)
            if len(nodes) > _SEARCH_MAX_EVENTS:
                nodes = nodes[-_SEARCH_MAX_EVENTS:]
            for seq, message in reversed(nodes):
                role = str(message.role)
                if role not in ("user", "assistant"):
                    continue
                raw = getattr(message, "text", "")
                text = raw if isinstance(raw, str) else ""
                lowered = text.lower()
                index = lowered.find(needle)
                if index < 0:
                    continue
                matches.append(
                    {
                        "session_id": meta.session_id,
                        "title": meta.title,
                        "seq": seq,
                        "role": role,
                        "snippet": _snippet(text, index, len(args.query)),
                    }
                )
                if len(matches) > args.limit:
                    truncated = True
                    stop = True
                    break
        if len(matches) > args.limit:
            matches = matches[: args.limit]
        value: dict[str, Any] = {
            "query": args.query,
            "matches": matches,
            "scanned_sessions": scanned,
            "truncated": truncated,
        }
        return ToolOutcome(
            content=_clip_output(json.dumps(value, ensure_ascii=False)),
            is_error=False,
            value=value,
        )

    return ToolDefinition(
        name="session_search",
        priority=20,
        category="session",
        always_visible=False,
        description=(
            "在同工作区会话的可见消息里按关键字检索（大小写不敏感子串匹配），"
            "返回命中的会话、角色与上下文片段。可用 session_id 限定单个会话，"
            "留空则扫描同工作区最近 50 个会话。"
        ),
        args_model=SessionSearchArgs,
        handler=session_search,
        danger=DangerLevel.READ,
        concurrency_safe=True,
        timeout_s=60.0,
    )


def _type_matches(event_type: str, wanted: Sequence[str]) -> bool:
    """事件类型过滤：接受全名（`tool/call`）、短名（`call`）与下划线写法（`tool_call`）。"""
    full = event_type.lower()
    short = full.rsplit("/", 1)[-1]
    for item in wanted:
        candidate = item.strip().lower()
        if not candidate:
            continue
        if "/" in candidate:
            if candidate == full:
                return True
        elif candidate in (full, short) or candidate.replace("_", "/") == full:
            return True
    return False


def build_session_history_tool() -> ToolDefinition:
    async def session_history(ctx: ToolContext, args: SessionHistoryArgs) -> ToolOutcome:
        blocked = _blocked_for_subagent(ctx)
        if blocked is not None:
            return blocked
        store, error = _store(ctx)
        if error is not None:
            return error
        assert store is not None
        meta, error = await _resolve_peer(store, ctx, args.session_id)
        if error is not None:
            return error
        assert meta is not None
        events, error = await _load_events(store, meta.session_id)
        if error is not None:
            return error
        assert events is not None
        wanted = [item for item in (args.event_types or []) if item and item.strip()]
        selected = [
            event for event in events if not wanted or _type_matches(str(event.type), wanted)
        ]
        rows: list[dict[str, Any]] = []
        for event in selected[-args.limit :]:
            row: dict[str, Any] = {
                "seq": event.seq,
                "type": str(event.type),
                "summary": _event_summary(event),
            }
            turn = _opt_int(event.data.get("turn"))
            step = _opt_int(event.data.get("step"))
            if turn is not None:
                row["turn"] = turn
            if step is not None:
                row["step"] = step
            rows.append(row)
        value: dict[str, Any] = {
            "session_id": meta.session_id,
            "title": meta.title,
            "total_events": len(events),
            "events": rows,
        }
        return ToolOutcome(
            content=_clip_output(json.dumps(value, ensure_ascii=False)),
            is_error=False,
            value=value,
        )

    return ToolDefinition(
        name="session_history",
        priority=20,
        category="session",
        always_visible=False,
        description=(
            "读同工作区某个会话的事件时间线摘要（轮次/步骤/工具调用/审批等控制面事件），"
            "只取最近 limit 条，可用 event_types 过滤（如 tool/call、turn/end）。"
        ),
        args_model=SessionHistoryArgs,
        handler=session_history,
        danger=DangerLevel.READ,
        concurrency_safe=True,
        timeout_s=30.0,
    )


def _send_error(code: str) -> str:
    return {
        "busy": "目标会话正在运行，请稍后再发。",
        "workspace_mismatch": "目标会话属于其他工作区，禁止发送（仅允许同工作区会话）。",
        "not_found": "目标会话不存在。",
        "readonly": "只读子代理会话不能接收消息。",
        "unavailable": "会话发送在当前运行中不可用（未装配发送通道）。",
    }.get(code, f"发送失败：{code or 'unknown'}")


def _send_error_code(code: str) -> str:
    if code == "workspace_mismatch" or code == "readonly":
        return str(ErrorCode.TOOL_DENIED)
    if code == "not_found":
        return str(ErrorCode.TOOL_NOT_FOUND)
    if code == "unavailable":
        return str(ErrorCode.TOOL_BLOCKED)
    return str(ErrorCode.TOOL_FAILED)


def build_session_send_tool() -> ToolDefinition:
    async def session_send(ctx: ToolContext, args: SessionSendArgs) -> ToolOutcome:
        blocked = _blocked_for_subagent(ctx)
        if blocked is not None:
            return blocked
        store, error = _store(ctx)
        if error is not None:
            return error
        assert store is not None
        if args.session_id == ctx.session_id:
            return ToolOutcome(
                content="不能给自己发消息，直接在当前对话继续即可。",
                is_error=True,
                code=str(ErrorCode.TOOL_DENIED),
            )
        meta, error = await _resolve_peer(store, ctx, args.session_id)
        if error is not None:
            return error
        assert meta is not None
        if meta.readonly:
            return ToolOutcome(
                content="只读子代理会话不能接收消息。",
                is_error=True,
                code=str(ErrorCode.TOOL_DENIED),
            )
        sender = ctx.services.get("session_send")
        if not callable(sender):
            return ToolOutcome(
                content="会话发送在当前运行中不可用（未装配发送通道）。",
                is_error=True,
                code=str(ErrorCode.TOOL_BLOCKED),
            )
        try:
            result = await sender(meta.session_id, args.message, from_session=ctx.session_id)
        except Exception as exc:  # 发送通路异常不向工具层泄漏堆栈，如实回错
            return ToolOutcome(
                content=f"发送失败：{type(exc).__name__}: {exc}",
                is_error=True,
                code=str(ErrorCode.TOOL_FAILED),
            )
        payload = result if isinstance(result, dict) else {}
        if payload.get("ok"):
            reason = str(payload.get("reason") or "completed")
            reply = payload.get("text")
            reply_text = reply[:500] if isinstance(reply, str) else ""
            value: dict[str, Any] = {
                "ok": True,
                "session_id": meta.session_id,
                "reason": reason,
                "text": reply_text,
            }
            head = f"已向会话 {meta.session_id} 发送消息并运行一轮（reason={reason}）。"
            body = f"\n回复摘要：{reply_text}" if reply_text else ""
            return ToolOutcome(content=head + body, is_error=False, value=value)
        code = str(payload.get("error") or "unknown")
        return ToolOutcome(
            content=_send_error(code),
            is_error=True,
            code=_send_error_code(code),
            value={"ok": False, "session_id": meta.session_id, "error": code},
        )

    return ToolDefinition(
        name="session_send",
        priority=20,
        category="session",
        always_visible=False,
        description=(
            "经用户审批后，向同一工作区的另一个会话发送一条用户消息并让它运行一轮。"
            "会消耗模型调用，且目标会话正在运行时会被拒绝（busy）；"
            "不能给自己发、不能跨工作区、不能发给只读子代理会话。"
            "【审批】每次调用都会请求确认（R4），不会自动放行。"
        ),
        args_model=SessionSendArgs,
        handler=session_send,
        # R4：静态 DESTRUCTIVE，默认 ALLOW 也必弹审批，拒绝/超时/无审批器 fail-closed。
        danger=DangerLevel.DESTRUCTIVE,
        concurrency_safe=False,
        timeout_s=1800.0,
    )


def build_session_tools() -> list[ToolDefinition]:
    return [
        build_session_list_tool(),
        build_session_read_tool(),
        build_session_search_tool(),
        build_session_history_tool(),
        build_session_send_tool(),
    ]


__all__ = [
    "SessionHistoryArgs",
    "SessionListArgs",
    "SessionReadArgs",
    "SessionSearchArgs",
    "SessionSendArgs",
    "SessionStoreLike",
    "build_session_history_tool",
    "build_session_list_tool",
    "build_session_read_tool",
    "build_session_search_tool",
    "build_session_send_tool",
    "build_session_tools",
]
