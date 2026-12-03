"""工具执行器：参数校验 → 权限判定 → 执行 → 归一化结果。

这里是**唯一**判定权限的地方。工具实现里不允许出现 `if dangerous: ask_user()`——
那样每加一个工具就要重新想一遍安全策略，漏想的一次就是事故。

四条执行期铁律：

1. 模型给出非法 JSON / 缺字段 → 回 `INVALID_ARGUMENTS`，让模型自己改，而不是让 step 崩掉。
2. 没有 approver 时的 ASK → **按拒绝处理**（fail-closed）。无人应答不等于默许。
3. 工具抛的任何异常都要变成带错误码的结果。Agent Loop 不该因为一个工具写崩就死。
4. `Cancelled` 必须原样穿出去——它是 `BaseException`，被这里吞掉就等于用户按停止没反应。
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Sequence
from contextlib import suppress
from typing import Any

from pydantic import ValidationError

from universal_agent.kernel.cancel import Cancelled, CancelToken
from universal_agent.kernel.clock import Clock, SystemClock
from universal_agent.kernel.errors import AgentError, ErrorCode
from universal_agent.llm.types import StrictModel, ToolCallBlock
from universal_agent.policy.permission import (
    ApprovalOutcome,
    ApprovalRequest,
    Approver,
    Decision,
    DecisionKind,
    Policy,
)
from universal_agent.tools.registry import ToolRegistry
from universal_agent.tools.types import ToolContext, ToolDefinition, ToolError, ToolOutcome


class ToolRun(StrictModel):
    tool_call_id: str
    name: str
    outcome: ToolOutcome
    decision: Decision
    duration_ms: int


def _failed(code: ErrorCode, message: str) -> ToolOutcome:
    return ToolOutcome(content=f"{code}: {message}", is_error=True, code=str(code))


class ToolExecutor:
    def __init__(
        self,
        registry: ToolRegistry,
        policy: Policy,
        *,
        approver: Approver | None = None,
        approval_timeout_s: float = 300.0,
        clock: Clock | None = None,
        on_ask: Callable[[ApprovalRequest], Awaitable[None]] | None = None,
        on_decided: Callable[[ApprovalRequest, ApprovalOutcome], Awaitable[None]] | None = None,
    ) -> None:
        self._registry = registry
        self._policy = policy
        self._approver = approver
        self._approval_timeout = approval_timeout_s
        self._clock = clock or SystemClock()
        self._on_ask = on_ask
        self._on_decided = on_decided

    @property
    def registry(self) -> ToolRegistry:
        return self._registry

    @property
    def policy(self) -> Policy:
        return self._policy

    # —— 单次执行 ——

    async def run(self, call: ToolCallBlock, ctx: ToolContext) -> ToolRun:
        started = self._clock.monotonic()
        definition = self._registry.get(call.name)
        if definition is None:
            return self._finish(
                call,
                _failed(ErrorCode.TOOL_NOT_FOUND, f"no tool named {call.name!r}"),
                Decision(kind=DecisionKind.DENY, reason="unknown tool"),
                started,
            )

        if call.arguments_error:
            return self._finish(
                call,
                _failed(
                    ErrorCode.TOOL_INVALID_ARGUMENTS,
                    f"arguments are not valid JSON: {call.arguments_error}",
                ),
                Decision(kind=DecisionKind.DENY, reason="invalid arguments"),
                started,
            )

        try:
            args = definition.args_model.model_validate(call.arguments)
        except ValidationError as exc:
            return self._finish(
                call,
                _failed(ErrorCode.TOOL_INVALID_ARGUMENTS, _format_validation(exc)),
                Decision(kind=DecisionKind.DENY, reason="invalid arguments"),
                started,
            )

        decision = self._policy.check(definition.name, call.arguments, definition.danger)
        if decision.kind is DecisionKind.DENY:
            return self._finish(
                call, _failed(ErrorCode.TOOL_DENIED, decision.reason), decision, started
            )
        if decision.kind is DecisionKind.ASK:
            approval = await self._ask(call, definition, ctx, decision)
            if approval is not None:
                return self._finish(call, approval[0], approval[1], started)

        outcome = await self._execute(definition, args, ctx)
        return self._finish(call, outcome, decision, started)

    # —— 批量执行 ——

    async def run_batch(self, calls: Sequence[ToolCallBlock], ctx: ToolContext) -> list[ToolRun]:
        """同批次工具：只有**全部** `concurrency_safe` 且**全部**自动放行才并行。

        P-005 的 fail-closed：并行化猜错的代价是数据竞争，而数据竞争在日志里看起来像
        "模型自己改错了文件"，几乎无法归因。慢一点是可接受代价。
        """
        if len(calls) > 1 and all(self._parallelizable(call) for call in calls):
            return list(await asyncio.gather(*(self.run(call, ctx) for call in calls)))
        results: list[ToolRun] = []
        for call in calls:
            results.append(await self.run(call, ctx))
        return results

    def _parallelizable(self, call: ToolCallBlock) -> bool:
        definition = self._registry.get(call.name)
        if definition is None or not definition.concurrency_safe or call.arguments_error:
            return False
        try:
            definition.args_model.model_validate(call.arguments)
        except ValidationError:
            return False
        decision = self._policy.check(definition.name, call.arguments, definition.danger)
        return decision.kind is DecisionKind.ALLOW

    # —— 内部 ——

    async def _ask(
        self,
        call: ToolCallBlock,
        definition: ToolDefinition,
        ctx: ToolContext,
        decision: Decision,
    ) -> tuple[ToolOutcome, Decision] | None:
        """返回 None 表示已批准，返回 (outcome, decision) 表示被拒/超时。"""
        if self._approver is None:
            return (
                _failed(
                    ErrorCode.TOOL_DENIED,
                    f"{definition.name} requires approval but no approver is configured",
                ),
                Decision(kind=DecisionKind.DENY, reason="no approver available", rule=decision.rule),
            )
        request = ApprovalRequest(
            session_id=ctx.session_id,
            tool_call_id=call.id,
            tool=definition.name,
            arguments=call.arguments,
            danger=definition.danger,
            reason=decision.reason,
        )
        if self._on_ask is not None:
            await self._on_ask(request)
        try:
            if self._approval_timeout <= 0:
                result = await self._approver.approve(request)
            else:
                result = await asyncio.wait_for(
                    self._approver.approve(request), timeout=self._approval_timeout
                )
        except TimeoutError:
            timeout_note = f"timed out after {self._approval_timeout}s"
            await self._notify_decided(request, ApprovalOutcome(approved=False, note=timeout_note))
            return (
                _failed(
                    ErrorCode.TOOL_DENIED,
                    f"approval for {definition.name} {timeout_note}",
                ),
                Decision(kind=DecisionKind.DENY, reason="approval timed out", rule=decision.rule),
            )
        except Cancelled:
            raise
        except Exception as exc:
            await self._notify_decided(
                request, ApprovalOutcome(approved=False, note=f"approver failed: {exc}")
            )
            return (
                _failed(ErrorCode.TOOL_DENIED, f"approver failed: {type(exc).__name__}: {exc}"),
                Decision(kind=DecisionKind.DENY, reason="approver failed", rule=decision.rule),
            )
        await self._notify_decided(request, result)
        if result.approved:
            return None
        return (
            _failed(
                ErrorCode.TOOL_DENIED,
                f"user denied {definition.name}" + (f": {result.note}" if result.note else ""),
            ),
            Decision(
                kind=DecisionKind.DENY,
                reason=result.note or "denied by approver",
                rule=decision.rule,
            ),
        )

    async def _notify_decided(
        self, request: ApprovalRequest, outcome: ApprovalOutcome
    ) -> None:
        if self._on_decided is not None:
            await self._on_decided(request, outcome)

    async def _execute(
        self, definition: ToolDefinition, args: Any, ctx: ToolContext
    ) -> ToolOutcome:
        try:
            return await self._guard(definition.handler(ctx, args), definition, ctx.cancel)
        except Cancelled:
            raise
        except ToolError as exc:
            return _failed(exc.code, exc.message)
        except AgentError as exc:
            return _failed(exc.code, exc.message)
        except TimeoutError:
            return _failed(
                ErrorCode.TOOL_TIMEOUT,
                f"{definition.name} exceeded {definition.timeout_s}s",
            )
        except Exception as exc:
            return _failed(
                ErrorCode.TOOL_FAILED, f"{type(exc).__name__}: {exc}"
            )

    async def _guard(self, awaitable: Any, definition: ToolDefinition, cancel: CancelToken | None) -> ToolOutcome:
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
            if waiter in done:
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
        self, call: ToolCallBlock, outcome: ToolOutcome, decision: Decision, started: float
    ) -> ToolRun:
        return ToolRun(
            tool_call_id=call.id,
            name=call.name,
            outcome=outcome,
            decision=decision,
            duration_ms=int((self._clock.monotonic() - started) * 1000),
        )


def _format_validation(exc: ValidationError) -> str:
    parts: list[str] = []
    for error in exc.errors()[:5]:
        location = ".".join(str(p) for p in error["loc"]) or "(root)"
        parts.append(f"{location}: {error['msg']}")
    return "; ".join(parts)

