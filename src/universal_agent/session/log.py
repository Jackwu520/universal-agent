"""SessionLog：事件流的唯一写入入口。

分工刻意分开：

- `SessionLog` 管**顺序与语义**（seq 连续性、时间戳、surface 操作、检查点）。
- `SessionStore` 管**字节**（缓冲、追加、fsync、断裂恢复）。

`append()` 是同步的：它只改内存 + 进缓冲，不碰磁盘。真正的落盘在 `flush()`，
由 agent loop 在三个检查点调用（发 LLM 请求前 / 执行顶层工具前 / pre-step 前）。
这样"日志顺序"和"IO 时机"解耦——否则每次 append 都 fsync，一个 turn 会被磁盘拖死。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any

from universal_agent.kernel.clock import Clock
from universal_agent.kernel.execution import ToolExecution
from universal_agent.kernel.goal import Goal
from universal_agent.kernel.ids import SessionId
from universal_agent.kernel.todo import TodoItem
from universal_agent.model.types import (
    AssistantMessage,
    DeveloperMessage,
    ImageBlock,
    JsonValue,
    Message,
    SystemMessage,
    TextBlock,
    ToolResultMessage,
    Usage,
    UserMessage,
)
from universal_agent.session.events import (
    ApprovalAskedData,
    ApprovalDecidedData,
    CompactionData,
    ContextDiagnosticData,
    ContextTrimmedData,
    GoalChangeData,
    LlmRetryData,
    SessionCreatedData,
    SessionEvent,
    SessionEventType,
    StepEndData,
    StepStartData,
    SurfaceOp,
    SurfaceReplace,
    TaskLifecycleData,
    TaskMemoryData,
    TodoUpdateData,
    ToolCallData,
    ToolResultData,
    ToolStartData,
    TurnEndData,
    TurnEndReason,
    TurnStartData,
    event_message_text_parts,
    int_field,
    message_payload,
)
from universal_agent.session.store import (
    Participant as Participant,  # 显式再导出：interfaces 只能经 session.log 访问 session 模型
)
from universal_agent.session.store import (
    SessionMeta,
    SessionStore,
    new_meta,
)
from universal_agent.session.surface import fold_surface


class SessionLog:
    def __init__(
        self,
        session_id: SessionId,
        store: SessionStore,
        clock: Clock,
        *,
        meta: SessionMeta,
        events: Sequence[SessionEvent] = (),
    ) -> None:
        self._session_id = session_id
        self._store = store
        self._clock = clock
        self._meta = meta
        self._events: list[SessionEvent] = list(events)
        self._flushed_count = len(self._events)

    # —— 创建 / 恢复 ——

    @classmethod
    async def create(
        cls,
        store: SessionStore,
        clock: Clock,
        *,
        session_id: SessionId,
        title: str | None = None,
        cwd: str | None = None,
        parent_session: str | None = None,
        readonly: bool = False,
        personal: bool = False,
        model_id: str | None = None,
        agent_id: str | None = None,
        kind: str = "chat",
        participants: Sequence[Participant] | None = None,
        routing: str = "mention",
        turn_budget: int | None = None,
    ) -> SessionLog:
        meta = new_meta(session_id, created=clock.now(), title=title, cwd=cwd)
        update: dict[str, object] = {}
        if parent_session is not None:
            update["parent_session"] = parent_session
        if readonly:
            update["readonly"] = True
        if personal:
            update["personal"] = True
        if model_id:
            update["model_id"] = model_id
        if agent_id:
            update["agent_id"] = agent_id
        if kind != "chat":
            update["kind"] = kind
        if participants:
            update["participants"] = list(participants)
        if routing != "mention":
            update["routing"] = routing
        if turn_budget is not None:
            update["turn_budget"] = turn_budget
        if update:
            meta = meta.model_copy(update=update)
        await store.create(meta)
        log = cls(session_id, store, clock, meta=meta)
        log.append(
            SessionEventType.SESSION_CREATED,
            SessionCreatedData(
                session_id=str(session_id), title=title, cwd=cwd, parent_session=parent_session
            ).model_dump(mode="json", exclude_none=True),
        )
        await log.flush(durable=True)
        return log

    @classmethod
    async def load(cls, store: SessionStore, clock: Clock, session_id: SessionId) -> SessionLog:
        events = await store.load(session_id)
        meta = await store.read_meta(session_id)
        return cls(session_id, store, clock, meta=meta, events=events)

    # —— 基本属性 ——

    @property
    def session_id(self) -> SessionId:
        return self._session_id

    @property
    def meta(self) -> SessionMeta:
        return self._meta

    def set_meta(self, meta: SessionMeta) -> None:
        """替换内存里的会话元数据（调用方负责已写盘），让同一份 log 立即看到新值。"""
        self._meta = meta

    @property
    def events(self) -> Sequence[SessionEvent]:
        return tuple(self._events)

    @property
    def next_seq(self) -> int:
        return len(self._events)

    def surface(self) -> list[Message]:
        return fold_surface(self._events)

    # —— 写入 ——

    def append(
        self,
        event_type: SessionEventType,
        data: dict[str, Any] | None = None,
        *,
        surface: SurfaceOp | None = None,
        source_event_seqs: tuple[int, ...] | None = None,
    ) -> SessionEvent:
        event = SessionEvent(
            seq=self.next_seq,
            ts=self._clock.now(),
            type=event_type,
            data=data or {},
            surface=surface,
            source_event_seqs=source_event_seqs,
        )
        # 先入缓冲（可能在这里抛序列化错误）再进内存：反过来会留下写不进磁盘的内存事件。
        self._store.append(self._session_id, event)
        self._events.append(event)
        return event

    @property
    def flushed_count(self) -> int:
        """已确认的连续前缀长度；不据此推断其余事件一定不在磁盘上。"""
        return self._flushed_count

    @property
    def has_unflushed(self) -> bool:
        """只在原写者确认刷盘后才允许丢弃它；异常/取消不猜测磁盘状态。"""
        return self.next_seq > self._flushed_count

    async def flush(self, *, durable: bool = False) -> None:
        through = self.next_seq
        await self._store.flush(self._session_id, durable=durable)
        # 刷盘期间可能又有 append，只确认本次调用前已经存在的前缀。
        self._flushed_count = max(self._flushed_count, through)

    # —— 消息事件 ——

    def system_message(self, text: str) -> SessionEvent:
        message = SystemMessage(content=[TextBlock(text=text)])
        return self.append(SessionEventType.SYSTEM_MESSAGE, {"message": message_payload(message)})

    def last_system_text(self) -> str | None:
        """已经入院的 system 文本。没入过院返回 None。

        直接扫事件而不折 surface：折一遍会把整段历史的消息载荷全部反序列化，
        而这里只需要最后一条 system 的字符串。启动时调用一次，省下的解析量
        随会话长度线性增长。
        """
        for event in reversed(self._events):
            if event.type is not SessionEventType.SYSTEM_MESSAGE:
                continue
            parts = event_message_text_parts(event)
            if parts is None:
                return None
            return "".join(parts)
        return None

    def user_message(
        self,
        text: str,
        images: Sequence[ImageBlock] = (),
        *,
        program_note: str = "",
        extra: Mapping[str, JsonValue] | None = None,
    ) -> SessionEvent:
        """落一条用户消息。`images` 默认空，纯文本输入与从前逐字一致。

        图片以 `ImageBlock` 形式进 content：日志只存 `file://` 路径，编码推迟到
        发请求那一刻（见 `openai_compat._image_url`），避免 base64 撑爆 JSONL。

        `program_note`（A01）：随附件自动生成的程序说明，**独立字段保存**，不进
        content——`message().text` 与约束抽取因此只看到用户原话。出口渲染时才
        注入发给模型的载荷（`openai_compat._user_content`），旧日志无此字段。

        `extra`（群聊 M2）：附加在事件载荷顶层的展示/归属字段（sender、kind、
        sender_name 等），不进入消息协议，`event.message()` 仍只读 `message`。
        """
        blocks: list[TextBlock | ImageBlock] = [TextBlock(text=text)]
        blocks.extend(images)
        message = UserMessage(content=blocks, program_note=program_note)
        data: dict[str, JsonValue] = {"message": message_payload(message)}
        if extra:
            data.update(dict(extra))
        return self.append(SessionEventType.USER_MESSAGE, data)

    def developer_message(
        self,
        text: str,
        *,
        source: str | None = None,
        extra: Mapping[str, JsonValue] | None = None,
    ) -> SessionEvent:
        """写一条**内部控制指令**（运行时自己说的话）。

        和 `user_message` 的区别不是措辞，而是身份。写成 user 有两个具体后果：
        模型会把它当成"用户刚说的这句话"去回答（于是回一句"好的，我继续"然后
        停在那里）；经验子系统会把它当作用户原话当证据（`origin.py` 明确把
        developer 排除在可引用类型之外——指令不是发生过的事）。

        `source` 只进 `data`，**不参与消息协议**：它是审计与回放归因用的写入方
        标识（谁发的这条指令），模型看到的仍然只是一条 developer 消息。
        """
        message = DeveloperMessage(content=[TextBlock(text=text)])
        data: dict[str, JsonValue] = {"message": message_payload(message)}
        if source:
            data["source"] = source
        if extra:
            data.update(dict(extra))
        return self.append(SessionEventType.DEVELOPER_MESSAGE, data)

    def assistant_message(
        self,
        message: AssistantMessage,
        *,
        usage: Usage | None = None,
        model: str | None = None,
        provider: str | None = None,
        extra: Mapping[str, JsonValue] | None = None,
    ) -> SessionEvent:
        data: dict[str, JsonValue] = {"message": message_payload(message)}
        # usage 跟着消息一起落盘：成本归因必须能按 step 回溯，不能只留一个总数。
        if usage is not None:
            data["usage"] = usage.model_dump(mode="json")
        if model is not None:
            data["model"] = model
        # 请求级实际模型信息：model 可能同名但路由到不同网关，provider 一起记才可回溯。
        if provider is not None:
            data["provider"] = provider
        if extra:
            data.update(dict(extra))
        return self.append(SessionEventType.ASSISTANT_MESSAGE, data)

    def tool_result(
        self,
        message: ToolResultMessage,
        *,
        code: str | None = None,
        duration_ms: int | None = None,
        value: JsonValue = None,
        action: JsonValue = None,
        arguments: dict[str, JsonValue] | None = None,
        execution: ToolExecution | None = None,
    ) -> SessionEvent:
        # FIX-05：生产端统一补执行关联。全部工具结果（串行、run_batch 并行、
        # 拒绝/恢复回填）都经过这一个生产点，在这里从最近的同名 tool/call 事件
        # 取轮次、步骤与调用事件序号，消费端即可严格配对（同轮同 ID、
        # result.seq > call.seq）。旧日志/找不到调用事件时字段缺省，消费方保守回退。
        call = self._latest_tool_call(message.tool_call_id)
        payload = ToolResultData(
            message=message,
            code=code,
            duration_ms=duration_ms,
            value=value,
            action=action,
            arguments=arguments,
            execution=execution,
            turn=int_field(call.data, "turn") if call is not None else None,
            step=int_field(call.data, "step") if call is not None else None,
            call_seq=call.seq if call is not None else None,
        ).model_dump(mode="json", exclude_none=True)
        return self.append(SessionEventType.TOOL_RESULT, payload)

    def _latest_tool_call(self, tool_call_id: str) -> SessionEvent | None:
        """最近的同名 tool/call 事件（工具结果天然紧跟其调用，倒序扫描即命中）。"""
        for event in reversed(self._events):
            if (
                event.type is SessionEventType.TOOL_CALL
                and event.data.get("tool_call_id") == tool_call_id
            ):
                return event
        return None

    # —— 控制面事件 ——

    def turn_start(
        self,
        turn: int,
        *,
        permission: str | None = None,
        task_id: str | None = None,
        trigger: str | None = None,
    ) -> SessionEvent:
        payload = TurnStartData(
            turn=turn, permission=permission, task_id=task_id, trigger=trigger
        ).model_dump(exclude_none=True)
        return self.append(SessionEventType.TURN_START, payload)

    def turn_end(
        self,
        turn: int,
        reason: TurnEndReason,
        *,
        error: dict[str, JsonValue] | None = None,
        cancel_cause: str | None = None,
        usage: Usage | None = None,
    ) -> SessionEvent:
        payload = TurnEndData(
            turn=turn,
            reason=reason,
            error=error,
            cancel_cause=cancel_cause,
            usage=usage.model_dump(mode="json") if usage is not None else None,
        ).model_dump(mode="json", exclude_none=True)
        return self.append(SessionEventType.TURN_END, payload)

    def step_start(self, turn: int, step: int) -> SessionEvent:
        return self.append(
            SessionEventType.STEP_START, StepStartData(turn=turn, step=step).model_dump()
        )

    def step_end(self, turn: int, step: int, *, finish: str | None = None) -> SessionEvent:
        payload = StepEndData(turn=turn, step=step, finish=finish).model_dump(exclude_none=True)
        return self.append(SessionEventType.STEP_END, payload)

    def tool_call(
        self,
        tool_call_id: str,
        name: str,
        arguments: dict[str, JsonValue],
        *,
        turn: int,
        step: int,
        danger: str | None = None,
        target_args: Sequence[str] | None = None,
    ) -> SessionEvent:
        payload = ToolCallData(
            tool_call_id=tool_call_id,
            name=name,
            arguments=arguments,
            turn=turn,
            step=step,
            # exclude_none：没拿到定义时不落 danger/target_args 键，消费方按旧日志语义回退。
            danger=danger,
            target_args=list(target_args) if target_args else None,
        ).model_dump(mode="json", exclude_none=True)
        return self.append(SessionEventType.TOOL_CALL, payload)

    def tool_start(self, tool_call_id: str, *, turn: int, step: int) -> SessionEvent:
        payload = ToolStartData(tool_call_id=tool_call_id, turn=turn, step=step).model_dump()
        return self.append(SessionEventType.TOOL_START, payload)

    def llm_retry(
        self, attempt: int, delay: float, code: str, message: str, *, turn: int, step: int
    ) -> SessionEvent:
        payload = LlmRetryData(
            attempt=attempt, delay=delay, code=code, message=message, turn=turn, step=step
        ).model_dump()
        return self.append(SessionEventType.LLM_RETRY, payload)

    def approval_asked(
        self,
        tool_call_id: str,
        tool: str,
        danger: str,
        reason: str,
        arguments: dict[str, JsonValue],
        *,
        must_confirm: bool = False,
    ) -> SessionEvent:
        payload = ApprovalAskedData(
            tool_call_id=tool_call_id,
            tool=tool,
            danger=danger,
            reason=reason,
            arguments=arguments,
            must_confirm=must_confirm,
        ).model_dump(mode="json", exclude_none=True)
        return self.append(SessionEventType.APPROVAL_ASKED, payload)

    def approval_decided(
        self, tool_call_id: str, *, approved: bool, note: str | None = None
    ) -> SessionEvent:
        payload = ApprovalDecidedData(
            tool_call_id=tool_call_id, approved=approved, note=note
        ).model_dump(exclude_none=True)
        return self.append(SessionEventType.APPROVAL_DECIDED, payload)

    def todo_update(self, todos: Sequence[TodoItem], *, turn: int, step: int) -> SessionEvent:
        """计划变更落盘。由 Agent 在 `todo_write` 返回后立刻调用，而不是工具内部写——
        工具不接触 session 层（分层约束），且"什么时候落盘"属于 loop 的决定。
        """
        payload = TodoUpdateData(todos=list(todos), turn=turn, step=step).model_dump(mode="json")
        return self.append(SessionEventType.TODO_UPDATE, payload)

    def goal_change(
        self, goal: Goal | None, *, operation: str, turn: int, step: int
    ) -> SessionEvent:
        """目标变更落盘。

        `clear` 时 `goal` 传的是**被清掉的那一个**：墓碑要能回答"清掉的是什么"，
        否则"我说过换个话题"这件事在日志里只剩一个空动作。
        """
        payload = GoalChangeData(
            operation=operation,
            goal=goal.model_dump(mode="json") if goal is not None else None,
            turn=turn,
            step=step,
        ).model_dump(mode="json")
        return self.append(SessionEventType.GOAL_CHANGE, payload)

    def plan_mode(
        self, *, enabled: bool, source: str = "model", turn: int = 0, step: int = 0
    ) -> SessionEvent:
        """规划模式开关落盘（控制面事件）。

        每次切换都写一条完整状态（而不是 toggle）：折叠时只看最后一条的 `enabled`，
        日志重放/重启/导出都能推出同一个开关状态。调用方负责 `await flush()`。
        """
        return self.append(
            SessionEventType.PLAN_MODE,
            {"enabled": bool(enabled), "source": source, "turn": turn, "step": step},
        )

    def compaction(
        self,
        summary: str,
        *,
        start_seq: int,
        end_seq: int,
        before_chars: int,
        model: str | None = None,
        provider: str | None = None,
        usage: Usage | None = None,
        task_id: str | None = None,
        degraded: bool = False,
    ) -> SessionEvent:
        """写入压缩记录：一条摘要消息 + 它遮蔽的区间。

        前缀是给模型看的：不写清楚，它会把摘要当成用户刚说的话，然后回一句
        "好的，我按这个继续"——而用户根本没说话。
        """
        body = f"【上下文已压缩】以下是更早对话的摘要，原始消息已省略。\n\n{summary}"
        message = UserMessage(content=[TextBlock(text=body)])
        payload = CompactionData(
            message=message,
            start_seq=start_seq,
            end_seq=end_seq,
            before_chars=before_chars,
            after_chars=len(body),
            model=model,
            provider=provider,
            usage=usage.model_dump(mode="json") if usage is not None else None,
            task_id=task_id,
            degraded=degraded,
        ).model_dump(mode="json", exclude_none=True)
        if not degraded:
            # 保持旧日志形状：未降级时不写入 `degraded: false`。
            payload.pop("degraded", None)
        return self.append(
            SessionEventType.COMPACTION,
            payload,
            surface=SurfaceReplace(start_seq=start_seq, end_seq=end_seq),
        )

    def context_trimmed(
        self,
        *,
        start_seq: int,
        end_seq: int,
        before_chars: int,
        units: int,
        reason: str | None = None,
        note: str | None = None,
    ) -> SessionEvent:
        """写入预算裁剪：一句"更早的 N 组已省略" + 它遮蔽的区间。

        为什么裁剪必须是事件而不是构建时的临时动作：`ContextBuilder` 以前超预算
        就把最早的几组 `pop` 掉，再往 system 里补一句话。于是同一个会话里有两套
        "让上下文变短"的机制——压缩可回放，裁剪不可回放，而后者连"发生过"都没记。
        现在两者都走 `surface.replace`，模型看到的历史永远等于日志推导出的历史。

        用 `developer` 而不是 `user` 承载这句话：它不是用户说的，是系统对历史的
        注解。适配器会把 developer 降级成 system（旧网关不认这个角色），位置不变。

        `reason="task_boundary"` 用于任务切换后的归档：替换旧任务对话，避免旧指令
        经近期消息回流；`units`/`before_chars` 仍按旧口径记录被归档的消息量。
        """
        if reason == "task_boundary":
            prefix = "【任务边界】上一个任务的对话已归档，不再作为当前任务的指令。"
            suffix = "需要旧任务里的可共享事实时，请用任务回查工具或重新询问用户，不要凭印象沿用。"
            body = note or f"{prefix}{suffix}"
        else:
            body = (
                f"【上下文预算】更早的 {units} 组消息已省略（约 {before_chars} 字），"
                "以便这一步放得下。需要其中的细节请用工具重新读取，不要凭印象复述。"
            )
        message = DeveloperMessage(content=[TextBlock(text=body)])
        payload = ContextTrimmedData(
            message=message,
            start_seq=start_seq,
            end_seq=end_seq,
            before_chars=before_chars,
            after_chars=len(body),
            units=units,
            reason=reason,
        ).model_dump(mode="json", exclude_none=True)
        return self.append(
            SessionEventType.CONTEXT_TRIMMED,
            payload,
            surface=SurfaceReplace(start_seq=start_seq, end_seq=end_seq),
        )

    # —— 群聊控制面（Agent Hub M2/M3） ——

    def group_paused(self, *, paused: bool, by: str = "user") -> SessionEvent:
        """全体暂停/恢复：落完整状态，折叠时取最后一条（与 plan/mode 同一约定）。"""
        return self.append(
            SessionEventType.GROUP_PAUSED,
            {"paused": bool(paused), "by": by, "ts": self._clock.now().isoformat()},
        )

    def group_dispatch(self, payload: dict[str, Any]) -> SessionEvent:
        """一次群聊派发：目标参与者、路由、模式与用户原话。"""
        return self.append(SessionEventType.GROUP_DISPATCH, dict(payload))

    def group_turn(self, payload: dict[str, Any]) -> SessionEvent:
        """一位参与者的一次执行记录（预算计数与审计依据）。"""
        return self.append(SessionEventType.GROUP_TURN, dict(payload))

    def group_task(self, payload: dict[str, Any]) -> SessionEvent:
        """写任务流转：claim / submit / merge / reject。"""
        return self.append(SessionEventType.GROUP_TASK, dict(payload))

    # —— 任务工作记忆（Context 2.0） ——

    def task_memory(
        self,
        record: TaskMemoryData | dict[str, Any],
    ) -> SessionEvent:
        """写入一次任务记忆记录操作（put / supersede / retire / share / conflict）。"""
        payload = (
            record.model_dump(mode="json", exclude_none=True)
            if isinstance(record, TaskMemoryData)
            else dict(record)
        )
        return self.append(SessionEventType.TASK_MEMORY, payload)

    def task_lifecycle(
        self,
        data: TaskLifecycleData | dict[str, Any],
    ) -> SessionEvent:
        """写入一次任务生命周期事件（边界切换、绑定 Goal、暂停恢复、完成、释放）。"""
        payload = (
            data.model_dump(mode="json", exclude_none=True)
            if isinstance(data, TaskLifecycleData)
            else dict(data)
        )
        return self.append(SessionEventType.TASK_LIFECYCLE, payload)

    def context_diagnostic(
        self,
        *,
        turn: int | None = None,
        step: int | None = None,
        task_id: str | None = None,
        reason: str | None = None,
        counts: dict[str, int] | None = None,
        budget: dict[str, JsonValue] | None = None,
        notes: Sequence[str] | None = None,
    ) -> SessionEvent:
        """写入一条不含敏感正文的上下文诊断。"""
        payload = ContextDiagnosticData(
            turn=turn,
            step=step,
            task_id=task_id,
            reason=reason,
            counts=dict(counts or {}),
            budget=dict(budget or {}),
            notes=list(notes or []),
        ).model_dump(mode="json", exclude_none=True)
        return self.append(SessionEventType.CONTEXT_DIAGNOSTIC, payload)

    # —— 观测 ——

    def last_turn(self) -> int:
        turns = [int_field(event.data, "turn") for event in self._events if "turn" in event.data]
        return max(turns, default=0)

    def created_at(self) -> datetime:
        return self._events[0].ts if self._events else self._clock.now()
