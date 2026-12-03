"""Tool Pipeline：pre-execute → execute → post-execute 三段式调用流水线。

对应 DeepSeek Harness `packages/core/tools/src/pipeline.ts`（876 行）+ `batch.ts`。
Phase 2 的 `ToolExecutor` 只做了"查表 → 调函数 → 包结果"，那是最小闭环；
真实 Agent 的风险不在"函数能不能跑"，而在**模型能不能把一句回答变成不可逆的动作**。
所以调用必须经过一条受控管线：

    prepare    →  pre-execute（waterfall：可 allow/deny/ask/cancel）
               →  ask 解析（审批 seam，没有通道就降级为拒绝）
               →  guards（独立于 waterfall 的硬拦，返回拒绝理由）
    dispatch   →  execute（waterfall：可包裹超时/重试/计时）
               →  工具本体
    complete   →  post-execute（waterfall：accept 改写结果 / block 打回给模型）
               →  物化最终 ToolResult

四个必须理解的设计点：

1. **不调 next() 就是否决**。阶段正常返回，不抛异常。异常只用于"编程错误"。
2. **guard 与 waterfall 分开**。waterfall 是"可插拔策略"（插件可以加），
   guard 是"注册表层的硬约束"（不可被下游插件绕过）。顺序固定：先策略后守卫。
3. **post-execute 能把成功改成失败**（block）。这是"模型自纠"的入口：
   结果不合规时返回一条纠错反馈，模型下一 step 会看到它。
4. **并发只对声明安全的工具开放**，且分类失败一律当"不安全"（fail-closed）。
   结果与策略始终按模型给出的顺序结算，即使执行是乱序完成的。

刻意未实现（诚实标注，与 Harness 的差距）：
- AbortSignal 取消：Python 同步模型没有等价的协作取消；
  超时只能"先返回超时结果"，**无法杀死已在跑的线程**（见 `_call_with_timeout`）。
- scope/agent 分层 guard、toolStep 声明、嵌套调用（program/PTC）、
  result `concludesTurn`、deferred context。
"""

from __future__ import annotations

import time
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FuturesTimeout
from dataclasses import dataclass, field
from typing import Any, Callable, Optional, Protocol, Sequence

from ..llm.base import ToolCall
from .registry import ToolDefinition, ToolExecutor, ToolRegistry, ToolResult
from .waterfall import run_waterfall

DEFAULT_MAX_PARALLEL = 10

# 审批通道的四种结果（对应 Harness user-approval 的 outcome）。
APPROVAL_ALLOWED_ONCE = "allowed-once"
APPROVAL_REJECTED = "rejected"
APPROVAL_CANCELLED = "cancelled"
APPROVAL_UNAVAILABLE = "unavailable"

# 拒绝原因的结构化身份，方便调用方按码处理（对应 Harness 的 ApprovalError code）。
CODE_GUARD = "guard-denied"
CODE_APPROVAL_REJECTED = "approval-rejected"
CODE_APPROVAL_CANCELLED = "approval-cancelled"
CODE_APPROVAL_UNAVAILABLE = "approval-unavailable"
CODE_POLICY = "policy-error"


class ToolPipelineError(RuntimeError):
    """流水线自身的契约被违反（例如 post-execute 同时替换 value 和 content）。"""


# ---------------------------------------------------------------------------
# 决策类型
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class PreDecision:
    """pre-execute 的决定。对应 Harness `PreToolDecision`。

    allow  放行（继续下一层）
    deny   拒绝，reason 会作为错误结果回到模型
    ask    需要审批；审批通道给出 allow/reject 后继续
    cancel 调用方取消（我们保留类型，暂不接真实取消信号）
    """

    kind: str
    reason: str = ""
    code: str = ""

    @classmethod
    def allow(cls) -> "PreDecision":
        return cls("allow")

    @classmethod
    def deny(cls, reason: str, code: str = CODE_GUARD) -> "PreDecision":
        return cls("deny", reason=reason, code=code)

    @classmethod
    def ask(cls, reason: str = "") -> "PreDecision":
        return cls("ask", reason=reason)

    @classmethod
    def cancel(cls, reason: str = "调用已取消") -> "PreDecision":
        return cls("cancel", reason=reason)


@dataclass(frozen=True)
class PostDecision:
    """post-execute 的决定。对应 Harness `PostToolDecision`。

    accept  接受结果，可选地改写 content 或 value（二者不能同时）
    block   把结果改写成错误，feedback 回到模型（模型下一 step 会看到）

    一条硬规则：**失败的结果不能被 accept(value) 洗白**。
    工具报错就是事实，post-execute 可以改写文案（content），
    但不能把 is_error 改成 False——那等于让审计日志说谎。
    """

    kind: str
    content: Optional[str] = None
    value: Any = None
    feedback: Optional[str] = None
    info: str = ""

    @classmethod
    def accept(cls, content: Optional[str] = None, value: Any = None) -> "PostDecision":
        return cls("accept", content=content, value=value)

    @classmethod
    def block(cls, feedback: str, info: str = "") -> "PostDecision":
        return cls("block", feedback=feedback, info=info)


@dataclass
class ToolRunContext:
    """一次工具调用的运行时上下文（跨三个阶段共享的同一个对象）。

    对应 Harness `ToolRunContext`。注意它不是 dataclass(frozen)——
    中间件就是靠**就地修改**它来传递信息的（例如 pre 阶段注入审批结果，
    post 阶段读取执行结果）。真正不可变的是 `call` 本身。
    """

    call: ToolCall
    definition: Optional[ToolDefinition] = None
    result: Optional[ToolResult] = None
    meta: dict[str, Any] = field(default_factory=dict)
    started_at: Optional[float] = None
    elapsed: Optional[float] = None


PreStage = Callable[[ToolRunContext, Callable[[], PreDecision]], PreDecision]
PostStage = Callable[[ToolRunContext, Callable[[], PostDecision]], PostDecision]
ExecuteStage = Callable[[ToolRunContext, Callable[[], ToolResult]], ToolResult]
Guard = Callable[[ToolRunContext], Optional[str]]


class ApprovalProvider(Protocol):
    """审批通道。对应 Harness 的 `approval.request()`。

    返回值必须是四种 outcome 之一。真实实现里这是一次 UI 交互（可能要等很久），
    所以它是独立的 seam——流水线不关心审批怎么被问到，只关心答案。
    """

    def request(self, ctx: ToolRunContext, reason: str) -> str: ...


class AutoApprove:
    """永远批准（测试/演示用）。真实场景必须接人工确认。"""

    def __init__(self) -> None:
        self.requests: list[str] = []

    def request(self, ctx: ToolRunContext, reason: str) -> str:
        self.requests.append(f"{ctx.call.name}: {reason}")
        return APPROVAL_ALLOWED_ONCE


class AutoReject:
    """永远拒绝。对应"用户关掉了审批弹窗/点了拒绝"。"""

    def request(self, ctx: ToolRunContext, reason: str) -> str:
        return APPROVAL_REJECTED


# ---------------------------------------------------------------------------
# 流水线
# ---------------------------------------------------------------------------


class ToolPipeline:
    """三段式工具调用流水线。

    它与 `ToolExecutor` 的关系：executor 是**末端的执行动作**（查表 + 调 handler），
    pipeline 是它外面的**策略外壳**。这样"执行"只有一份实现，
    而策略可以随便加减——这正是 Harness 把 registry 与 pipeline 分开的原因。
    """

    def __init__(
        self,
        registry: ToolRegistry,
        *,
        pre_stages: Sequence[PreStage] = (),
        post_stages: Sequence[PostStage] = (),
        execute_stages: Sequence[ExecuteStage] = (),
        guards: Sequence[Guard] = (),
        approver: Optional[ApprovalProvider] = None,
        default_timeout: Optional[float] = None,
        max_parallel: int = DEFAULT_MAX_PARALLEL,
    ) -> None:
        if max_parallel < 1:
            raise ValueError("max_parallel 必须是正整数")
        self.registry = registry
        self.executor = ToolExecutor(registry)
        self.pre_stages = list(pre_stages)
        self.post_stages = list(post_stages)
        self.execute_stages = list(execute_stages)
        self.guards = list(guards)
        self.approver = approver
        self.default_timeout = default_timeout
        self.max_parallel = max_parallel
        # 观测：每个阶段被否决/改写的次数（demo 与排障用）
        self.stats: dict[str, int] = {
            "calls": 0,
            "denied": 0,
            "asked": 0,
            "blocked": 0,
            "rewritten": 0,
            "timeouts": 0,
            "errors": 0,
        }

    # ---------- 对外入口 ----------

    def execute(self, call: ToolCall) -> ToolResult:
        """单次调用 = 只有一个元素的批次。

        Harness 也是这么做的（`executeToolBatch` 处理单调用），
        避免"单调用"和"批量"走两条不同的代码路径而行为不一致。
        """
        return self.run_batch([call])[0]

    def run_batch(self, calls: Sequence[ToolCall]) -> list[ToolResult]:
        """按模型给出的顺序返回结果，即使中间是并发执行的。

        调度规则（对应 Harness batch.ts）：
            - 独占调用（未声明安全 / 分类为 False / 分类抛异常）是**屏障**，
              前后都不能有并发的工具插队；
            - 连续的并行安全调用合成一组，最多 `max_parallel` 个同时跑；
            - 策略与结果结算永远按原顺序，执行可以乱序完成。
        """
        if not calls:
            return []

        prepared: list[ToolRunContext] = [self._prepare(call) for call in calls]
        results: list[Optional[ToolResult]] = [None] * len(calls)

        index = 0
        while index < len(prepared):
            ctx = prepared[index]

            # 情况 ①：prepare 就被拦了 → 没必要 dispatch，直接结账
            if ctx.result is not None:
                results[index] = self._complete(ctx)
                index += 1
                continue

            # 情况 ②：声明了并行安全 → 尽量多收几个"邻居"凑一组
            if self._is_parallel(ctx):
                group = [index]
                cursor = index + 1
                while cursor < len(prepared) and self._is_parallel(prepared[cursor]):
                    group.append(cursor)  # 连续的安全调用进同一组
                    cursor += 1
                self._dispatch_parallel([prepared[i] for i in group])  # 线程池并发跑
                for i in group:
                    results[i] = self._complete(prepared[i])
                index = cursor

            # 情况 ③：没声明安全 → 独占执行（屏障）
            else:
                self._dispatch_single(ctx)
                results[index] = self._complete(ctx)
                index += 1

        if any(r is None for r in results):  # 调度 bug，宁可炸掉也不要静默丢结果
            raise ToolPipelineError("批次中有调用没有结算结果")
        return [r for r in results if r is not None]

    # ---------- 1. prepare ----------

    def _prepare(self, call: ToolCall) -> ToolRunContext:
        self.stats["calls"] += 1
        ctx = ToolRunContext(call=call, definition=self.registry.get(call.name))

        if ctx.definition is None:
            # 未知工具不是异常：它是一条要回到模型的错误结果
            ctx.result = ToolResult(f"未知工具: {call.name}", is_error=True)
            self.stats["errors"] += 1
            return ctx

        try:
            decision = run_waterfall(self.pre_stages, ctx, lambda _ctx: PreDecision.allow())
        except Exception as exc:  # 策略代码崩了：只让这次调用失败，不炸穿循环
            ctx.result = ToolResult(f"工具策略异常: {exc}", is_error=True)
            ctx.meta["final"] = True  # 流水线失败不经过 post-execute
            self.stats["errors"] += 1
            return ctx

        if decision.kind == "ask":
            self.stats["asked"] += 1
            decision = self._resolve_ask(ctx, decision.reason)

        if decision.kind == "cancel":
            ctx.result = ToolResult(decision.reason or "调用已取消", is_error=True)
            return ctx

        if decision.kind == "deny":
            ctx.result = ToolResult(f"工具调用被拒绝: {decision.reason}", is_error=True)
            ctx.meta["deny_code"] = decision.code
            self.stats["denied"] += 1
            return ctx

        # 策略放行之后才检查 guard —— 顺序反了，插件就能绕过硬约束
        denial = self._check_guards(ctx)
        if denial is not None:
            ctx.result = ToolResult(f"工具调用被拒绝: {denial}", is_error=True)
            ctx.meta["deny_code"] = CODE_GUARD
            self.stats["denied"] += 1
        return ctx

    def _resolve_ask(self, ctx: ToolRunContext, reason: str) -> PreDecision:
        """把 ask 变成 allow/deny。

        没有审批通道时**降级为拒绝**，而不是偷偷放行——这是安全默认值。
        Harness 的注释写得很直白：审批不可用时工具"degraded to deny"。
        """
        if self.approver is None:
            detail = (
                f"{reason}；但当前没有审批通道" if reason else "该工具需要审批，但当前没有审批通道"
            )
            return PreDecision.deny(detail, CODE_APPROVAL_UNAVAILABLE)
        outcome = self.approver.request(ctx, reason or f"是否允许执行 {ctx.call.name}？")
        if outcome == APPROVAL_ALLOWED_ONCE:
            return PreDecision.allow()
        if outcome == APPROVAL_CANCELLED:
            return PreDecision.deny("审批被取消", CODE_APPROVAL_CANCELLED)
        if outcome == APPROVAL_UNAVAILABLE:
            return PreDecision.deny("审批通道不可用", CODE_APPROVAL_UNAVAILABLE)
        return PreDecision.deny(
            f"用户拒绝了 {ctx.call.name}", CODE_APPROVAL_REJECTED
        )

    def _check_guards(self, ctx: ToolRunContext) -> Optional[str]:
        for guard in self.guards:
            try:
                reason = guard(ctx)
            except Exception as exc:  # guard 崩了也必须 fail-closed
                return f"守卫异常（按拒绝处理）: {exc}"
            if reason:
                return reason
        return None

    # ---------- 2. dispatch ----------

    def _dispatch_single(self, ctx: ToolRunContext) -> None:
        self._dispatch(ctx)

    def _dispatch_parallel(self, group: Sequence[ToolRunContext]) -> None:
        workers = min(self.max_parallel, len(group))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            # 注意：execute 阶段的 wrapper 会在多个线程里并发执行，
            # 所以它们必须是无共享状态的（真实项目里这里最容易出竞态）。
            futures = [pool.submit(self._dispatch, ctx) for ctx in group]
            for future in futures:
                future.result()  # 异常已在 _dispatch 内部归一为结果

    def _dispatch(self, ctx: ToolRunContext) -> None:
        assert ctx.definition is not None
        try:
            ctx.result = run_waterfall(self.execute_stages, ctx, self._invoke)
        except Exception as exc:
            # 执行外壳自己崩了：这是流水线失败，post-execute 不看（与工具失败区分）
            ctx.result = ToolResult(f"工具执行外壳异常: {exc}", is_error=True)
            ctx.meta["final"] = True
            self.stats["errors"] += 1

    def _invoke(self, ctx: ToolRunContext) -> ToolResult:
        assert ctx.definition is not None
        timeout = ctx.definition.timeout if ctx.definition.timeout is not None else self.default_timeout
        ctx.started_at = time.perf_counter()
        try:
            result, timed_out = self._call_with_timeout(
                lambda: self.executor.execute(ctx.call), timeout, ctx.call.name
            )
        finally:
            ctx.elapsed = time.perf_counter() - (ctx.started_at or time.perf_counter())
        if timed_out:
            ctx.meta["timed_out"] = True
            self.stats["timeouts"] += 1
        return result

    def _call_with_timeout(
        self, body: Callable[[], ToolResult], timeout: Optional[float], label: str = ""
    ) -> tuple[ToolResult, bool]:
        """超时包装，返回 (结果, 是否超时)。

        **Python 的真实限制**：线程无法被强制杀死。超时后我们只是"先返回一条超时结果"，
        被调用的函数仍会在后台跑完（Harness 的注释也是"started bodies drain"，
        只是它有 AbortSignal 让工具自己协作退出）。所以有副作用的工具必须自己支持取消，
        不能指望这里兜住。
        """
        if timeout is None:
            return body(), False

        pool = ThreadPoolExecutor(max_workers=1)
        try:
            future = pool.submit(body)
            try:
                return future.result(timeout=timeout), False
            except FuturesTimeout:
                return (
                    ToolResult(f"工具 {label} 执行超时（>{timeout}s）", is_error=True),
                    True,
                )
        finally:
            pool.shutdown(wait=False, cancel_futures=True)

    # ---------- 3. complete ----------

    def _complete(self, ctx: ToolRunContext) -> ToolResult:
        result = ctx.result or ToolResult("（无结果）", is_error=True)

        # 流水线自身失败：结果已是最终形态，post-execute 不得再改写
        if ctx.meta.get("final"):
            return result

        try:
            decision = run_waterfall(
                self.post_stages, ctx, lambda _ctx: PostDecision.accept()
            )
            if decision.kind == "block":
                self.stats["blocked"] += 1
                return ToolResult(
                    decision.feedback or "工具结果被 post-execute 拦截", is_error=True
                )
            return self._apply_accept(ctx, result, decision)
        except ToolPipelineError as exc:
            self.stats["errors"] += 1
            return ToolResult(f"post-execute 契约错误: {exc}", is_error=True)
        except Exception as exc:
            self.stats["errors"] += 1
            return ToolResult(f"post-execute 异常: {exc}", is_error=True)

    def _apply_accept(
        self, ctx: ToolRunContext, result: ToolResult, decision: PostDecision
    ) -> ToolResult:
        if decision.content is not None and decision.value is not None:
            # Harness 同样抛 TypeError：两种投影只能选一个，否则下游不知道该信哪个
            raise ToolPipelineError("post-execute 不能同时替换 content 和 value")
        if decision.value is not None:
            if result.is_error:
                # 失败是事实，不能被"改写值"洗白
                raise ToolPipelineError("不能替换失败结果的值")
            self.stats["rewritten"] += 1
            return ToolResult(str(decision.value))
        if decision.content is not None:
            self.stats["rewritten"] += 1
            return ToolResult(decision.content, is_error=result.is_error)
        return result

    # ---------- 调度分类 ----------

    def _is_parallel(self, ctx: ToolRunContext) -> bool:
        """只认**明确的 True**。

        对应 Harness `executionMode()` 的 fail-closed 注释：
        unknown / hidden / 未声明 / 非法 / 抛异常，一律独占。
        原因：并发是"性能优化"，猜错的代价（并发写同一个文件）远大于串行。
        """
        definition = ctx.definition
        if definition is None or definition.is_concurrency_safe is None:
            return False
        try:
            return definition.is_concurrency_safe(dict(ctx.call.arguments)) is True
        except Exception:
            return False
