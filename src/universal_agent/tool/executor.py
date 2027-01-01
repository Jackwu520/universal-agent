"""工具执行器：参数校验 → 拦截链 → 权限判定 → 执行 → 拦截链 → 归一化结果。

这里是**唯一**判定权限的地方。工具实现里不允许出现 `if dangerous: ask_user()`——
那样每加一个工具就要重新想一遍安全策略，漏想的一次就是事故。

两个 stage（`tools/pre-execute` / `tools/post-execute`）的**位置**是契约的一部分：
`pre-execute` 在权限之前（判定的必须是改写后的参数），`post-execute` 在落盘之前
（要能屏蔽与替换）。理由写在 `tools/stages.py`。

五条执行期铁律：

1. 模型给出非法 JSON / 缺字段 → 回 `INVALID_ARGUMENTS`，让模型自己改，而不是让 step 崩掉。
2. 没有 approver 时的 ASK → **按拒绝处理**（fail-closed）。无人应答不等于默许。
3. 工具抛的任何异常都要变成带错误码的结果。Agent Loop 不该因为一个工具写崩就死。
4. `Cancelled` 必须原样穿出去——它是 `BaseException`，被这里吞掉就等于用户按停止没反应。
5. `post-execute` 钩子崩了不把调用判成失败：副作用已经发生，报 error 会诱导模型重试
   一个已经生效的动作。
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import os
from collections.abc import Awaitable, Callable, Mapping, Sequence
from contextlib import suppress
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from universal_agent.kernel.bus import TypedEventBus
from universal_agent.kernel.cancel import (
    Cancelled,
    CancelToken,
)
from universal_agent.kernel.clock import (
    Clock,
    SystemClock,
)
from universal_agent.kernel.errors import (
    AgentError,
    ErrorCode,
)
from universal_agent.kernel.execution import ToolExecution
from universal_agent.model.types import (
    JsonValue,
    StrictModel,
    ToolCallBlock,
)
from universal_agent.security.permission import (
    ApprovalOutcome,
    ApprovalRequest,
    Approver,
    DangerLevel,
    Decision,
    DecisionKind,
    PermissionMode,
    Policy,
)
from universal_agent.tool.registry import ToolRegistry
from universal_agent.tool.result_digest import (
    build_digest,
    render_header,
    repeat_read_fingerprint,
)
from universal_agent.tool.spill import SpillStore
from universal_agent.tool.stages import (
    EVENT_TOOL_POST_EXECUTE,
    EVENT_TOOL_PRE_EXECUTE,
    ToolCallStage,
    ToolResultStage,
)
from universal_agent.tool.types import (
    ToolContext,
    ToolDefinition,
    ToolError,
    ToolOutcome,
    error_outcome,
)

_LOGGER = logging.getLogger(__name__)

# 只对这些工具记录"重复读取"指标；写工具与子代理派发不算读取，
# 否则治理头会把普通重试也误标成重复读取。
_REPEAT_READ_TOOLS = frozenset({"read_file", "shell_output", "web_fetch"})

# 全自动零弹窗（full_auto_no_ask）唯一可就地放行的 ASK 来源白名单。
# 判定只认 decision.rule：白名单之外（重放守卫 / 后台守卫 / 授权边界 /
# 主动意图门 / always_confirm / 未知 rule）一律保守保持 ASK。
# 白名单只是必要条件，还必须同时满足 not must_confirm、非重放、非 R4/敏感外发。
_FULL_AUTO_ALLOWABLE_ASK_RULES = frozenset({"risk-gate"})
_FULL_AUTO_ALLOWABLE_RISKS = frozenset({"R0", "R1", "R2", "R3"})

# 重放守卫：收到 (工具名, 模型原始参数) 返回非空说明时，把这次调用**强制降级为审批**，
# 即使当前权限档位是 ALLOW。用于"上一次同样的调用结果未知（可能有副作用）"——
# 无人值守时不许盲目重试，必须有人明确批准（没有审批器则 fail-closed）。
ReplayGuard = Callable[[str, dict[str, JsonValue]], str | None]

# 执行前有效性守卫：收到 (ToolContext, 工具名) 返回非空原因时拒绝执行且不产生副作用。
# 用于心跳检查回合：任务被暂停/取消/配置或授权变更后，尚未执行的工具调用必须被阻止
# （包括等待审批期间发生的撤权——审批返回通过后、真正执行前会再次校验）。
ValidityGuard = Callable[[ToolContext, str], str | None]

# R05：不可逆动作执行前守卫。收到 (工具名, 最终参数, 有效危险等级) 返回
# (是否允许, 拒绝原因)；READ 永不调用。守卫自身异常按 fail-closed 处理。
IrreversibleGuard = Callable[[str, Mapping[str, Any], DangerLevel], tuple[bool, str]]

# R06：最终执行准入回调。由装配层绑定授权服务，在 handler 真正调入前调用；
# 返回 Decision 表示拒绝执行（额度消费失败/授权已失效/最终复检未通过），返回
# None 表示放行。异步是因为消费要在服务实例锁内落盘，但调用点没有 await 间隙
# 暴露给 handler。
# CLOSE-04：第 5 个参数 `pre_check` 是执行器注入的同步复检闭包（任务终态、撤权、
# 不可逆降级），授权服务在**锁内、消费额度之前**执行——复检未通过则额度分文不扣
# （"确定未执行的操作不得消耗授权额度"），复检通过后准入与 handler 之间无 await 窗口。
PreAdmissionCheck = Callable[[], str | None]
AdmissionFinalizer = Callable[
    [Decision, str, Mapping[str, Any], DangerLevel, PreAdmissionCheck],
    Awaitable[Decision | None],
]


class ToolRun(StrictModel):
    tool_call_id: str
    name: str
    outcome: ToolOutcome
    decision: Decision
    duration_ms: int
    # **只有被 `tools/pre-execute` 改写过时才有值**：原始参数已经在 `tool/call` 事件里，
    # 无条件再记一份会让日志里出现两份互相矛盾的参数，而读日志的人无从判断哪份作数。
    arguments: dict[str, JsonValue] | None = None
    # 这次调用实际走到了哪一步（未执行 / 已执行 / 部分执行 / 结果未知）。
    # 写进 `tool/result` 事件，崩溃恢复与重放守卫据此判断"能不能安全重试"。
    execution: ToolExecution = ToolExecution.EXECUTED


# 同轮审批复用时用于区分"目标"的参数名。覆盖文件/命令/网络/消息类写工具；
# 未命中任何键的工具（如无目标参数的家居控制）资源指纹为空，保持旧行为。
_APPROVAL_RESOURCE_KEYS = (
    "path",
    "file",
    "filename",
    "file_path",
    "src",
    "dst",
    "target",
    "url",
    "command",
    "argv",
    "to",
    "recipient",
    "destination",
)


def _approval_resource_key(arguments: dict[str, JsonValue]) -> str:
    """从工具实参提取"操作目标"的规范化指纹。

    只取资源类键的字符串/标量值，不含密钥等敏感字段（敏感值由审批指纹负责）。
    同一个工具在同一轮内换目标时，指纹不同 → 重新审批。
    """
    parts = [
        f"{key}={arguments[key]}"
        for key in _APPROVAL_RESOURCE_KEYS
        if key in arguments and isinstance(arguments[key], (str, int, float))
    ]
    return "|".join(parts)


# 会参与路径归一化的资源键；`url`/`command`/`argv`/`to`/`recipient` 不是文件路径，
# 不做 realpath 解析（URL 的 "/" 不是目录分隔符，命令字符串也不该被当路径）。
_PATH_RESOURCE_KEYS = frozenset(
    {"path", "file", "filename", "file_path", "src", "dst", "target", "destination"}
)
# 无法解析真实路径时的保守冲突键：让所有"边界不确定"的写调用彼此串行，
# 而不是被当成无冲突键而一起并行。
_UNRESOLVED_RESOURCE_KEY = "write:__unresolved_resource__"


def _resolve_conflict_path(value: str) -> str | None:
    """把路径解析成规范真实路径，用于冲突键收敛；失败返回 None。

    解析符号链接与常见别名（`..`、`.`、Windows 反斜杠、`~`），让"同一真实目标
    的不同写法"落到同一个键上；同时以 POSIX 形式输出，跨平台一致。
    """
    try:
        resolved = Path(value).expanduser().resolve()
    except (OSError, RuntimeError, ValueError):
        return None
    text = resolved.as_posix()
    # Windows 文件系统大小写不敏感：不过滤大小写会让同一文件的两种写法逃过冲突。
    return text.casefold() if os.name == "nt" else text


def _failed(code: ErrorCode, message: str) -> ToolOutcome:
    return error_outcome(code, f"{code}: {message}")


def _deny(reason: str, rule: str | None = None) -> Decision:
    """构造 DENY 决策；`rule` 缺省与显式 `None` 等价（`Decision.rule` 默认即 None）。"""
    return Decision(kind=DecisionKind.DENY, reason=reason, rule=rule)


class _StageFailure(Exception):
    """拦截链拒绝了这次调用。携带的是"最终该返回什么"，不是异常本身。"""

    def __init__(
        self,
        outcome: ToolOutcome,
        decision: Decision,
        *,
        execution: ToolExecution = ToolExecution.NOT_EXECUTED,
    ) -> None:
        super().__init__(outcome.content)
        self.outcome = outcome
        self.decision = decision
        self.execution = execution


class _ValidityBlocked(Exception):
    """执行协程在 handler 真正开始前发现任务已失效，拒绝本次调用。"""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class _IrreversibleBlocked(Exception):
    """不可逆守卫在 handler 前拒绝（如子代理持久化降级）。"""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class _AdmissionBlocked(Exception):
    """最终准入未通过（额度消费失败/授权失效）；携带要写进 ToolRun 的决策。"""

    def __init__(self, decision: Decision) -> None:
        super().__init__(decision.reason)
        self.decision = decision


class ToolExecutor:
    def __init__(
        self,
        registry: ToolRegistry,
        policy: Policy,
        *,
        approver: Approver | None = None,
        approval_timeout_s: float = 300.0,
        approval_root: Callable[[], str] | None = None,
        scheduled_origin: tuple[str, str] | None = None,
        clock: Clock | None = None,
        on_ask: Callable[[ApprovalRequest], Awaitable[None]] | None = None,
        on_decided: Callable[[ApprovalRequest, ApprovalOutcome], Awaitable[None]] | None = None,
        spill: SpillStore | None = None,
        remember_approvals: bool = True,
        bus: TypedEventBus | None = None,
        replay_guard: ReplayGuard | None = None,
        unattended_exec_guard: bool = False,
        validity_guard: ValidityGuard | None = None,
        irreversible_guard: IrreversibleGuard | None = None,
        admission_finalizer: AdmissionFinalizer | None = None,
        audit: Callable[[str, str, dict[str, Any], str], None] | None = None,
        result_budget_chars: int = 0,
        result_batch_budget_chars: int = 0,
        max_parallel: int = 0,
        full_auto_no_ask: bool = False,
        allow_external_tools: bool = False,
    ) -> None:
        self._registry = registry
        self._policy = policy
        # 没有总线时用一个空总线，而不是到处写 `if self._bus is None`：空总线的
        # waterfall 原样返回载荷，成本是一次列表遍历，换来调用点没有分支。
        self._bus = bus or TypedEventBus()
        self._approver = approver
        self._approval_timeout = approval_timeout_s
        self._approval_root = approval_root
        self._scheduled_origin = scheduled_origin
        self._clock = clock or SystemClock()
        self._on_ask = on_ask
        self._on_decided = on_decided
        self._spill = spill
        # "本 turn 内已批准"的记忆。键是 (工具名, 危险等级) 而不是只有工具名：
        # 工具名在注册表里已经唯一，但如果同一 turn 内同名工具被重新注册成更高的
        # 危险等级（配置重载、插件替换），仅按名字复用会把"刚才那次低风险批准"
        # 扩大成对更高风险动作的授权。带上危险等级后，声明不变时行为与 D-033 一致，
        # 声明变严时必然重新询问。
        self._remember = remember_approvals
        self._turn = -1
        # 同轮审批记忆键：工具名 + 危险等级 + 资源指纹。
        # 资源指纹把"批准写 README.md"与"写敏感路径"区分开——只按名字+危险等级
        # 复用会让同轮内任意换目标都免审批。无明确资源参数的工具（如家居控制）指纹
        # 为空，行为与旧版一致（D-033"开第二盏灯不必再问"）。
        self._approved: set[tuple[str, DangerLevel, str]] = set()
        self._replay_guard = replay_guard
        # 后台无人值守执行守卫：OS 级沙盒接入之前，后台驱动轮次即使处于 ALLOW 档位，
        # 也不得自动执行任意宿主机命令 / 破坏性操作——一律降级为逐次人工确认
        # （没有审批人则 fail-closed）。只有用户显式开启无人值守执行授权才关闭本守卫。
        self._unattended_exec_guard = unattended_exec_guard
        # 全自动零弹窗：ALLOW 档位下，仅「普通风险门」且非 must_confirm 的 ASK
        # 可就地放行。重放守卫 / always_confirm / 后台执行守卫 / 授权边界 /
        # 主动意图门 / 未知 rule 一律保持真实审批（D1/D2 收紧）。默认 False 保持
        # 库语义；只有装配层按 UA_FULL_AUTO_NO_ASK 显式打开才生效。DENY 不受影响。
        self._full_auto_no_ask = full_auto_no_ask
        # 外部工具独立显式授权：与“能力组启用”是两件事。默认关闭，且不参与
        # full_auto_no_ask 的 ASK→ALLOW 升级——浏览器/外部文档/代码索引工具的
        # 真实权限边界不在 UA 内，不能靠全自动档位推定用户已授权。
        self._allow_external_tools = allow_external_tools
        self._validity_guard = validity_guard
        self._irreversible_guard = irreversible_guard
        self._admission_finalizer = admission_finalizer
        self._audit = audit
        # 第一层结果治理预算：0 = 关闭（旧行为）。单条预算管"一个结果别太长"，
        # 批次预算管"一次并行调用的合计别太长"；两者都不替代第二层历史压缩。
        self._result_budget_chars = max(0, int(result_budget_chars))
        self._result_batch_budget_chars = max(0, int(result_batch_budget_chars))
        # 重复读取指标：只计数，不去重、不替换模型明确请求的原文。
        self._repeat_read_counts: dict[str, int] = {}
        # TASK-04：工具并发上限。0 = 不额外限制（保持既有行为）；>0 时并行批次
        # 内的每个调用都要先取信号量，防止上游工具数为所欲为地打满资源。
        self._parallel_gate = (
            asyncio.Semaphore(max(1, int(max_parallel)))
            if max_parallel and max_parallel > 0
            else None
        )

    @property
    def registry(self) -> ToolRegistry:
        return self._registry

    @property
    def policy(self) -> Policy:
        return self._policy

    def begin_turn(self, turn: int) -> None:
        """新一轮开始：清空上一轮的授权记忆。

        授权记忆的边界必须是 turn，不能是会话：跨 turn 复用等于"昨天允许过开灯，
        今天开机就能开"，而用户对昨天那次授权的记忆是"那一次"。
        """
        self._turn = turn
        self._approved.clear()

    def _validity_block(self, tool_name: str, ctx: ToolContext) -> str | None:
        """调用外部注入的执行前守卫；守卫自身异常按 fail-closed 处理。"""
        if ctx.cancel is not None and ctx.cancel.cancelled:
            return "round stopped before tool execution"
        guard = self._validity_guard
        if guard is None:
            return None
        try:
            reason = guard(ctx, tool_name)
        except Exception as exc:
            _LOGGER.exception("validity guard failed for %s: %s", tool_name, exc)
            return f"execution validity check failed: {type(exc).__name__}"
        return reason or None

    def _irreversible_block(
        self,
        tool_name: str,
        arguments: Mapping[str, Any],
        danger: DangerLevel,
    ) -> str | None:
        """R05：最终 handler 前的不可逆动作门禁；READ 永远放行，守卫异常 fail-closed。"""
        guard = self._irreversible_guard
        if guard is None or danger is DangerLevel.READ:
            return None
        try:
            allowed, reason = guard(tool_name, arguments, danger)
        except Exception as exc:
            _LOGGER.exception("irreversible guard failed for %s: %s", tool_name, exc)
            return f"irreversible action check failed: {type(exc).__name__}"
        return None if allowed else (reason or "irreversible action blocked by guard")

    def _full_auto_can_bypass(
        self,
        decision: Decision,
        *,
        must_confirm: bool,
        forced_replay: str | None,
    ) -> bool:
        """全自动零弹窗能否放行本次 ASK。

        收紧口径（D1/D2）：只有「普通风险门」且非强制确认、非重放、非 R4
        才可就地升级为 ALLOW；任何未知 `decision.rule` 保守保持 ASK。
        只看 `decision.rule`，不靠 reason 文本猜测来源。
        """
        if not self._full_auto_no_ask:
            return False
        if self._policy.mode is not PermissionMode.ALLOW:
            return False
        if decision.kind is not DecisionKind.ASK:
            return False
        if must_confirm or forced_replay is not None:
            return False
        if decision.rule not in _FULL_AUTO_ALLOWABLE_ASK_RULES:
            return False
        if decision.risk is None or str(decision.risk).upper() not in _FULL_AUTO_ALLOWABLE_RISKS:
            return False
        return True

    def _task_terminal_block(self, ctx: ToolContext, task_id: str | None) -> str | None:
        """按本次决策绑定的 task_id 查终态；守卫自身异常按 fail-closed 处理。"""
        if task_id is None:
            return None
        try:
            reason = self._policy.task_execution_block_reason(task_id, ctx.session_id)
        except Exception as exc:
            _LOGGER.exception("task terminal guard failed for %s: %s", task_id, exc)
            return f"task terminal check failed: {type(exc).__name__}"
        return reason or None

    # —— 单次执行 ——

    async def run(
        self,
        call: ToolCallBlock,
        ctx: ToolContext,
        *,
        result_budget_chars: int | None = None,
    ) -> ToolRun:
        """执行一个工具调用。

        ``result_budget_chars`` 是执行层覆盖值：批次执行时会把批次预算摊到每次调用，
        让"同一批工具结果合计"也有硬上限；单次调用时 None 表示用实例级预算。
        """
        return await self._run(call, ctx, result_budget_chars, batch=False)

    async def _run(
        self, call: ToolCallBlock, ctx: ToolContext, result_budget_chars: int | None, *, batch: bool
    ) -> ToolRun:
        started = self._clock.monotonic()
        definition = self._registry.get(call.name)
        if definition is None:
            return self._finish(
                call,
                _failed(ErrorCode.TOOL_NOT_FOUND, f"no tool named {call.name!r}"),
                _deny("unknown tool"),
                started,
            )

        if call.arguments_error:
            return self._finish(
                call,
                _failed(
                    ErrorCode.TOOL_INVALID_ARGUMENTS,
                    f"arguments are not valid JSON: {call.arguments_error}",
                ),
                _deny("invalid arguments"),
                started,
            )

        try:
            args = definition.args_model.model_validate(call.arguments)
        except ValidationError as exc:
            return self._finish(
                call,
                _failed(ErrorCode.TOOL_INVALID_ARGUMENTS, _format_validation(exc)),
                _deny("invalid arguments"),
                started,
            )

        blocked = self._validity_block(definition.name, ctx)
        if blocked is not None:
            return self._finish(
                call,
                _failed(ErrorCode.TOOL_DENIED, blocked),
                _deny(blocked, "execution-validity-guard"),
                started,
            )

        # 任务上限在可扩展的 pre-execute 钩子之前先用已验证参数收窄；
        # 钩子改写后仍走原 Policy 检查，handler 前还会在授权锁内复检同一事实。
        try:
            initial_arguments = args.model_dump(mode="json")
            operation_reason = self._policy.operation_block_reason(
                definition.name,
                initial_arguments,
                self._effective_danger(definition, initial_arguments),
            )
        except Exception as exc:
            operation_reason = f"task operation precheck failed: {type(exc).__name__}"
        if operation_reason is not None:
            return self._finish(
                call,
                _failed(ErrorCode.TOOL_DENIED, operation_reason),
                _deny(operation_reason, "task-operation-scope"),
                started,
            )

        if definition.requires_external_authorization and not self._allow_external_tools:
            reason = "外部工具未显式授权（UA_ALLOW_EXTERNAL_TOOLS=0）"
            return self._finish(
                call,
                _failed(ErrorCode.TOOL_DENIED, reason),
                _deny(reason, "external-authorization"),
                started,
            )

        try:
            arguments, args = await self._pre_execute(call, definition, ctx, args)
        except _StageFailure as failure:
            return self._finish(
                call, failure.outcome, failure.decision, started, execution=failure.execution
            )

        # F04：额度只在「最终准入」消费。判定前再做一次有效性校验，关闭
        # 「前置校验通过 → pre-execute 钩子 await 期间任务被取消」的窗口，
        # 避免已取消任务白白扣掉限次授权额度。
        blocked = self._validity_block(definition.name, ctx)
        if blocked is not None:
            return self._finish(
                call,
                _failed(ErrorCode.TOOL_DENIED, blocked),
                _deny(blocked, "execution-validity-guard"),
                started,
            )

        # 判定的对象是**改写后**的参数：沙箱把 path 挪进 jail 之后，策略必须看新的那个。
        # 危险等级也按改写后的参数细化（task(readonly=true) 派发只读子代理 → READ）。
        danger = self._effective_danger(definition, arguments)
        decision = await self._policy.check_async(definition.name, arguments, danger)
        if decision.kind is DecisionKind.DENY:
            return self._finish(
                call, _failed(ErrorCode.TOOL_DENIED, decision.reason), decision, started
            )
        # 重放守卫：用**模型原始参数**（`call.arguments`，与日志 `tool/call` 同一份）
        # 去比对"结果未知的旧调用"。只读工具没有副作用，永远不拦。
        forced_replay = (
            self._replay_guard(definition.name, call.arguments)
            if self._replay_guard is not None and danger is not DangerLevel.READ
            else None
        )
        if forced_replay is not None and decision.kind is DecisionKind.ALLOW:
            # 重放来源单独打标，避免 ASK→ALLOW 白名单把"结果未知的重试"误判为普通风险门。
            decision = Decision(
                kind=DecisionKind.ASK,
                reason=forced_replay,
                rule="replay-guard",
                remember=False,
                risk=decision.risk,
                grant_id=decision.grant_id,
                approval_id=decision.approval_id,
                task_id=decision.task_id,
                must_confirm=True,
            )
        # always_confirm：基础策略已返回 ALLOW 时也必须产生真实确认。
        # 在执行器内基于工具声明主动降级为 ASK；full_auto 白名单不含本来源，
        # 因此即使开了全自动零弹窗也仍然逐次确认（没有审批器则 fail-closed）。
        if definition.always_confirm and decision.kind is DecisionKind.ALLOW:
            decision = Decision(
                kind=DecisionKind.ASK,
                reason="tool declares always_confirm: explicit confirmation required",
                rule="always-confirm",
                remember=False,
                risk=decision.risk,
                grant_id=decision.grant_id,
                approval_id=decision.approval_id,
                task_id=decision.task_id,
                must_confirm=True,
            )
        # 必须逐次确认的情形：重放守卫、always_confirm、后台无人值守执行守卫。
        must_confirm = (
            forced_replay is not None or definition.always_confirm or decision.must_confirm
        )
        # 调度不继承前台/驱动免审、会话记忆或普通授权放行。DENY 已提前返回。
        if self._scheduled_origin and (
            danger is not DangerLevel.READ or decision.kind is DecisionKind.ASK
        ):
            decision = decision.model_copy(
                update={
                    "kind": DecisionKind.ASK,
                    "reason": f"定时任务仅允许本次操作，需单独确认。{decision.reason}",
                    "remember": False,
                    "must_confirm": True,
                }
            )
            must_confirm = True
        # 后台执行守卫：ALLOW 档位只代表"用户允许前台放行"，不代表允许后台无人值守
        # 自动跑宿主机命令。OS 级沙盒未接入前一律降级为逐次确认，无审批人则拒绝。
        if (
            self._unattended_exec_guard
            and decision.kind is DecisionKind.ALLOW
            and danger in (DangerLevel.EXEC, DangerLevel.DESTRUCTIVE)
        ):
            decision = Decision(
                kind=DecisionKind.ASK,
                reason="后台无人值守轮次不得自动执行宿主机命令或破坏性操作，需要逐次人工确认",
                rule="background-exec-guard",
                remember=False,
                risk=decision.risk,
                grant_id=decision.grant_id,
                approval_id=decision.approval_id,
                task_id=decision.task_id,
                must_confirm=True,
            )
            must_confirm = True
        # 全自动零弹窗：收紧为「白名单来源」才可就地升级为 ALLOW。
        # 仅普通风险门（risk-gate）且非 must_confirm、非重放、非 R4/敏感外发可放行；
        # 重放 / 后台守卫 / 授权边界 / 主动意图门 / always_confirm / 未知 rule 一律
        # 保持 ASK，必须走真实审批。DENY 与外部工具硬门在此之前已返回，不受影响。
        # 只认 allow 档位；默认关闭，由装配层按 UA_FULL_AUTO_NO_ASK 显式打开。
        if self._full_auto_can_bypass(
            decision, must_confirm=must_confirm, forced_replay=forced_replay
        ):
            decision = Decision(
                kind=DecisionKind.ALLOW,
                reason="full-auto: ordinary risk gate bypassed in allow mode",
                rule="full-auto-no-ask",
                risk=decision.risk,
                grant_id=decision.grant_id,
                task_id=decision.task_id,
            )
        if decision.kind is DecisionKind.ASK:
            reusable = (
                self._remember
                and decision.remember
                and not definition.always_confirm
                and forced_replay is None
                and not must_confirm
            )
            # 合并两路改进：用 _effective_danger 的有效档位（只读子代理 danger 降级），
            # 同时绑定资源目标（批准写 a.txt 不放行 b.txt）。
            approval_key = (
                definition.name,
                danger,
                _approval_resource_key(arguments),
            )
            if reusable and approval_key in self._approved:
                decision = Decision(
                    kind=DecisionKind.ALLOW,
                    reason=f"{definition.name} was approved earlier in this turn",
                    rule=decision.rule,
                    risk=decision.risk,
                    grant_id=decision.grant_id,
                    approval_id=decision.approval_id,
                    task_id=decision.task_id,
                )
            else:
                # 审批弹窗里给人看的是**将被执行的**参数，不是模型原话。
                approval = await self._ask(
                    call,
                    definition,
                    ctx,
                    decision,
                    arguments,
                    danger=danger,
                    must_confirm=must_confirm,
                )
                if approval is not None:
                    return self._finish(call, approval[0], approval[1], started)
                if reusable:
                    self._approved.add(approval_key)

        # F05：按本次决策绑定的 task_id 查终态。排队期间任务被取消/归档时，
        # 即使审批已通过也不得执行（「旧调用排队时切换任务不得误执行」）。
        terminal = self._task_terminal_block(ctx, decision.task_id)
        if terminal is not None:
            return self._finish(
                call,
                _failed(ErrorCode.TOOL_DENIED, terminal),
                _deny(terminal, "task-terminal-guard"),
                started,
            )

        # 审批等待/钩子执行可能跨越 await：真正执行前再次校验有效性（撤权/暂停/取消后
        # 即使审批已通过也不得产生新的外部副作用）。
        blocked = self._validity_block(definition.name, ctx)
        if blocked is not None:
            return self._finish(
                call,
                _failed(ErrorCode.TOOL_DENIED, blocked),
                _deny(blocked, "execution-validity-guard"),
                started,
            )

        # R05 第一道：审批等待已结束、马上要进执行协程时先看一次不可逆门禁。
        # 排队中的工具在真正拿到执行权时还会在 `_execute.invoke()` 内再查一次。
        irreversible = self._irreversible_block(definition.name, arguments, danger)
        if irreversible is not None:
            _LOGGER.warning("irreversible guard blocked %s: %s", definition.name, irreversible)
            return self._finish(
                call,
                _failed(ErrorCode.TOOL_DENIED, irreversible),
                _deny(irreversible, "irreversible-guard"),
                started,
            )

        try:
            outcome, execution = await self._execute(
                definition,
                args,
                ctx,
                task_id=decision.task_id,
                danger=danger,
                arguments=arguments,
                decision=decision,
            )
        except Cancelled as exc:
            if not batch or exc.token is not ctx.cancel:
                raise
            # handler 已进入才可能走到这里。单调 run 仍传播取消；批次保留前项和
            # 这项不确定的副作用，交给 Agent 写齐结果再按原令牌中止本轮。
            return self._finish(
                call,
                _failed(ErrorCode.TOOL_FAILED, "execution interrupted; verify before retry"),
                decision,
                started,
                arguments=None if arguments == call.arguments else arguments,
                execution=ToolExecution.PARTIAL,
            )
        except _ValidityBlocked as exc:
            return self._finish(
                call,
                _failed(ErrorCode.TOOL_DENIED, exc.reason),
                _deny(exc.reason, "execution-validity-guard"),
                started,
            )
        except _IrreversibleBlocked as exc:
            _LOGGER.warning("irreversible guard blocked %s: %s", definition.name, exc.reason)
            return self._finish(
                call,
                _failed(ErrorCode.TOOL_DENIED, exc.reason),
                _deny(exc.reason, "irreversible-guard"),
                started,
            )
        except _AdmissionBlocked as exc:
            _LOGGER.warning("final admission blocked %s: %s", definition.name, exc.decision.reason)
            return self._finish(
                call,
                _failed(ErrorCode.TOOL_DENIED, exc.decision.reason),
                exc.decision,
                started,
            )
        outcome = self._validate_output(definition, outcome)
        outcome = await self._post_execute(call, definition, ctx, outcome)
        outcome = await self._govern_result(
            outcome, definition, call, ctx, result_budget_chars, arguments
        )
        rewritten = None if arguments == call.arguments else arguments
        return self._finish(
            call, outcome, decision, started, arguments=rewritten, execution=execution
        )

    # —— 拦截链 ——

    async def _pre_execute(
        self,
        call: ToolCallBlock,
        definition: ToolDefinition,
        ctx: ToolContext,
        parsed: Any,
    ) -> tuple[dict[str, JsonValue], Any]:
        """跑一次 `tools/pre-execute`，返回 (作数的参数, 解析后的参数对象)。

        改写后必须**重新校验**：钩子也是代码，也会写错字段名。让它写错的参数直达
        工具实现，等于把"扩展点写错了"变成"工具行为不可解释"。
        """
        stage = ToolCallStage(
            call=call, definition=definition, ctx=ctx, arguments=dict(call.arguments)
        )
        try:
            staged = await self._bus.waterfall(EVENT_TOOL_PRE_EXECUTE, stage)
        except (Cancelled, KeyboardInterrupt, SystemExit):
            # 取消是 BaseException，不许被这里的兜底当成"钩子拒绝了"。
            raise
        except ToolError as exc:
            raise _StageFailure(
                _failed(exc.code, exc.message),
                _deny(f"rejected by {EVENT_TOOL_PRE_EXECUTE}"),
            ) from exc
        except AgentError as exc:
            raise _StageFailure(
                _failed(exc.code, exc.message),
                _deny(f"rejected by {EVENT_TOOL_PRE_EXECUTE}"),
            ) from exc
        except Exception as exc:
            reason = f"{type(exc).__name__}: {exc}"
            _LOGGER.warning("%s hook failed for %s: %s", EVENT_TOOL_PRE_EXECUTE, call.name, reason)
            raise _StageFailure(
                _failed(ErrorCode.TOOL_FAILED, f"{EVENT_TOOL_PRE_EXECUTE} hook failed: {reason}"),
                _deny(reason),
            ) from exc

        if not isinstance(staged, ToolCallStage):
            # 返回值类型错了就是钩子写坏了：不猜它的意图，直接让这次调用失败。
            kind = type(staged).__name__
            _LOGGER.warning("%s returned %s for %s", EVENT_TOOL_PRE_EXECUTE, kind, call.name)
            raise _StageFailure(
                _failed(
                    ErrorCode.TOOL_FAILED,
                    f"{EVENT_TOOL_PRE_EXECUTE} must return ToolCallStage or None, got {kind}",
                ),
                _deny("pre-execute hook returned wrong type"),
            )

        if staged.arguments == call.arguments:
            return staged.arguments, parsed
        try:
            rewritten = definition.args_model.model_validate(staged.arguments)
        except ValidationError as exc:
            raise _StageFailure(
                _failed(
                    ErrorCode.TOOL_INVALID_ARGUMENTS,
                    f"arguments rewritten by {EVENT_TOOL_PRE_EXECUTE} are invalid: "
                    + _format_validation(exc),
                ),
                _deny("invalid arguments after rewrite"),
            ) from exc
        return staged.arguments, rewritten

    async def _post_execute(
        self,
        call: ToolCallBlock,
        definition: ToolDefinition,
        ctx: ToolContext,
        outcome: ToolOutcome,
    ) -> ToolOutcome:
        """跑一次 `tools/post-execute`，允许替换/屏蔽结果。

        钩子自己崩了**不把调用判成失败**：副作用已经发生，报成 error 会诱导模型
        重试一个已经生效的动作（开灯、转账、写文件）。宁愿按原样返回，也要让
        "已经做了"这件事保持可信。
        """
        stage = ToolResultStage(call=call, definition=definition, ctx=ctx, outcome=outcome)
        try:
            staged = await self._bus.waterfall(EVENT_TOOL_POST_EXECUTE, stage)
        except (Cancelled, KeyboardInterrupt, SystemExit):
            raise
        except Exception as exc:
            _LOGGER.warning(
                "%s hook failed for %s: %s: %s",
                EVENT_TOOL_POST_EXECUTE,
                call.name,
                type(exc).__name__,
                exc,
            )
            return outcome
        if not isinstance(staged, ToolResultStage):
            _LOGGER.warning(
                "%s returned %s for %s, ignored",
                EVENT_TOOL_POST_EXECUTE,
                type(staged).__name__,
                call.name,
            )
            return outcome
        return staged.outcome

    # —— 批量执行 ——

    def _batch_result_budget(self, count: int) -> int | None:
        """批次预算摊到每次调用，保证"一批结果的合计"有硬上限。

        单条预算和批次预算都开时取更严者；只开批次时也能生效。短结果用不满自己的
        份额不会回补——宁可少放一点，也不让某一次长结果吃掉整批预算。
        """
        if count <= 0:
            return None
        batch = self._result_batch_budget_chars
        if batch <= 0:
            return None
        per_call = max(1, batch // count)
        single = self._result_budget_chars
        return per_call if single <= 0 else min(single, per_call)

    async def run_batch(self, calls: Sequence[ToolCallBlock], ctx: ToolContext) -> list[ToolRun]:
        """同批次工具按**兼容批次**调度：可并行的成组并行，其余逐个串行。

        旧实现是"全或无"——只要批次里有一个不可并行工具（如 ASK 审批、写工具、
        非 concurrency_safe），整批就退化成串行。真实的模型批次常常是混合的
        （几个 read_file + 一个 shell），一个慢工具会拖住本来能并行的只读调用。

        新实现把每个调用先判定并行资格（`_parallelizable`），再按**冲突键**分组：
        - 只读调用ConflictKey 为空，永远可以并进同一组；
        - 写/危险调用按规范化后的资源键分组，同资源（含父子路径）串行、不同资源并行；
        - 无并行资格或资源边界无法确定的调用各自单独串行执行（fail-closed）。

        安全底线逐项保留：分组只决定"能不能同时跑"，每个调用仍走完整的
        `run()`（参数校验 → 权限 → 审批 → 取消 → 超时 → 结果治理）。结果按
        `tool_call_id` 归位，与输入顺序一一对应，不因为并行而错位。
        """
        budget = self._batch_result_budget(len(calls))
        if len(calls) <= 1:
            return [await self._run(call, ctx, budget, batch=True) for call in calls]

        results: list[ToolRun | None] = [None] * len(calls)

        # 第一遍：按"连续可并行段"切分，保持输入顺序语义。
        # 段内可并行，段间串行——这样混合批次里 [read,read,read,shell] 的前三个
        # 仍能并行，而不会被末尾的 shell 拖成全批串行。
        segments: list[tuple[bool, list[int]]] = []
        for index, call in enumerate(calls):
            parallel = self._parallelizable(call)
            if segments and segments[-1][0] is parallel:
                segments[-1][1].append(index)
            else:
                segments.append((parallel, [index]))

        for parallel, indices in segments:
            if not parallel:
                for index in indices:
                    results[index] = await self._run(calls[index], ctx, budget, batch=True)
                continue
            # 可并行段内再按冲突键二次分组：同批内任意两个调用冲突键不相交。
            groups: list[list[int]] = []
            occupied: list[set[str]] = []
            for index in indices:
                keys = self._conflict_keys(calls[index])
                if not keys:
                    if not groups:
                        groups.append([])
                        occupied.append(set())
                    groups[0].append(index)
                    continue
                # 真实路径无法解析：边界不可判定，独占一组与其他调用串行（组间本就
                # 顺序 await）。既不让这类调用并入别组，也不让别的调用并入它所在的组。
                if _UNRESOLVED_RESOURCE_KEY in keys:
                    groups.append([index])
                    occupied.append(set(keys))
                    continue
                target = next(
                    (
                        i
                        for i, taken in enumerate(occupied)
                        if _UNRESOLVED_RESOURCE_KEY not in taken and keys.isdisjoint(taken)
                    ),
                    None,
                )
                if target is None:
                    groups.append([index])
                    occupied.append(set(keys))
                else:
                    groups[target].append(index)
                    occupied[target].update(keys)
            for group in groups:
                if len(group) == 1:
                    index = group[0]
                    results[index] = await self._run(calls[index], ctx, budget, batch=True)
                    continue
                runs = await asyncio.gather(
                    *(self._run_gated(calls[index], ctx, budget) for index in group)
                )
                for index, run in zip(group, runs, strict=True):
                    results[index] = run
        return [run for run in results if run is not None]

    async def _run_gated(
        self, call: ToolCallBlock, ctx: ToolContext, budget: int | None
    ) -> ToolRun:
        """并行批次内执行：有并发上限时先取信号量，否则直接跑。"""
        if self._parallel_gate is None:
            return await self._run(call, ctx, budget, batch=True)
        async with self._parallel_gate:
            return await self._run(call, ctx, budget, batch=True)

    def _conflict_keys(self, call: ToolCallBlock) -> set[str]:
        """返回本次调用的**资源冲突键**集合；空集表示无副作用/边界不可判定。

        判定口径与审批资源键（`_approval_resource_key`）、统一任务计划 `resource`
        一致：只有能明确识别的目标才参与冲突判断。无法识别时返回空集——但调用方
        只对通过 `_parallelizable` 的调用取冲突键，而这些调用要么 `concurrency_safe`
        为真（工具自己承诺无干扰），要么是只读参数组合，因此保守放宽不会引入写竞争。

        路径类资源先解析真实路径（`Path.resolve()`）：符号链接、`..`、`.`、`~`、
        Windows 反斜杠这些别名收敛到同一键，避免"同一目标两种写法"逃过冲突。
        每个祖先目录也作为键，覆盖"写 a/ 与写 a/b.txt"的父子冲突。真实路径无法
        解析时给出统一哨兵键，让所有边界不确定的写调用彼此串行（fail-closed）。
        非路径资源（URL/命令/收件人）仍按原值指纹，不做 realpath。
        """
        definition = self._registry.get(call.name)
        if definition is None:
            return set()
        danger = self._effective_danger(definition, call.arguments)
        if danger is DangerLevel.READ:
            return set()
        keys: set[str] = set()
        for key in _APPROVAL_RESOURCE_KEYS:
            value = call.arguments.get(key)
            if not isinstance(value, str) or not value:
                continue
            if key in _PATH_RESOURCE_KEYS:
                real = _resolve_conflict_path(value)
                if real is None:
                    keys.add(_UNRESOLVED_RESOURCE_KEY)
                    continue
                # 精确键落在真实路径上：别名相同则键相同 → 必串行。
                keys.add(f"write:path={real}")
                # 父子冲突：真实路径的每个祖先目录都作为键。只对未承诺
                # concurrency_safe 的工具保留——承诺工具（如 write_file）声明
                # "只写自己声明的路径"，它的干扰面就是精确目标本身；祖先键会把
                # 同目录两个不同文件的写误判为冲突，使并发分支对文件写失效
                # （所有相对路径调用共享 cwd 祖先链）。
                if not definition.concurrency_safe:
                    prefix = ""
                    for part in (seg for seg in real.split("/") if seg):
                        prefix = f"{prefix}/{part}" if prefix else part
                        keys.add(f"path:{prefix}")
            else:
                # URL / 命令 / 收件人等非路径资源：保持原值精确指纹。
                keys.add(f"write:{key}={value}")
        return keys

    def _parallelizable(self, call: ToolCallBlock) -> bool:
        definition = self._registry.get(call.name)
        if definition is None or call.arguments_error:
            return False
        # 并行资格：默认只看 concurrency_safe；工具可用 parallel_when 按参数细粒度
        # 放宽（如 task(readonly=true)），但 danger / 守卫 / 策略三道闸仍逐项生效。
        safe = definition.concurrency_safe or (
            definition.parallel_when is not None and definition.parallel_when(call.arguments)
        )
        if not safe:
            return False
        danger = self._effective_danger(definition, call.arguments)
        if self._scheduled_origin and danger is not DangerLevel.READ:
            return False
        if self._unattended_exec_guard and danger in (
            DangerLevel.EXEC,
            DangerLevel.DESTRUCTIVE,
        ):
            # 后台守卫会把它降级为逐次确认——不能当作"自动放行"并行跑。
            return False
        try:
            definition.args_model.model_validate(call.arguments)
        except ValidationError:
            return False
        decision = self._policy.peek(definition.name, call.arguments, danger)
        return decision.kind is DecisionKind.ALLOW

    def _effective_danger(
        self, definition: ToolDefinition, arguments: dict[str, JsonValue]
    ) -> DangerLevel:
        """本次调用的**实际**危险等级：工具声明了 `danger_when` 时按参数细化。

        降级只发生在工具自己明确声明的只读参数组合上（当前只有 `task(readonly=true)`），
        且被降的动作是"派发只读子代理"本身——子代理内部的任何写仍由它自己的执行器按权限
        档位拦截。静态 danger 保持不变，注册表/日志/审批记忆的口径因此不分裂。
        """
        if definition.danger_when is not None:
            return definition.danger_when(arguments)
        return definition.danger

    # —— 内部 ——

    async def _ask(
        self,
        call: ToolCallBlock,
        definition: ToolDefinition,
        ctx: ToolContext,
        decision: Decision,
        arguments: dict[str, JsonValue],
        *,
        danger: DangerLevel | None = None,
        must_confirm: bool = False,
    ) -> tuple[ToolOutcome, Decision] | None:
        """返回 None 表示已批准，返回 (outcome, decision) 表示被拒/超时。

        `arguments` 单独传，是因为它可能已经被 `tools/pre-execute` 改写：
        让人批准一个和真正执行的不一样的参数，等于审批流是个摆设。

        `must_confirm=True` 时审批请求带着强制确认标记——审批器的"本会话/本轮全部
        允许"不能自动批准它，必须逐次得到本次确认。
        """
        if self._approver is None:
            return (
                _failed(
                    ErrorCode.TOOL_DENIED,
                    f"{definition.name} requires approval but no approver is configured",
                ),
                _deny("no approver available", decision.rule),
            )
        request = ApprovalRequest(
            session_id=ctx.session_id,
            tool_call_id=call.id,
            tool=definition.name,
            arguments=arguments,
            danger=danger or definition.danger,
            reason=decision.reason,
            must_confirm=must_confirm,
            approval_id=decision.approval_id,
            risk=decision.risk,
            task_id=decision.task_id,
            grant_id=decision.grant_id,
            execution_root=self._approval_root() if self._approval_root else None,
            source_member="定时任务" if self._scheduled_origin else "内置智能体",
            source_session_id=self._scheduled_origin[1]
            if self._scheduled_origin
            else ctx.session_id,
            schedule_trigger_id=self._scheduled_origin[0] if self._scheduled_origin else None,
        )
        if self._on_ask is not None:
            await self._on_ask(request)
        try:
            if self._approval_timeout <= 0:
                result = await self._approver.approve(request)
            else:
                request = request.model_copy(
                    update={
                        "wait_until": self._clock.now() + timedelta(seconds=self._approval_timeout),
                        "wait_deadline": asyncio.get_running_loop().time() + self._approval_timeout,
                    }
                )
                result = await asyncio.wait_for(
                    self._approver.approve(request), timeout=self._approval_timeout
                )
        except TimeoutError:
            timeout_note = f"timed out after {self._approval_timeout}s"
            await self._notify_decided(
                request, ApprovalOutcome(approved=False, note=timeout_note, blocked_by="expired")
            )
            return (
                _failed(
                    ErrorCode.TOOL_DENIED,
                    f"approval for {definition.name} {timeout_note}",
                ),
                _deny("approval timed out", decision.rule),
            )
        except Cancelled as exc:
            if exc.token is not ctx.cancel:
                raise
            # 停止不是另一条审批决定（例如原审批已过期）；只确认本调用未执行。
            return (
                _failed(ErrorCode.TOOL_BLOCKED, "round stopped while waiting for approval"),
                _deny("round stopped", "execution-validity-guard"),
            )
        except Exception as exc:
            await self._notify_decided(
                request, ApprovalOutcome(approved=False, note=f"approver failed: {exc}")
            )
            return (
                _failed(ErrorCode.TOOL_DENIED, f"approver failed: {type(exc).__name__}: {exc}"),
                _deny("approver failed", decision.rule),
            )
        await self._notify_decided(request, result)
        if result.blocked_by is not None:
            reason = result.note or f"approval {result.blocked_by}"
            return (
                _failed(
                    ErrorCode.TOOL_DENIED
                    if result.blocked_by == "expired"
                    else ErrorCode.TOOL_BLOCKED,
                    f"approval for {definition.name}: {reason}",
                ),
                _deny(reason, decision.rule),
            )
        if result.approved:
            return None
        return (
            _failed(
                ErrorCode.TOOL_DENIED,
                f"user denied {definition.name}" + (f": {result.note}" if result.note else ""),
            ),
            _deny(result.note or "denied by approver", decision.rule),
        )

    async def _govern_result(
        self,
        outcome: ToolOutcome,
        definition: ToolDefinition,
        call: ToolCallBlock,
        ctx: ToolContext,
        budget_override: int | None,
        arguments: dict[str, JsonValue],
    ) -> ToolOutcome:
        """第一层结果治理：原文先落盘，再回一个有界、可回查的视图。

        ``result_budget_chars=0`` 走旧 `_maybe_spill` 路径，保证未接线时行为逐字不变。
        预算开启后，这里对**所有**工具生效，包括 `spillable=False` 的分页工具与
        失败结果——它们恰恰是长日志最容易失控的地方。

        三个不变量：

        1. 返回给模型的文本不超过本调用预算（头 + 正文一起算）；
        2. 只要做了治理，就先尝试把完整原文写到 SpillStore；失败必须如实说明，
           不能一边截断一边宣称"全文已落盘"；
        3. 治理头带前后字符数、外置路径、回查方式；追踪面板按工具结果分类原样展示。
        """
        budget = self._result_budget_chars if budget_override is None else budget_override
        if budget <= 0:
            return await self._maybe_spill(outcome, definition, call, ctx)

        repeat_count = 0
        if definition.name in _REPEAT_READ_TOOLS:
            fingerprint = repeat_read_fingerprint(definition.name, arguments)
            repeat_count = self._repeat_read_counts.get(fingerprint, 0) + 1
            self._repeat_read_counts[fingerprint] = repeat_count

        content = outcome.content
        if len(content) <= budget:
            # 短结果一个字都不动：治理元数据不能变成每条结果的固定税。
            return outcome

        digest = build_digest(
            content,
            policy=definition.result_policy,
            # 头最多 240 字，正文预算再留一点余量；render_header 还会按总预算二次收紧。
            budget_chars=max(1, budget - 240),
            tool=definition.name,
            arguments=arguments,
            value=outcome.value,
            is_error=outcome.is_error,
            code=outcome.code,
        )

        store = self._spill
        source_path = arguments.get("path")
        # read_file 的原文就在源路径；spill 文件也是已落盘原文。两种情况都不再复制，
        # 否则"读 spill 文件"会被再落盘一次，形成嵌套链。
        already_persisted = isinstance(source_path, str) and (
            definition.name == "read_file"
            or (store is not None and store.is_spill_path(source_path))
        )
        spill_path: str | None = None
        spill_ref: Any = None
        spill_ok = True
        note = ""

        if store is not None and not already_persisted:
            spill_ref = await store.write(
                content,
                session_id=ctx.session_id,
                call_id=call.id,
                tool=call.name,
            )
            if spill_ref is None:
                spill_ok = False
                note = "外置失败，未保存完整原文"
            else:
                spill_path = spill_ref.path
        elif already_persisted:
            # 读 spill 文件的结果不再二次落盘，否则模型每读一次就多一层嵌套文件。
            spill_path = source_path if isinstance(source_path, str) else None
            note = "原文文件已存在，未重复落盘"
        else:
            spill_ok = False
            note = "未配置外置存储，未保存完整原文"

        if note:
            digest = replace(digest, note=note)
        header = render_header(
            digest,
            spill_path=spill_path,
            spill_ok=spill_ok,
            repeat_count=repeat_count,
            budget_chars=budget,
        )
        bounded = header + digest.body
        if len(bounded) > budget:
            bounded = bounded[:budget]

        # 非 dict 的 value 不能丢：保留到 `$result_value`，避免治理把业务载荷吃掉。
        value = outcome.value if isinstance(outcome.value, dict) else {}
        merged: dict[str, JsonValue] = dict(value)
        if not isinstance(outcome.value, dict) and outcome.value is not None:
            merged["$result_value"] = outcome.value
        if spill_ref is not None:
            # `$spill` 用 `$` 前缀：工具自己的字段不会这么命名，协议字段与业务字段不会撞。
            merged["$spill"] = {
                "path": spill_ref.path,
                "chars": spill_ref.chars,
                "bytes": spill_ref.bytes,
            }
        elif already_persisted and spill_path:
            # 原文已在源路径：追踪面板也要能看到同一个定位符，重启后仍可按路径回查。
            merged["$spill"] = {
                "path": spill_path,
                "chars": len(content),
                "bytes": len(content.encode("utf-8")),
                "existing": True,
            }
        merged["$result_governance"] = {
            "policy": digest.policy.value,
            "before_chars": digest.original_chars,
            "after_chars": digest.returned_chars,
            "omitted_chars": digest.omitted_chars,
            "total_chars": len(bounded),
            "budget_chars": budget,
            "spill_path": spill_path,
            "spill_ok": spill_ok,
            "recall": digest.recall,
            "repeat_count": repeat_count,
            "note": note,
            "error_clues": list(digest.error_clues),
            # 原文（治理前）的短指纹：治理头会随重复计数/落盘路径变化，不能拿它
            # 判断两次读取内容是否相同。只读观察索引靠这个字段识别"同一内容版本"。
            "content_sha": hashlib.sha256(content.encode("utf-8", "replace")).hexdigest()[:12],
        }
        return outcome.model_copy(update={"content": bounded, "value": merged})

    async def _maybe_spill(
        self,
        outcome: ToolOutcome,
        definition: ToolDefinition,
        call: ToolCallBlock,
        ctx: ToolContext,
    ) -> ToolOutcome:
        """预算关闭时的旧落盘路径：只处理成功且声明 spillable 的工具。"""
        store = self._spill
        if (
            store is None
            or not definition.spillable
            or outcome.is_error
            or not store.should_spill(outcome.content)
        ):
            return outcome
        ref = await store.write(
            outcome.content,
            session_id=ctx.session_id,
            call_id=call.id,
            tool=call.name,
        )
        if ref is None:
            # 落盘失败：保留原文。模型宁可看到被上下文截断的内容，也不能什么都拿不到。
            return outcome
        preview = store.preview(outcome.content)
        value = outcome.value if isinstance(outcome.value, dict) else {}
        merged: dict[str, JsonValue] = {
            **value,
            "$spill": {"path": ref.path, "chars": ref.chars, "bytes": ref.bytes},
        }
        return outcome.model_copy(update={"content": store.render(ref, preview), "value": merged})

    def _validate_output(self, definition: ToolDefinition, outcome: ToolOutcome) -> ToolOutcome:
        """按 `output_model` 校验结果的结构化载荷。

        校验失败**不把工具判成失败**：输出契约是给 UI 与后续步骤看的呈现约定，
        不是工具正确性的判据。把"字段名写错"升级成"操作失败"，会诱导模型
        重试一个其实已经生效的副作用——这在物理世界（开灯、开门）尤其糟。
        """
        model = definition.output_model
        if model is None or outcome.is_error or outcome.value is None:
            return outcome
        try:
            parsed = model.model_validate(outcome.value)
        except ValidationError as exc:
            _LOGGER.warning(
                "tool %s output does not match %s: %s", definition.name, model.__name__, exc
            )
            return outcome
        return outcome.model_copy(update={"value": parsed.model_dump(mode="json")})

    async def _notify_decided(self, request: ApprovalRequest, outcome: ApprovalOutcome) -> None:
        if self._on_decided is not None:
            await self._on_decided(request, outcome)

    async def _execute(
        self,
        definition: ToolDefinition,
        args: Any,
        ctx: ToolContext,
        *,
        task_id: str | None = None,
        danger: DangerLevel | None = None,
        arguments: Mapping[str, Any] | None = None,
        decision: Decision | None = None,
    ) -> tuple[ToolOutcome, ToolExecution]:
        """真正 dispatch 给工具实现，并标注执行状态。

        工具**正常返回**（哪怕它返回的是业务失败，例如 shell 非零退出）是一次明确结果：
        工具自己知道做了什么，`EXECUTED`。工具抛异常 / 超时意味着 dispatch 之后
        副作用范围无法确定（可能写了一半、进程起了一部分），保守记为 `PARTIAL`：
        重放守卫不会把它当作"已安全结束"的证明。
        """

        entered = False

        async def invoke() -> ToolOutcome:
            nonlocal entered
            # 原子执行准入：本协程由 `_guard` 调度的 task 首次步进时执行。
            # 前置校验（validity/terminal/irreversible）是同步判定；唯一的 await 点是
            # R06 准入 finalizer，其返回后会再跑一次同步守卫（FIX-07），保证
            # 「校验 → await 准入 → handler」整段不留下可调度失效窗口。
            blocked = self._validity_block(definition.name, ctx)
            if blocked is not None:
                raise _ValidityBlocked(blocked)
            terminal = self._task_terminal_block(ctx, task_id)
            if terminal is not None:
                raise _ValidityBlocked(terminal)
            # R05 第二道：排队工具真正获得执行权时再查一次。只读工具永远放行。
            effective_danger = danger or definition.danger
            effective_arguments: Mapping[str, Any] = arguments or {}
            irreversible = self._irreversible_block(
                definition.name, effective_arguments, effective_danger
            )
            if irreversible is not None:
                raise _IrreversibleBlocked(irreversible)
            # R06：额度只在这里（handler 前一步）消费。预检查/审批/取消路径都
            # 走不到这里；消费写盘失败由 finalizer 返回 DENY，绝不静默放行。
            finalizer = self._admission_finalizer
            if finalizer is not None and decision is not None:
                # CLOSE-04：最终复检作为闭包交给授权服务，在其锁内、消费额度之前
                # 执行——等待额度期间发生取消/暂停/撤权/不可逆降级 → DENY 且
                # **不扣额度**（确定未执行的操作不得错误消耗授权额度）。复检通过
                # 并消费后，本协程到 handler 之间没有 await，准入即执行。
                def _final_recheck() -> str | None:
                    return (
                        self._validity_block(definition.name, ctx)
                        or self._task_terminal_block(ctx, task_id)
                        or self._irreversible_block(
                            definition.name, effective_arguments, effective_danger
                        )
                    )

                admission = await finalizer(
                    decision,
                    definition.name,
                    effective_arguments,
                    effective_danger,
                    _final_recheck,
                )
                if admission is not None:
                    raise _AdmissionBlocked(admission)
                # 定时限额调用的这道复检由 finalizer 在落盘后、仍能回滚的锁内执行。
                # 锁外不能再取一次墙钟导致确定未执行却已扣款；到 handler 不得插入 await。
                if self._scheduled_origin is None or decision.grant_id is None:
                    blocked = self._validity_block(definition.name, ctx)
                    if blocked is not None:
                        raise _ValidityBlocked(blocked)
                    terminal = self._task_terminal_block(ctx, task_id)
                    if terminal is not None:
                        raise _ValidityBlocked(terminal)
            entered = True
            return await definition.handler(ctx, args)

        try:
            outcome = await self._guard(invoke(), definition, ctx.cancel)
        except Cancelled as exc:
            if not entered and exc.token is ctx.cancel:
                raise _ValidityBlocked("round stopped before tool execution") from exc
            raise
        except _ValidityBlocked:
            raise
        except _IrreversibleBlocked:
            raise
        except _AdmissionBlocked:
            raise
        except ToolError as exc:
            return _failed(exc.code, exc.message), ToolExecution.PARTIAL
        except AgentError as exc:
            return _failed(exc.code, exc.message), ToolExecution.PARTIAL
        except TimeoutError:
            return (
                _failed(
                    ErrorCode.TOOL_TIMEOUT,
                    f"{definition.name} exceeded {definition.timeout_s}s",
                ),
                ToolExecution.PARTIAL,
            )
        except Exception as exc:
            return (
                _failed(ErrorCode.TOOL_FAILED, f"{type(exc).__name__}: {exc}"),
                ToolExecution.PARTIAL,
            )
        return outcome, ToolExecution.EXECUTED

    async def _guard(
        self, awaitable: Any, definition: ToolDefinition, cancel: CancelToken | None
    ) -> ToolOutcome:
        """执行 + 超时 + 取消。三条通道谁是第一个到的，就按谁处理。"""
        task: asyncio.Future[ToolOutcome] = asyncio.ensure_future(awaitable)
        if cancel is None:
            try:
                return await asyncio.wait_for(asyncio.shield(task), timeout=definition.timeout_s)
            finally:
                if not task.done():
                    task.cancel()
        waiter: asyncio.Future[Any] = asyncio.ensure_future(cancel.wait())
        waiters: set[asyncio.Future[Any]] = {task, waiter}
        try:
            done, _ = await asyncio.wait(
                waiters, timeout=definition.timeout_s, return_when=asyncio.FIRST_COMPLETED
            )
            if waiter in done and task not in done:
                task.cancel()
                with suppress(BaseException):
                    await task
                raise Cancelled(cancel)
            if not done:
                task.cancel()
                with suppress(BaseException):
                    await task
                raise TimeoutError
            return task.result()
        finally:
            if not waiter.done():
                waiter.cancel()
            if not task.done():  # pragma: no cover - 兜底
                task.cancel()

    def _finish(
        self,
        call: ToolCallBlock,
        outcome: ToolOutcome,
        decision: Decision,
        started: float,
        *,
        arguments: dict[str, JsonValue] | None = None,
        execution: ToolExecution = ToolExecution.NOT_EXECUTED,
    ) -> ToolRun:
        if self._audit is not None:
            self._audit(
                "tool_executed",
                call.name,
                dict(arguments if arguments is not None else call.arguments),
                decision.kind.value,
            )
        return ToolRun(
            tool_call_id=call.id,
            name=call.name,
            outcome=outcome,
            decision=decision,
            duration_ms=int((self._clock.monotonic() - started) * 1000),
            arguments=arguments,
            execution=execution,
        )


def _format_validation(exc: ValidationError) -> str:
    parts: list[str] = []
    for error in exc.errors()[:5]:
        location = ".".join(str(p) for p in error["loc"]) or "(root)"
        parts.append(f"{location}: {error['msg']}")
    return "; ".join(parts)
