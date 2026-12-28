"""Session 事件：信封 + 类型闭集 + 消息载荷解析。

## 为什么是"信封 + 载荷模型"而不是 30 个 class 的判别联合

`DECISIONS.md` D-002 要求事件用 pydantic 表达。最初的设想是每个事件一个 class、
整体做 `Field(discriminator="type")` 的联合。落地时选择了**信封固定 + 载荷按需建模**：

- 信封（seq / ts / type / data / surface）对所有事件完全一致，做成联合会有 30 份重复字段；
- 只有 5 类消息事件的内容需要**类型安全**（要 fold 成 LLM Message），其余控制面事件
  只需要"是合法 JSON"，过早为它们建模型等于为尚未存在的写入方写代码；
- `data` 保持 lossless JSON，历史日志永远可读；新增事件类型只需注册枚举 + 一个载荷模型。

这不是降低校验强度：**类型闭集 fail-closed**（未知类型拒绝加载），消息载荷走 `Message`
判别联合强校验。见 D-013。

## 不变量

- `seq` 从 0 连续。断号意味着有事件丢了，必须报 `SESSION_SEQ_GAP` 而不是猜。
- `data` 必须能无损 JSON 序列化。塞不进 JSON 的东西（bytes、对象）不许进日志。
- 只有 5 类消息事件可能成为模型可见的 surface 节点，其余都是控制面。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime
from enum import StrEnum
from typing import Annotated, Any, Literal

from pydantic import Field, TypeAdapter, field_validator

from universal_agent.kernel.errors import (
    ErrorCode,
    SessionError,
)
from universal_agent.kernel.execution import ToolExecution
from universal_agent.kernel.todo import TodoItem
from universal_agent.model.types import (
    JsonValue,
    Message,
    StrictModel,
)

# —— 事件类型（闭集） ——
# 只登记**已经有写入方**的类型。approval / compaction / job / hook 等在自己的 Phase 落地时再加，
# 避免"定义了但永远没人发"的死代码。


class SessionEventType(StrEnum):
    SESSION_CREATED = "session/created"
    TURN_START = "turn/start"
    TURN_END = "turn/end"
    STEP_START = "step/start"
    STEP_END = "step/end"
    TOOL_CALL = "tool/call"
    TOOL_START = "tool/start"
    TOOL_RESULT = "tool/result"
    LLM_RETRY = "llm/retry"
    APPROVAL_ASKED = "approval/asked"
    APPROVAL_DECIDED = "approval/decided"
    TODO_UPDATE = "todo/update"
    GOAL_CHANGE = "goal/change"
    # 规划模式开关（P1-B）：控制面事件，表示最近一次规划模式切换；默认关闭，
    # 由 `session/projection.py::plan_mode_of` 取最后一条的 `enabled`。
    PLAN_MODE = "plan/mode"
    COMPACTION = "compaction"
    CONTEXT_TRIMMED = "context/trimmed"
    # 群聊控制面（Agent Hub M2/M3）：暂停状态、一次用户派发、每位参与者的一轮执行记录、
    # 写任务的领取/提交/合并/拒绝。它们都是控制面事实，不进入模型 surface。
    GROUP_PAUSED = "group/paused"
    GROUP_DISPATCH = "group/dispatch"
    GROUP_TURN = "group/turn"
    GROUP_TASK = "group/task"
    # 任务工作记忆（Context 2.0）：程序/模型登记的任务记录、跨任务边界的生命周期
    # 与不含敏感正文的上下文诊断。三者都是控制面事件，不直接成为 surface 消息。
    TASK_MEMORY = "task/memory"
    TASK_LIFECYCLE = "task/lifecycle"
    CONTEXT_DIAGNOSTIC = "context/diagnostic"
    SYSTEM_MESSAGE = "system/message"
    DEVELOPER_MESSAGE = "developer/message"
    USER_MESSAGE = "user/message"
    ASSISTANT_MESSAGE = "assistant/message"


MESSAGE_EVENT_TYPES: frozenset[SessionEventType] = frozenset(
    {
        SessionEventType.SYSTEM_MESSAGE,
        SessionEventType.DEVELOPER_MESSAGE,
        SessionEventType.USER_MESSAGE,
        SessionEventType.ASSISTANT_MESSAGE,
        SessionEventType.TOOL_RESULT,
        # 压缩产物是一条真实的消息（摘要），只是它同时遮蔽了一段旧消息。
        # 把它算进消息事件，`fold_surface` 才不需要为它开一个特例分支。
        SessionEventType.COMPACTION,
        # 同理：预算裁剪的产物是一句"更早的 N 组已省略"。它也必须是一条真实的
        # surface 事件，否则模型看到的历史比日志短，而日志说不出为什么。
        SessionEventType.CONTEXT_TRIMMED,
    }
)


class SurfaceAppend(StrictModel):
    op: Literal["append"] = "append"


class SurfaceReplace(StrictModel):
    """压缩不是删日志，是加一条遮蔽记录。被遮蔽的节点靠 `source_event_seqs` 追溯。"""

    op: Literal["replace"] = "replace"
    start_seq: int
    end_seq: int


type SurfaceOp = Annotated[SurfaceAppend | SurfaceReplace, Field(discriminator="op")]


class SessionEvent(StrictModel):
    seq: int = Field(ge=0)
    ts: datetime
    type: SessionEventType
    data: dict[str, JsonValue] = Field(default_factory=dict)
    surface: SurfaceOp | None = None
    source_event_seqs: tuple[int, ...] | None = None
    ignorable: bool = False
    v: int = 1

    @field_validator("ts")
    @classmethod
    def _require_tz(cls, value: datetime) -> datetime:
        if value.tzinfo is None:
            raise ValueError("event timestamp must be timezone-aware")
        return value

    def message(self) -> Message:
        """取出消息载荷。只对 5 类消息事件有效——控制面事件调用它是代码错误。"""
        if self.type not in MESSAGE_EVENT_TYPES:
            raise SessionError(
                f"event {self.type} carries no message", code=ErrorCode.SESSION_CORRUPT
            )
        raw = self.data.get("message")
        if not isinstance(raw, dict):
            raise SessionError(
                f"event {self.type} missing message payload", code=ErrorCode.SESSION_CORRUPT
            )
        try:
            return _MESSAGE_ADAPTER.validate_python(raw)
        except Exception as exc:  # pydantic ValidationError
            raise SessionError(
                f"invalid message payload in event {self.seq}: {exc}",
                code=ErrorCode.SESSION_CORRUPT,
                cause=exc,
            ) from exc

    def tool_call_id(
        self,
        *,
        message: Literal["none", "fallback", "prefer", "only"] = "fallback",
        coerce: bool = False,
    ) -> str | None:
        """取事件里的 `tool_call_id`；只返回 str，空串/空白原样保留。

        `message` 仅决定 `TOOL_RESULT` 如何读 `data["message"]`（其它事件一律只读
        `data["tool_call_id"]`），保留各历史消费方的字段优先级：
        - `"none"`：只读顶层（调用方自行读校验后的 message）；
        - `"fallback"`：先顶层，顶层缺失/None 时回读 raw message；
        - `"prefer"`：先 raw message（需非空），否则回退顶层；
        - `"only"`：只读 raw message。
        `coerce=True` 按旧日志 `str(value or "")` 口径强转非字符串（假值→空串）。
        """
        top = self.data.get("tool_call_id", _MISSING)
        if isinstance(top, str):
            top_id: str | None = top
        elif coerce and top is not _MISSING:
            top_id = str(top or "")
        else:
            top_id = None
        if self.type is not SessionEventType.TOOL_RESULT or message == "none":
            return top_id
        message_data = self.data.get("message")
        mid = message_tool_call_id(message_data)
        if mid is None and coerce:
            candidate = (
                message_data.get("tool_call_id", _MISSING)
                if isinstance(message_data, Mapping)
                else getattr(message_data, "tool_call_id", _MISSING)
            )
            if candidate is not _MISSING:
                mid = str(candidate or "")
        if message == "only":
            return mid
        if message == "prefer":
            return mid if mid else top_id
        if top is not _MISSING and top is not None:
            return top_id
        return mid

    def tool_result_code(self) -> str | None:
        """工具结果的三态里，失败/阻断会带 code；成功为 None。"""
        if self.type is not SessionEventType.TOOL_RESULT:
            return None
        code = self.data.get("code")
        return str(code) if isinstance(code, str) else None

    def tool_result_value(self) -> dict[str, JsonValue] | None:
        """工具结果的结构化载荷。旧日志（本字段引入前）返回 None。"""
        if self.type is not SessionEventType.TOOL_RESULT:
            return None
        raw = self.data.get("value")
        return raw if isinstance(raw, dict) else None


_MESSAGE_ADAPTER: TypeAdapter[Message] = TypeAdapter(Message)
_MISSING = object()


def message_tool_call_id(message: object, *, coerce: bool = False) -> str | None:
    """从消息载荷（raw Mapping 或带 `tool_call_id` 属性的 Message）读取字符串 ID。

    默认只接受 str；`coerce=True` 保留旧日志 `str(value)` 强转口径（显式 None →
    `"None"`）。缺失返回 None，空串与空白原样保留，是否把空串视作"无 ID"由调用点决定。
    """
    raw = (
        message.get("tool_call_id", _MISSING)
        if isinstance(message, Mapping)
        else getattr(message, "tool_call_id", _MISSING)
    )
    if raw is _MISSING:
        return None
    if isinstance(raw, str):
        return raw
    return str(raw) if coerce else None


def int_field(data: dict[str, JsonValue], key: str, default: int = 0) -> int:
    """从 JSON 载荷里取整数。`bool` 是 int 的子类，必须排除，否则 True 会被当成 turn=1。"""
    value = data.get(key)
    if isinstance(value, bool) or not isinstance(value, int):
        return default
    return value


def is_message_event(event: SessionEvent) -> bool:
    return event.type in MESSAGE_EVENT_TYPES


def raw_message_text_parts(message: object, *, strict_text: bool = False) -> list[str] | None:
    """枚举 raw 消息载荷（`{"role": ..., "content": [...]}`）里的 text block 文本。

    只统一「哪些块算文本、按什么顺序」这一判定，**不做拼接与空白处理**：各消费方的
    拼接语义不同（`Message.text` 直接相连、产品摘要按空格拼接、wire trace 按换行拼接）。
    `message` 不是 Mapping，或 content 不是序列（str/bytes 除外）时返回 None，
    以区分「载荷不是消息形状」与「合法消息但没有 text block」（返回空列表）。
    `strict_text=True` 保留旧口径 `str(block.get("text", ""))`（显式 None/0/False
    会强转成字符串，而不是按空串处理）。
    """
    if not isinstance(message, Mapping):
        return None
    content = message.get("content")
    if not isinstance(content, Sequence) or isinstance(content, (str, bytes)):
        return None
    return [
        str(block.get("text", "") if strict_text else (block.get("text") or ""))
        for block in content
        if isinstance(block, Mapping) and block.get("type") == "text"
    ]


def event_message_text_parts(event: SessionEvent) -> list[str] | None:
    """`event.data["message"]` 的 text block 文本列表；载荷不是消息形状返回 None。"""
    return raw_message_text_parts(event.data.get("message"))


def message_event_text(event: SessionEvent) -> str:
    """消息事件的可读文本；非消息事件或载荷损坏时返回空串（容错，不抛）。

    与 `event.message().text` 的区别只在容错：供只读检索/摘要这类
    「一条坏载荷不该让整次读取失败」的消费方使用。
    """
    try:
        return event.message().text
    except SessionError:
        return ""


def last_assistant_model(events: Sequence[SessionEvent]) -> str | None:
    """最后一条 assistant/message 记录的模型名；旧日志没有该字段时返回 None。"""
    model: str | None = None
    for event in events:
        if event.type is SessionEventType.ASSISTANT_MESSAGE:
            value = event.data.get("model")
            if isinstance(value, str):
                model = value
    return model


class SessionCreatedData(StrictModel):
    session_id: str
    title: str | None = None
    cwd: str | None = None
    parent_session: str | None = None


class TurnStartData(StrictModel):
    turn: int
    # 这一轮实际生效的权限档位。事后解释"它当时凭什么能跑 rm -rf"靠这条记录，
    # 而不是靠回忆设置里当时选的是什么。旧日志没有该字段，读取为 None。
    permission: str | None = None
    # 这一轮是为哪个 task 跑的。**可选**：普通对话没有 task，也永远不该被强行造一个
    # ——那样每条闲聊都会挂上一个空壳任务，反而让"哪些轮真的属于任务"失去了信号。
    # 旧日志没有该字段，读取为 None，语义是"当时的日志还不记这件事"。
    task_id: str | None = None
    # 这一轮是被什么引起的。**从可信身份推导**（`inbox.turn_trigger`），不接受调用方直传：
    # 触发器决定"这次执行算谁的账"，让外部请求自己填等于让它可以冒充用户或运行时。
    trigger: str | None = None


class TurnEndReason(StrEnum):
    """7 元闭集。禁止临时值：恢复逻辑要靠它穷举。"""

    COMPLETED = "completed"
    BLOCKED = "blocked"
    ERROR = "error"
    ABORTED = "aborted"
    MAX_TOKENS = "max_tokens"
    INTERRUPTED = "interrupted"
    FORKED = "forked"


class TurnEndData(StrictModel):
    turn: int
    reason: TurnEndReason
    error: dict[str, JsonValue] | None = None
    cancel_cause: str | None = None
    # 本轮累计用量（外部智能体适配器没有逐步 assistant/message usage 时在此汇总）。
    usage: dict[str, JsonValue] | None = None


class StepStartData(StrictModel):
    turn: int
    step: int


class StepEndData(StrictModel):
    turn: int
    step: int
    finish: str | None = None


class ToolCallData(StrictModel):
    tool_call_id: str
    name: str
    arguments: dict[str, JsonValue] = Field(default_factory=dict)
    turn: int
    step: int
    # FIX-02：工具声明档位（security.DangerLevel 的 value：read/write/exec/destructive）。
    # 由装配层在落盘时从工具定义注入；旧日志没有该字段 → None，消费方按
    # "无可信元数据 → 保守不作为副作用证据"处理。只读判断不再靠工具名猜。
    danger: str | None = None
    # CLOSE-01：工具定义声明为资源目标的参数键（如 write_file 的 ["path"]）。
    # 执行证据只解析这些键来定位写入目标——正文参数里偶然出现的路径字符串
    # 不再被误当目标。旧日志没有该字段 → None → 保守不作为写证据。
    target_args: list[str] | None = None


class ToolStartData(StrictModel):
    """dispatch 已开始。有了它，"没启动"与"启动了但没结果"才能在恢复时区分。"""

    tool_call_id: str
    turn: int
    step: int


class ToolResultData(StrictModel):
    message: Message
    code: str | None = None
    duration_ms: int | None = None
    # 工具返回的结构化载荷（`ToolOutcome.value`）。落盘是为了让导出与 UI 能给出准确摘要
    # （"列出 20 项"而不是"成功：.env"），不必反向解析 content 文本——后者是给模型看的，
    # 措辞随实现变动。见 D-025。旧日志没有该字段，读取时为 None，调用方需回退。
    value: JsonValue = None
    # 有副作用动作的结论（`ToolOutcome.action`）。悬空最重要的一条信息是
    # `status=unreachable`：`is_error=true` 只说"没成"，说不出"设备根本没收到命令"。
    # 不落盘的话，刷新页面之后这条信息就没了，只剩下 `code=TOOL_FAILED`。
    action: JsonValue = None
    # **被 `tools/pre-execute` 改写后的实际参数**。只在改写过时才写：没改写时它与
    # `tool/call` 里那份逐字相同，重复记一遍只会让读日志的人怀疑哪份作数。
    # 有它，才能回答"沙箱到底把它改成了什么"——否则只知道模型说了什么。
    arguments: dict[str, JsonValue] | None = None
    # 执行阶段（副作用是否可能已经发生）。旧日志没有该字段 → None，由消费方按错误码
    # 保守回退。用来区分"被挡下没执行"与"执行后失败/可能部分执行"——只看错误码
    # 分不出来（如同一段前置钩子抛 TOOL_FAILED 与工具内部抛 TOOL_FAILED 含义完全不同）。
    execution: ToolExecution | None = None
    # FIX-05：执行关联——本结果对应的轮次/步骤与 tool/call 事件的序号。由
    # `SessionLog.tool_result` 在生产端统一回填（串行/并行/恢复回填都经过那
    # 一个生产点）；旧日志没有这些字段 → None，消费端按既有顺序/上下文保守
    # 配对，无法确定时不得虚构执行成功。
    turn: int | None = None
    step: int | None = None
    call_seq: int | None = None


class ApprovalAskedData(StrictModel):
    """审批请求已发出。没有它，"用户拒绝了"与"系统根本没问"在日志里分不出来。"""

    tool_call_id: str
    tool: str
    danger: str
    reason: str
    arguments: dict[str, JsonValue] = Field(default_factory=dict)
    # 必须逐次确认（重放守卫 / always_confirm / 后台执行守卫），不能靠"全部允许"跳过。
    must_confirm: bool = False


class ApprovalDecidedData(StrictModel):
    tool_call_id: str
    approved: bool
    note: str | None = None


class LlmRetryData(StrictModel):
    attempt: int
    delay: float
    code: str
    message: str
    turn: int
    step: int


class TodoUpdateData(StrictModel):
    """一次计划的全量快照，不是增量。

    全量是刻意的：重放时只需取最后一条，前端不需要实现状态机，也不需要处理
    "先删后加"的中间态。代价是每次多写几十字节——换掉一整类"本地状态与日志不一致"的 bug。
    """

    todos: list[TodoItem]
    turn: int
    step: int


class GoalChangeData(StrictModel):
    """一次目标变更。

    `operation` 是 `GoalAction` 的字符串值，`goal` 是变更后的**全量快照**。
    `clear` 是唯一例外：`goal` 放的是**被清掉的那一个**（墓碑），
    因为"我清掉过什么"和"我现在有什么"同样需要能回答——只写一句"已清空"，
    事后就再也说不清被清掉的目标长什么样了。
    """

    operation: str
    goal: dict[str, JsonValue] | None = None
    turn: int
    step: int


class CompactionData(StrictModel):
    """一次上下文压缩：摘要消息 + 它遮蔽的区间。

    `before_chars` / `after_chars` 是压缩前后的字符量，写进事件是为了能回答
    "那次压缩到底省了多少"——否则只能靠重放整个会话去估。
    """

    message: Message
    start_seq: int
    end_seq: int
    before_chars: int
    after_chars: int
    model: str | None = None
    # 摘要请求实际走的 provider（与 model 一起构成请求级模型归因）。
    provider: str | None = None
    usage: dict[str, JsonValue] | None = None
    # 摘要所属任务（Context 2.0）：任务边界切换后旧任务的摘要不得回流到新任务。
    # 旧日志没有该字段 → None，按"当前任务可见"兼容处理。
    task_id: str | None = None
    # 摘要由确定性降级生成（例如摘要器输出触顶被截断）时为 True，供审计区分。
    degraded: bool = False


class ContextTrimmedData(StrictModel):
    """一次预算裁剪：一句"更早的 N 组已省略" + 它遮蔽的区间。

    压缩和裁剪是同一件事的两端，但**不能合并成一种事件**：压缩是一次 LLM 调用
    换来的摘要（有 model、有 usage、可能失败），裁剪是纯机械的丢最旧一组（没有
    模型参与、必然成功）。混成一个类型之后，"这次省了多少 token 花了多少钱"
    就没法按类型聚合了。

    共同点才是关键：**两者都是追加的 surface 事件**，所以模型看到的历史永远等于
    日志推导出的历史，压缩/裁剪都不需要"信我，我删过了"这种口头承诺。
    """

    message: Message
    start_seq: int
    end_seq: int
    before_chars: int
    after_chars: int
    units: int
    # 裁剪原因（Context 2.0）：`budget` 缺省为旧行为；`task_boundary` 表示切换任务后
    # 归档上一任务的对话，避免旧指令经近期消息/摘要回流。旧日志无该字段读取为 None。
    reason: str | None = None


class TaskMemoryData(StrictModel):
    """一条任务工作记忆记录的写入事件（Context 2.0）。

    记录不直接进 surface：它是控制面事实，由投影按任务归属折叠成当前有效集合，
    再由装配层按预算注入 system。每次写入携带稳定 `record_id`、版本与来源，
    替代关系显式写 `supersedes`，旧记录保留为历史版本而不删除。
    """

    record_id: str
    task_id: str
    kind: str
    text: str
    author: str = "program"  # program | user | model
    source: dict[str, JsonValue] = Field(default_factory=dict)
    status: str = "active"  # active | superseded | retired | deprecated
    version: int = 1
    supersedes: list[str] = Field(default_factory=list)
    depends_on: list[str] = Field(default_factory=list)
    evidence: list[str] = Field(default_factory=list)
    conflicts_with: list[str] = Field(default_factory=list)
    shared: bool = False
    # 是否经过程序核验（用户原文 / 正式 Goal / 验收 / 程序执行的工具证据）。
    # 模型笔记恒为 False，不能靠自报把未核验陈述升级为已核验事实。
    verified: bool = False
    operation: str = "put"  # put | supersede | retire | share | conflict | redact
    turn: int | None = None
    step: int | None = None
    created_at: str | None = None


class TaskLifecycleData(StrictModel):
    """任务生命周期事件（Context 2.0）：任务边界、暂停恢复、完成、释放。

    `operation` 闭集：start / switch / bind_goal / pause / resume / complete /
    release / expire / cancel / share。`task_id` 稳定不变：正式任务用 Goal 标识，
    无 Goal 的持续任务用 `lt-<起始用户消息 seq>` 的轻量标识。
    """

    task_id: str
    operation: str
    reason: str | None = None
    goal_id: str | None = None
    goal_revision: int | None = None
    previous_task_id: str | None = None
    origin: str | None = None  # goal | lightweight
    source_seq: int | None = None
    turn: int | None = None
    goal_verified: bool | None = None
    record_ids: list[str] = Field(default_factory=list)


class ContextDiagnosticData(StrictModel):
    """不含敏感正文的上下文诊断（Context 2.0）。

    只记录计数与预算数字，不落用户正文、文件内容或密钥：用于解释这一步为什么
    选入了某类信息、移出了什么、哪里降级、预算被谁占用。
    """

    turn: int | None = None
    step: int | None = None
    task_id: str | None = None
    reason: str | None = None
    counts: dict[str, int] = Field(default_factory=dict)
    budget: dict[str, JsonValue] = Field(default_factory=dict)
    notes: list[str] = Field(default_factory=list)


def message_payload(message: Message) -> dict[str, Any]:
    """把消息放进 `data["message"]`，保证 JSON 可序列化。"""
    return message.model_dump(mode="json", exclude_none=True)


def event_to_json(event: SessionEvent) -> str:
    return event.model_dump_json(exclude_none=True)
