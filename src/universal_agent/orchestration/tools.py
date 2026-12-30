"""编排域的内置工具：让内置 Agent（尤其是群聊里的 `builtin:amo`）驱动编排。

分两组，都只读写编排台账（SQLite），不直接写工作区文件，也不直接派发/唤醒：

- **worker 侧**（绑定到一次派发，`ctx.services["orchestration_dispatch"]` 由 API 宿主
  在内置参与者被派发为 worker 时注入）：
  - `orchestration_report`：收尾上报并结算（等价 `ua orchestration report`）；
  - `orchestration_ask`：中途提问并阻塞等待答复（等价 `ua orchestration ask`）；
  - `orchestration_check`：读取收件箱（等价 `ua orchestration check`）；
  - `orchestration_send`：给协调者/群组/同运行派发发消息（等价 `ua orchestration send`）。
- **协调者侧**（群聊会话里的顶层内置成员）：
  - `orchestration_task_create`：新建编排任务（可带 assignee，监督器自动派发）；
  - `orchestration_status`：查看当前运行的任务/派发/提问/消息；
  - `orchestration_message_send`：发消息；`reply_to` 指向待答提问的提问消息时自动答复；
  - `orchestration_answer`：直接答复 worker 的待答提问。

**为什么全部 `danger=READ`**：`builtin:amo` 以 `PermissionMode.READONLY` 运行，真正的
副作用（派发 worker、唤醒等待者）由接口层的监督器/唤醒循环在下一 tick 执行；工具只写
编排台账，与 `ask_user` / `task_batch_status` 同一先例。分层上本模块只依赖
`orchestration` 自身、`kernel` / `security` / `tool` / `session` / `model`，
不 import `agenthub` / `interfaces` / `bootstrap`（架构 RANK 约束）。
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Mapping, Sequence
from typing import Any, Literal, Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field

from universal_agent.kernel.cancel import Cancelled
from universal_agent.kernel.errors import ErrorCode
from universal_agent.model.types import JsonValue
from universal_agent.orchestration.core import (
    ADDRESS_ALL,
    OrchestrationError,
    WorkerReport,
    is_coordinator_address,
    parse_message_address,
)
from universal_agent.orchestration.store import OrchestrationStore
from universal_agent.security.permission import DangerLevel
from universal_agent.tool.types import ToolContext, ToolDefinition, ToolOutcome

ORCH_TOOL_CATEGORY = "orchestration"
_ORCH_TOOL_PRIORITY = 8
_ASK_POLL_INTERVAL_S = 0.25
# ask 工具内部可等满参数上限（1800s）再加余量；工具总超时必须 ≥ 这个值。
_ASK_TOOL_TIMEOUT_S = 1900.0
_DEFAULT_TOOL_TIMEOUT_S = 30.0

_WORKER_ONLY = (
    "当前不在编排派发中：orchestration_report / orchestration_ask / "
    "orchestration_check / orchestration_send 只能在内置 Agent 被派发为 worker 时调用"
)
_COORDINATOR_ONLY = "编排管理工具只在群聊会话的顶层对话中可用：请先在群聊里建任务/派发/发消息"
_SUBAGENT_BLOCKED = "子代理不能驱动编排，请在主会话（群聊）中操作"


@runtime_checkable
class _SessionMetaReader(Protocol):
    """会话存储的最小读取面（duck-typed，避免跨域 import session.store）。"""

    async def read_meta(self, session_id: Any) -> Any: ...


def _blocked(content: str) -> ToolOutcome:
    return ToolOutcome(content=content, is_error=True, code=str(ErrorCode.TOOL_BLOCKED))


def _failed(content: str, *, value: Any = None) -> ToolOutcome:
    return ToolOutcome(content=content, is_error=True, code=str(ErrorCode.TOOL_FAILED), value=value)


def _invalid(content: str) -> ToolOutcome:
    return ToolOutcome(content=content, is_error=True, code=str(ErrorCode.TOOL_INVALID_ARGUMENTS))


def _not_found(content: str) -> ToolOutcome:
    return ToolOutcome(content=content, is_error=True, code=str(ErrorCode.TOOL_NOT_FOUND))


def _orch_error(exc: OrchestrationError) -> ToolOutcome:
    code = str(exc.code or "")
    if code.endswith("_NOT_FOUND"):
        error_code = ErrorCode.TOOL_NOT_FOUND
    elif code.startswith("INVALID_"):
        error_code = ErrorCode.TOOL_INVALID_ARGUMENTS
    else:
        error_code = ErrorCode.TOOL_FAILED
    return ToolOutcome(
        content=f"编排操作失败（{code}）：{exc.message}",
        is_error=True,
        code=str(error_code),
        value={"orchestration_code": code, "status": exc.status},
    )


def _store(ctx: ToolContext) -> tuple[OrchestrationStore | None, ToolOutcome | None]:
    raw = ctx.services.get("orchestration")
    if not isinstance(raw, OrchestrationStore):
        return None, _blocked("编排服务没有装配（当前运行不支持 orchestration_* 工具）")
    return raw, None


def _dispatch_binding(ctx: ToolContext) -> dict[str, object] | None:
    raw = ctx.services.get("orchestration_dispatch")
    if not isinstance(raw, Mapping):
        return None
    dispatch_id = raw.get("dispatch_id")
    if not isinstance(dispatch_id, str) or not dispatch_id.strip():
        return None
    return {str(key): value for key, value in raw.items()}


def _worker_binding(
    ctx: ToolContext,
) -> tuple[OrchestrationStore | None, dict[str, object] | None, ToolOutcome | None]:
    store, error = _store(ctx)
    if error is not None:
        return None, None, error
    binding = _dispatch_binding(ctx)
    if binding is None:
        return None, None, _blocked(_WORKER_ONLY)
    return store, binding, None


async def _coordinator_context(
    ctx: ToolContext,
) -> tuple[OrchestrationStore | None, str, Any, ToolOutcome | None]:
    """解析协调者上下文：返回 (台账, 群聊会话 id, 群聊 meta, 错误)。

    内置参与者（`builtin:amo`）在群聊轮次中运行在**输出子会话**里（`kind=chat`、
    `parent_session=群聊 id`），编排台账仍挂在群聊会话上。所以本会话不是群聊时，
    再看它的父会话：父会话是群聊则用父会话的 id 与参与者表操作编排。
    """
    store, error = _store(ctx)
    if error is not None:
        return None, "", None, error
    if ctx.services.get("is_subagent"):
        return None, "", None, _blocked(_SUBAGENT_BLOCKED)
    raw_store = ctx.services.get("session_store")
    if not isinstance(raw_store, _SessionMetaReader):
        return None, "", None, _blocked("当前运行没有会话存储，无法确认群聊上下文")
    try:
        meta = await raw_store.read_meta(ctx.session_id)
    except Exception as exc:
        return None, "", None, _blocked(f"当前会话不可用：{type(exc).__name__}: {exc}")
    if getattr(meta, "kind", "chat") == "group":
        return store, ctx.session_id, meta, None
    parent = getattr(meta, "parent_session", None)
    if isinstance(parent, str) and parent:
        try:
            parent_meta = await raw_store.read_meta(parent)
        except Exception:
            parent_meta = None
        if parent_meta is not None and getattr(parent_meta, "kind", "chat") == "group":
            return store, parent, parent_meta, None
    return None, "", None, _blocked(_COORDINATOR_ONLY)


# —— 参与者引用解析（与 agenthub.group.resolve_participant_ref 同语义） ——
# 编排域 RANK(9) 不能 import agenthub(10)，这里按参与者对象 duck-typed 复刻匹配规则：
# 完整 id 优先，其次大小写不敏感地命中 {agent_id, `:` 后后缀, name, 去空格 name}。


def _participant_id(participant: Any) -> str:
    return str(getattr(participant, "agent_id", "") or "")


def _participant_tokens(participant: Any) -> set[str]:
    agent_id = _participant_id(participant)
    name = str(getattr(participant, "name", "") or "")
    tokens = {agent_id.lower(), name.strip().lower(), name.replace(" ", "").lower()}
    if ":" in agent_id:
        tokens.add(agent_id.split(":", 1)[1].strip().lower())
    tokens.discard("")
    return tokens


def _resolve_participant(participants: Sequence[Any], ref: str) -> str | None:
    raw = ref.strip()
    if not raw:
        return None
    for participant in participants:
        agent_id = _participant_id(participant)
        if agent_id and raw == agent_id:
            return agent_id
    lowered = raw.lower()
    for participant in participants:
        agent_id = _participant_id(participant)
        if agent_id and lowered in _participant_tokens(participant):
            return agent_id
    return None


def _participant_choices(participants: Sequence[Any]) -> str:
    ids = [_participant_id(item) for item in participants]
    return "、".join(part for part in ids if part) or "（无参与者）"


def _question_id_of(message: Mapping[str, Any]) -> str:
    if str(message.get("type") or "") != "question":
        return ""
    payload = message.get("payload")
    if not isinstance(payload, Mapping):
        return ""
    raw = payload.get("question_id")
    return raw if isinstance(raw, str) and raw else ""


# —— 参数模型 ——


class OrchestrationReportArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    outcome: Literal["succeeded", "failed", "blocked"] = Field(
        description="收尾结果：succeeded（完成）/ failed（失败）/ blocked（受阻）"
    )
    summary: str = Field(default="", max_length=4000, description="一句话结论（可选）")
    files: list[str] = Field(
        default_factory=list, max_length=64, description="产出/改动文件路径列表（可选）"
    )


class OrchestrationAskArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    question: str = Field(min_length=1, max_length=2000, description="要向协调者确认的问题")
    options: list[str] = Field(
        default_factory=list, max_length=8, description="候选选项（可选，最多 8 个）"
    )
    timeout_s: int = Field(
        default=300, ge=5, le=1800, description="等待答复的超时秒数（5–1800，默认 300）"
    )


class OrchestrationCheckArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    peek: bool = Field(default=False, description="只看不标记已读（true 时不写已读回执）")
    ack: bool = Field(default=False, description="读取后同时确认收到（ack 回执）")
    limit: int = Field(default=50, ge=1, le=200, description="最多返回条数（1–200，默认 50）")


class OrchestrationSendArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    subject: str = Field(min_length=1, max_length=200, description="消息主题（一句话）")
    body: str = Field(default="", max_length=8000, description="消息正文")
    to: str = Field(
        default="",
        description=(
            "收件地址（可选，留空发协调者）：协调者地址 / run:<id> / dispatch:<id> / "
            "@all / 同运行参与者"
        ),
    )
    type: str = Field(
        default="status",
        description="消息类型（默认 status；进展用 status、升级用 escalation；收尾请用 report 而不是消息）",
    )
    reply_to: str | None = Field(default=None, description="线程回复的消息 id（可选）")


class OrchestrationTaskCreateArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    spec: str = Field(
        min_length=1, max_length=8000, description="任务说明（worker 拿到的任务文本）"
    )
    title: str = Field(default="", max_length=120, description="任务标题（可选）")
    task_id: str | None = Field(
        default=None, description="自定义任务 id（可选；字母数字下划线连字符，最长 48）"
    )
    deps: list[str] = Field(
        default_factory=list,
        max_length=32,
        description="依赖的任务 id 列表（全部完成后任务才就绪）",
    )
    assignee: str = Field(
        default="",
        description="负责人参与者引用（参与者 id 或名称，如 cli:codex / codex）；填了监督器会自动派发",
    )
    parent_id: str | None = Field(default=None, description="父任务 id（可选）")


class OrchestrationStatusArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    include_messages: bool = Field(default=True, description="是否列出最近消息（默认 true）")
    message_limit: int = Field(
        default=20, ge=0, le=100, description="最多列出最近消息条数（0–100，默认 20）"
    )


class OrchestrationMessageSendArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    subject: str = Field(min_length=1, max_length=200, description="消息主题（一句话）")
    body: str = Field(default="", max_length=8000, description="消息正文")
    to: str = Field(
        default="",
        description=(
            "收件地址：留空发整个编排运行（群组）；可为参与者引用/id、run:<id>、"
            "dispatch:<id>、@all 或协调者地址"
        ),
    )
    type: str = Field(
        default="status",
        description="消息类型（默认 status；worker_done 不能发群组地址）",
    )
    reply_to: str | None = Field(
        default=None,
        description=(
            "线程回复的消息 id（可选）；若指向待答提问的提问消息，正文/主题将自动作为答复并唤醒 worker"
        ),
    )


class OrchestrationAnswerArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    question_id: str = Field(min_length=1, max_length=64, description="待答提问 id（如 q_...）")
    answer: str = Field(min_length=1, max_length=8000, description="答复内容")


# —— worker 工具实现 ——


async def _orchestration_report(ctx: ToolContext, args: OrchestrationReportArgs) -> ToolOutcome:
    store, binding, error = _worker_binding(ctx)
    if error is not None:
        return error
    assert store is not None and binding is not None
    dispatch_id = str(binding["dispatch_id"])
    files = tuple(item.strip() for item in args.files if item.strip())
    try:
        settled = store.submit_report(
            dispatch_id,
            WorkerReport(outcome=args.outcome, summary=args.summary.strip(), files=files),
        )
    except OrchestrationError as exc:
        if exc.code == "DISPATCH_ALREADY_SETTLED":
            return ToolOutcome(
                content=(
                    f"本次派发（{dispatch_id}）已结算（先到者生效），上报不再生效；"
                    "无需重复上报，直接给出最终答复即可。"
                ),
                is_error=True,
                code=str(ErrorCode.TOOL_FAILED),
                value={"dispatch_id": dispatch_id, "settled": False, "reason": "already_settled"},
            )
        return _orch_error(exc)
    except Exception as exc:
        return _failed(f"编排上报失败：{type(exc).__name__}: {exc}")
    dispatch = settled.get("dispatch") or {}
    task = settled.get("task") or {}
    task_status = str(task.get("status") or "")
    hint = "写任务已回到 ready，等待评审。" if task_status == "ready" else ""
    return ToolOutcome(
        content=(
            f"已上报并结算派发 {dispatch_id}（outcome={args.outcome}，任务 {task.get('id', '')} "
            f"status={task_status}）。{hint}收尾已生效，无需再写末尾收尾块。"
        ),
        value={
            "settled": bool(settled.get("settled", True)),
            "dispatch_id": dispatch_id,
            "dispatch_status": str(dispatch.get("status") or ""),
            "task_id": str(task.get("id") or ""),
            "task_status": task_status,
            "outcome": args.outcome,
        },
    )


async def _orchestration_ask(ctx: ToolContext, args: OrchestrationAskArgs) -> ToolOutcome:
    store, binding, error = _worker_binding(ctx)
    if error is not None:
        return error
    assert store is not None and binding is not None
    dispatch_id = str(binding["dispatch_id"])
    participant = str(binding.get("participant") or "")
    try:
        question = store.ask_question(
            dispatch_id,
            args.question,
            options=args.options,
            asked_by=participant or None,
        )
    except OrchestrationError as exc:
        return _orch_error(exc)
    except Exception as exc:
        return _failed(f"提交提问失败：{type(exc).__name__}: {exc}")
    question_id = str(question.get("id") or "")
    deadline = time.monotonic() + float(args.timeout_s)
    while True:
        current = store.get_question(question_id)
        if current is None:
            return _failed(f"提问 {question_id} 已不存在")
        status = str(current.get("status") or "")
        if status == "answered":
            answer = str(current.get("answer") or "")
            answered_by = str(current.get("answered_by") or "")
            return ToolOutcome(
                content=(
                    f"已收到答复（提问 {question_id}，答复人 {answered_by or '协调者'}）：{answer}\n"
                    "可据此继续本次任务；收尾仍用 orchestration_report 或末尾收尾块。"
                ),
                value={
                    "question_id": question_id,
                    "status": "answered",
                    "answer": answer,
                    "answered_by": answered_by,
                },
            )
        if status != "pending":
            return ToolOutcome(
                content=f"提问 {question_id} 已作废（status={status}，派发可能已被结算）。",
                is_error=True,
                code=str(ErrorCode.TOOL_FAILED),
                value={"question_id": question_id, "status": status},
            )
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return ToolOutcome(
                content=(
                    f"等待答复超时（{args.timeout_s}s，提问 {question_id}）。问题仍待答、派发保持 "
                    "waiting：本轮可先收尾（收尾块/报告），答复到达后监督器会唤醒你继续同一任务。"
                ),
                value={"question_id": question_id, "status": "pending", "timed_out": True},
            )
        delay = min(_ASK_POLL_INTERVAL_S, remaining)
        try:
            if ctx.cancel is not None:
                await ctx.cancel.sleep(delay)
            else:
                await asyncio.sleep(delay)
        except Cancelled:
            return ToolOutcome(
                content=f"等待答复已取消（提问 {question_id} 仍未答复）。",
                is_error=True,
                code=str(ErrorCode.TOOL_FAILED),
                value={"question_id": question_id, "status": "pending", "cancelled": True},
            )


async def _orchestration_check(ctx: ToolContext, args: OrchestrationCheckArgs) -> ToolOutcome:
    store, binding, error = _worker_binding(ctx)
    if error is not None:
        return error
    assert store is not None and binding is not None
    dispatch_id = str(binding["dispatch_id"])
    try:
        dispatch = store.get_dispatch(dispatch_id)
        if dispatch is None:
            return _not_found(f"未知派发：{dispatch_id}")
        run_id = str(dispatch.get("run_id") or "")
        run = store.get_run(run_id)
        if run is None:
            return _not_found(f"未知运行：{run_id}")
        reader = f"dispatch:{dispatch_id}"
        member = str(dispatch.get("participant") or "")
        messages = store.inbox(
            str(run["id"]),
            reader,
            participant=member or None,
            dispatch_id=dispatch_id,
            aliases=(member,) if member else (),
            mark_read=not args.peek,
            limit=args.limit,
        )
        acknowledged: list[JsonValue] = []
        if args.ack and not args.peek:
            for message in messages:
                message_id = str(message.get("id") or "")
                store.mark_message_read(message_id, reader, ack=True)
                acknowledged.append(message_id)
    except OrchestrationError as exc:
        return _orch_error(exc)
    except Exception as exc:
        return _failed(f"读取收件箱失败：{type(exc).__name__}: {exc}")
    if not messages:
        content = f"收件箱为空（派发 {dispatch_id}）。"
    else:
        flags: list[str] = []
        flags.append("未标记已读" if args.peek else "已标记已读")
        if acknowledged:
            flags.append("已确认收到")
        lines = [f"派发 {dispatch_id} 收件箱共 {len(messages)} 条（{'，'.join(flags)}）："]
        for message in messages:
            body = str(message.get("body") or "").strip()
            preview = body[:200].replace("\n", " ")
            entry = (
                f"- [{message.get('type')}] {message.get('id')} "
                f"from={message.get('from')} subject={message.get('subject')}"
            )
            if preview:
                entry += f"\n  {preview}"
            lines.append(entry)
        content = "\n".join(lines)
    return ToolOutcome(
        content=content,
        value={
            "dispatch_id": dispatch_id,
            "reader": f"dispatch:{dispatch_id}",
            "count": len(messages),
            "acknowledged": acknowledged,
            "messages": [
                {
                    "id": str(item.get("id") or ""),
                    "type": str(item.get("type") or ""),
                    "from": str(item.get("from") or ""),
                    "to": str(item.get("to") or ""),
                    "subject": str(item.get("subject") or ""),
                    "body": str(item.get("body") or ""),
                    "reply_to": item.get("reply_to"),
                    "created_at": str(item.get("created_at") or ""),
                }
                for item in messages
            ],
        },
    )


async def _orchestration_send(ctx: ToolContext, args: OrchestrationSendArgs) -> ToolOutcome:
    store, binding, error = _worker_binding(ctx)
    if error is not None:
        return error
    assert store is not None and binding is not None
    dispatch_id = str(binding["dispatch_id"])
    try:
        dispatch = store.get_dispatch(dispatch_id)
        if dispatch is None:
            return _not_found(f"未知派发：{dispatch_id}")
        if dispatch.get("status") not in ("dispatched", "waiting"):
            return _failed(f"派发 {dispatch_id} 已结算（{dispatch.get('status')}），不能再发消息。")
        run_id = str(dispatch.get("run_id") or "")
        run = store.get_run(run_id)
        if run is None:
            return _not_found(f"未知运行：{run_id}")
        coordinator = str(run.get("coordinator") or "user")
        raw_to = args.to.strip()
        if raw_to:
            parsed = parse_message_address(raw_to, run_id=str(run["id"]))
            if parsed.kind == "all":
                target = ADDRESS_ALL
            elif parsed.kind == "run":
                if parsed.value != str(run["id"]):
                    return _not_found(f"未知运行：{parsed.value}")
                target = parsed.canonical
            elif parsed.kind == "dispatch":
                other = store.get_dispatch(parsed.value)
                if other is None or str(other.get("run_id") or "") != str(run["id"]):
                    return _not_found(f"未知派发：{parsed.value}")
                if other.get("status") not in ("dispatched", "waiting"):
                    return _failed(
                        f"目标派发 {parsed.value} 已结算（{other.get('status')}），不能接收消息。"
                    )
                target = parsed.canonical
            elif is_coordinator_address(parsed.value, coordinator):
                target = coordinator
            else:
                peers = {
                    str(item.get("participant") or "")
                    for item in store.list_dispatches(str(run["id"]))
                }
                if parsed.value in peers:
                    target = parsed.value
                else:
                    return _invalid(
                        "worker 通道只支持 run:<id> / dispatch:<id> / @all / 同运行参与者 / "
                        f"协调者地址：{parsed.value}"
                    )
        else:
            target = coordinator
        message = store.send_message(
            str(dispatch["session_id"]),
            subject=args.subject,
            body=args.body,
            to_addr=target,
            message_type=args.type,
            from_addr=str(dispatch.get("participant") or ""),
            reply_to=args.reply_to,
            payload={"dispatch_id": dispatch_id, "task_id": dispatch.get("task_id")},
        )
    except OrchestrationError as exc:
        return _orch_error(exc)
    except Exception as exc:
        return _failed(f"发送消息失败：{type(exc).__name__}: {exc}")
    return ToolOutcome(
        content=(
            f"已发送消息 {message.get('id')}（type={message.get('type')}，to={message.get('to')}）。"
            "收尾仍用 orchestration_report 或末尾收尾块，不要把收尾当消息发。"
        ),
        value={"message": message},
    )


# —— 协调者工具实现 ——


async def _orchestration_task_create(
    ctx: ToolContext, args: OrchestrationTaskCreateArgs
) -> ToolOutcome:
    store, group_session_id, meta, error = await _coordinator_context(ctx)
    if error is not None:
        return error
    assert store is not None and meta is not None
    participants = list(getattr(meta, "participants", None) or [])
    assignee = args.assignee.strip()
    if assignee:
        resolved = _resolve_participant(participants, assignee)
        if resolved is None:
            return _invalid(f"未知参与者：{assignee}（可选：{_participant_choices(participants)}）")
        assignee = resolved
    spec = args.spec.strip()
    try:
        run = store.ensure_run(group_session_id, objective=spec)
        task = store.create_task(
            str(run["id"]),
            spec,
            task_id=(args.task_id.strip() or None) if args.task_id else None,
            title=(args.title.strip() or None) if args.title else None,
            parent_id=(args.parent_id.strip() or None) if args.parent_id else None,
            deps=args.deps,
            assignee=assignee or None,
        )
    except OrchestrationError as exc:
        return _orch_error(exc)
    except Exception as exc:
        return _failed(f"创建任务失败：{type(exc).__name__}: {exc}")
    status = str(task.get("status") or "")
    hint = (
        f"已指派给 {assignee}：任务就绪后监督器会自动派发并跟踪；用 orchestration_status 查看进度。"
        if assignee
        else "尚未指派负责人：设置 assignee 后监督器才会自动派发（或由人工派发）。"
    )
    return ToolOutcome(
        content=f"已创建任务 {task.get('id')}（status={status}，run={run.get('id')}）。{hint}",
        value={
            "run": {
                "id": str(run.get("id") or ""),
                "status": str(run.get("status") or ""),
                "objective": str(run.get("objective") or ""),
            },
            "task": task,
        },
    )


async def _orchestration_status(ctx: ToolContext, args: OrchestrationStatusArgs) -> ToolOutcome:
    store, group_session_id, meta, error = await _coordinator_context(ctx)
    if error is not None:
        return error
    assert store is not None and meta is not None
    try:
        view = store.run_view(
            group_session_id,
            message_limit=max(1, args.message_limit) if args.include_messages else 1,
        )
    except Exception as exc:
        return _failed(f"读取编排状态失败：{type(exc).__name__}: {exc}")
    run = view.get("run")
    if not isinstance(run, Mapping):
        return ToolOutcome(
            content="当前会话还没有编排运行（还没有创建任务、派发或消息）。",
            value={"run": None, "tasks": [], "gates": [], "questions": [], "messages": []},
        )
    lines = [
        f"编排运行 {run.get('id')}（status={run.get('status')}）：{run.get('objective') or ''}".rstrip()
    ]
    tasks = view.get("tasks") or []
    if tasks:
        lines.append("任务：")
        for raw_task in tasks:
            task = raw_task if isinstance(raw_task, Mapping) else {}
            dispatches = task.get("dispatches") or []
            title = str(task.get("title") or "").strip()
            entry = (
                f"- {task.get('id')} [{task.get('status')}] assignee={task.get('assignee') or '-'}"
            )
            if title:
                entry += f" {title}"
            if isinstance(dispatches, list) and dispatches:
                last = dispatches[-1] if isinstance(dispatches[-1], Mapping) else {}
                entry += f" · dispatch={last.get('id')}({last.get('status')})"
                if last.get("outcome"):
                    entry += f"/{last.get('outcome')}"
            lines.append(entry)
    else:
        lines.append("暂无任务。")
    questions = view.get("questions") or []
    pending_questions = [
        item for item in questions if isinstance(item, Mapping) and item.get("status") == "pending"
    ]
    if pending_questions:
        lines.append("待答提问（可用 orchestration_answer 或 reply_to 答复）：")
        for item in pending_questions:
            lines.append(
                f"- {item.get('id')} dispatch={item.get('dispatch_id')}："
                f"{str(item.get('question') or '')[:100]}"
            )
    gates = view.get("gates") or []
    pending_gates = [
        item for item in gates if isinstance(item, Mapping) and item.get("status") == "pending"
    ]
    if pending_gates:
        lines.append("待决门禁：")
        for item in pending_gates:
            lines.append(
                f"- {item.get('id')} task={item.get('task_id')}："
                f"{str(item.get('question') or '')[:100]}"
            )
    messages = view.get("messages") or []
    if args.include_messages and messages:
        lines.append(f"最近消息（{len(messages)} 条）：")
        for raw_message in messages:
            message = raw_message if isinstance(raw_message, Mapping) else {}
            lines.append(
                f"- [{message.get('type')}] {message.get('id')} "
                f"from={message.get('from')} to={message.get('to')} "
                f"subject={message.get('subject')}"
            )
    return ToolOutcome(
        content="\n".join(lines),
        value={
            "run": dict(run),
            "tasks": tasks,
            "gates": gates,
            "questions": questions,
            "messages": messages if args.include_messages else [],
        },
    )


async def _orchestration_message_send(
    ctx: ToolContext, args: OrchestrationMessageSendArgs
) -> ToolOutcome:
    store, group_session_id, meta, error = await _coordinator_context(ctx)
    if error is not None:
        return error
    assert store is not None and meta is not None
    participants = list(getattr(meta, "participants", None) or [])
    session_id = group_session_id
    try:
        run = store.latest_run(session_id)
        coordinator = str(run.get("coordinator") or "user") if run is not None else "user"
        raw_to = args.to.strip()
        canonical = ""
        dispatch: dict[str, Any] | None = None
        group_target = not raw_to
        if raw_to:
            parsed = parse_message_address(
                raw_to, run_id=str(run["id"]) if run is not None else None
            )
            if parsed.kind in ("run", "all"):
                if run is None:
                    return _not_found("当前会话还没有编排运行（未知运行）")
                if parsed.kind == "run" and parsed.value != str(run["id"]):
                    return _not_found(f"未知运行：{parsed.value}")
                group_target = True
                canonical = str(parsed.canonical or ADDRESS_ALL)
            elif parsed.kind == "dispatch":
                if run is None:
                    return _not_found(f"未知派发：{parsed.value}")
                found = store.get_dispatch(parsed.value)
                if found is None or str(found.get("run_id") or "") != str(run["id"]):
                    return _not_found(f"未知派发：{parsed.value}")
                if found.get("status") not in ("dispatched", "waiting"):
                    return _failed(
                        f"派发 {parsed.value} 已结算（{found.get('status')}），不能再投递消息。"
                    )
                dispatch = found
                canonical = str(parsed.canonical)
            elif run is not None and is_coordinator_address(parsed.value, coordinator):
                canonical = coordinator
            else:
                resolved = _resolve_participant(participants, parsed.value)
                if resolved is None:
                    return _invalid(f"无法解析收件人地址：{parsed.value}")
                canonical = resolved
        if group_target and args.type == "worker_done":
            return _invalid("worker_done 不能发给群组地址")
        if args.reply_to:
            run_id = str(run["id"]) if run is not None else ""
            parent = store.get_message(args.reply_to)
            if parent is None or not run_id or str(parent.get("run_id") or "") != run_id:
                return _not_found(f"被回复的消息不存在：{args.reply_to}")
            question_id = _question_id_of(parent)
            if question_id:
                question = store.get_question(question_id)
                if question is not None and question.get("status") == "pending":
                    if dispatch is not None and str(dispatch.get("id")) != str(
                        question.get("dispatch_id")
                    ):
                        return _invalid("回复的提问不属于该派发，不能自动答复")
                    answer_text = args.body.strip() or args.subject.strip()
                    answered = store.answer_question(
                        question_id, answer_text, answered_by=coordinator
                    )
                    answered_dispatch = answered.get("dispatch") or {}
                    return ToolOutcome(
                        content=(
                            f"已作为提问 {question_id} 的答复记录（答复进入派发 "
                            f"{answered_dispatch.get('id')} 的收件箱）。该派发当前 "
                            f"status={answered_dispatch.get('status')}；若它正在等待答复，"
                            "监督器/唤醒循环会尽快唤醒它继续任务。"
                        ),
                        value={
                            "auto_answered": question_id,
                            "question": answered.get("question"),
                            "dispatch": answered_dispatch,
                            "task": answered.get("task"),
                            "message": answered.get("message"),
                        },
                    )
        message = store.send_message(
            session_id,
            subject=args.subject,
            body=args.body,
            to_addr=canonical,
            message_type=args.type,
            from_addr=coordinator,
            reply_to=args.reply_to,
            payload=(
                {"dispatch_id": str(dispatch["id"]), "participant": dispatch.get("participant")}
                if dispatch is not None
                else None
            ),
        )
        hint = ""
        if dispatch is not None and dispatch.get("status") == "waiting":
            latest = store.latest_question_for_dispatch(str(dispatch["id"]))
            if latest is None or latest.get("status") != "pending":
                hint = "目标派发处于 waiting 且没有待决提问：监督器会唤醒它并投递该消息。"
            else:
                hint = (
                    "目标派发仍有待决提问：需先答复该提问（reply_to 或 orchestration_answer），"
                    "答复时一并唤醒并投递消息。"
                )
    except OrchestrationError as exc:
        return _orch_error(exc)
    except Exception as exc:
        return _failed(f"发送编排消息失败：{type(exc).__name__}: {exc}")
    return ToolOutcome(
        content=f"已记录消息 {message.get('id')}（type={message.get('type')}，to={message.get('to')}）。{hint}",
        value={
            "message": message,
            "dispatch": str(dispatch["id"]) if dispatch is not None else None,
        },
    )


async def _orchestration_answer(ctx: ToolContext, args: OrchestrationAnswerArgs) -> ToolOutcome:
    store, group_session_id, meta, error = await _coordinator_context(ctx)
    if error is not None:
        return error
    assert store is not None and meta is not None
    try:
        question = store.get_question(args.question_id)
        if question is None or str(question.get("session_id") or "") != group_session_id:
            return _not_found(f"当前会话没有该提问：{args.question_id}")
        run = store.latest_run(group_session_id)
        answered_by = str((run or {}).get("coordinator") or "coordinator")
        result = store.answer_question(args.question_id, args.answer, answered_by=answered_by)
    except OrchestrationError as exc:
        return _orch_error(exc)
    except Exception as exc:
        return _failed(f"答复提问失败：{type(exc).__name__}: {exc}")
    dispatch = result.get("dispatch") or {}
    return ToolOutcome(
        content=(
            f"已答复提问 {args.question_id}（派发 {dispatch.get('id')} 当前 "
            f"status={dispatch.get('status')}）。若该派发正在等待答复，唤醒循环会尽快唤醒同一 "
            "worker 继续任务。"
        ),
        value={
            "question": result.get("question"),
            "dispatch": dispatch,
            "task": result.get("task"),
            "message": result.get("message"),
        },
    )


# —— 工具定义 ——


def build_orchestration_tools() -> list[ToolDefinition]:
    """装配编排域内置工具：worker 4 个 + 协调者 4 个。

    全部 `danger=READ`（`builtin:amo` 以 READONLY 运行；工具只写编排台账，真正的派发/
    唤醒由监督器完成）；仅注册进 Runtime 主工具表，不进入 `build_default_tools`。
    """
    return [
        ToolDefinition(
            name="orchestration_report",
            description=(
                "编排 worker 收尾上报：把本次派发的结论（outcome：succeeded/failed/blocked，"
                "summary 一句话结论，files 产出文件）写回编排台账并立即结算派发。"
                "与末尾【收尾汇报协议】二选一、先到者生效；只能在被派发为 worker 时使用。"
            ),
            args_model=OrchestrationReportArgs,
            handler=_orchestration_report,
            danger=DangerLevel.READ,
            concurrency_safe=False,
            timeout_s=_DEFAULT_TOOL_TIMEOUT_S,
            priority=_ORCH_TOOL_PRIORITY,
            category=ORCH_TOOL_CATEGORY,
        ),
        ToolDefinition(
            name="orchestration_ask",
            description=(
                "编排 worker 中途提问：向协调者/群聊确认一件事并阻塞等待答复，拿到答复后继续"
                "本次回合。超时后问题保持待答、派发保持 waiting，本轮可先收尾，答复到达后会被"
                "唤醒续跑同一任务。只能在被派发为 worker 时使用。"
            ),
            args_model=OrchestrationAskArgs,
            handler=_orchestration_ask,
            danger=DangerLevel.READ,
            concurrency_safe=False,
            timeout_s=_ASK_TOOL_TIMEOUT_S,
            priority=_ORCH_TOOL_PRIORITY,
            category=ORCH_TOOL_CATEGORY,
        ),
        ToolDefinition(
            name="orchestration_check",
            description=(
                "读取编排收件箱：查看协调者/群聊发给当前 worker 的消息（默认读取即标记已读；"
                "peek=true 只看不标记；ack=true 同时确认收到）。只能在被派发为 worker 时使用。"
            ),
            args_model=OrchestrationCheckArgs,
            handler=_orchestration_check,
            danger=DangerLevel.READ,
            concurrency_safe=False,
            timeout_s=_DEFAULT_TOOL_TIMEOUT_S,
            priority=_ORCH_TOOL_PRIORITY,
            category=ORCH_TOOL_CATEGORY,
        ),
        ToolDefinition(
            name="orchestration_send",
            description=(
                "编排 worker 发消息：给协调者（默认）/ 群组 / 指定派发 / 同运行参与者发进展或"
                "升级（type 默认 status，升级用 escalation）。收尾请用 orchestration_report 或"
                "收尾块，不要把收尾当消息发。只能在被派发为 worker 时使用。"
            ),
            args_model=OrchestrationSendArgs,
            handler=_orchestration_send,
            danger=DangerLevel.READ,
            concurrency_safe=False,
            timeout_s=_DEFAULT_TOOL_TIMEOUT_S,
            priority=_ORCH_TOOL_PRIORITY,
            category=ORCH_TOOL_CATEGORY,
        ),
        ToolDefinition(
            name="orchestration_task_create",
            description=(
                "在群聊会话的编排运行里新建任务（spec 任务说明；可选 title/task_id/deps/"
                "parent_id/assignee）。assignee 填参与者引用（如 cli:codex）时，任务就绪后监督器"
                "会自动派发给该参与者；用 orchestration_status 查看进度。只在群聊会话可用。"
            ),
            args_model=OrchestrationTaskCreateArgs,
            handler=_orchestration_task_create,
            danger=DangerLevel.READ,
            concurrency_safe=False,
            timeout_s=_DEFAULT_TOOL_TIMEOUT_S,
            priority=_ORCH_TOOL_PRIORITY,
            category=ORCH_TOOL_CATEGORY,
        ),
        ToolDefinition(
            name="orchestration_status",
            description=(
                "查看当前群聊会话的编排运行：任务（status/assignee/最近派发）、待答提问、"
                "待决门禁与最近消息。只在群聊会话可用。"
            ),
            args_model=OrchestrationStatusArgs,
            handler=_orchestration_status,
            danger=DangerLevel.READ,
            concurrency_safe=True,
            timeout_s=_DEFAULT_TOOL_TIMEOUT_S,
            priority=_ORCH_TOOL_PRIORITY,
            category=ORCH_TOOL_CATEGORY,
        ),
        ToolDefinition(
            name="orchestration_message_send",
            description=(
                "向群聊编排参与者/派发/群组发消息（to 留空发整个运行；可为参与者引用、run:<id>、"
                "dispatch:<id>、@all）。reply_to 指向待答提问的提问消息时，正文/主题自动作为"
                "答复并唤醒该 worker。只在群聊会话可用。"
            ),
            args_model=OrchestrationMessageSendArgs,
            handler=_orchestration_message_send,
            danger=DangerLevel.READ,
            concurrency_safe=False,
            timeout_s=_DEFAULT_TOOL_TIMEOUT_S,
            priority=_ORCH_TOOL_PRIORITY,
            category=ORCH_TOOL_CATEGORY,
        ),
        ToolDefinition(
            name="orchestration_answer",
            description=(
                "直接答复 worker 的待答提问（question_id 与 answer）；若该派发正在等待答复，"
                "唤醒循环会尽快唤醒同一 worker 继续任务。只在群聊会话可用。"
            ),
            args_model=OrchestrationAnswerArgs,
            handler=_orchestration_answer,
            danger=DangerLevel.READ,
            concurrency_safe=False,
            timeout_s=_DEFAULT_TOOL_TIMEOUT_S,
            priority=_ORCH_TOOL_PRIORITY,
            category=ORCH_TOOL_CATEGORY,
        ),
    ]


__all__ = [
    "ORCH_TOOL_CATEGORY",
    "OrchestrationAnswerArgs",
    "OrchestrationAskArgs",
    "OrchestrationCheckArgs",
    "OrchestrationMessageSendArgs",
    "OrchestrationReportArgs",
    "OrchestrationSendArgs",
    "OrchestrationStatusArgs",
    "OrchestrationTaskCreateArgs",
    "build_orchestration_tools",
]
