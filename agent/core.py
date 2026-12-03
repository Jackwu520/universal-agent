"""Agent Core：最小 Agent Loop。

对应 DeepSeek Harness 的 packages/core/agent-loop/src/agent.ts 中：
kick() → turn() → step() 的循环。

Harness 的真实流程（简化后）：
    step():
        准备请求 → 调 LLM → 得到 assistant 消息
        如果消息里有 tool_call → tools.execute() → 把 tool/result 写入 Session
        → 再跑一次模型（因为模型现在看到了工具结果）
        如果没有 tool_call → 结束

我们的 run() 就是这个循环的最小版：
    while 未结束:
        调 LLM → 追加 assistant 消息
        若有 tool_calls → 逐个执行 → 追加 tool 消息 → continue（再问模型）
        若无 tool_calls → 返回最终答案

关键理解：循环的价值不是"重复请求"，而是每次继续时模型看到的信息变了。
工具结果成为新的消息进入 messages，所以下一次 LLM 调用是基于结果的继续推理。
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field

from .compaction import CompactionConfig, CompactionResult, Compactor
from .context.builder import ContextBuilder
from .llm.base import LLM
from .memory import MemoryManager
from .tools.pipeline import ToolPipeline
from .request import (
    CallConfig,
    RequestContext,
    canonical_header,
    header_equals,
)
from .session.events import Session
from .context.meter import TokenMeter, TokenMeasurement
from .tools.registry import ToolRegistry
from .turn import (
    TurnEnd,
    TurnEndKind,
    TurnTruncated,
    classify_finish,
    sticky_merge,
)


@dataclass
class Agent:
    """一个 Agent = LLM + 工具 + 会话日志 + 循环上限。

    Core 里没有任何 Home / Mobile / 设备概念——它只知道 LLM 和 Tool。
    Session 是 append-only 事件日志（见 session.py）：
    Agent 只负责"追加事实"，绝不改写历史。

    call_config 描述"怎么调模型"，它和工具 schema 一起构成 request/header。
    """

    llm: LLM
    registry: ToolRegistry
    max_steps: int = 6
    system_prompt: str = "你是一个有帮助的助手。"
    session: Session = field(default_factory=Session)
    context_builder: ContextBuilder | None = None
    call_config: CallConfig = field(default_factory=CallConfig)

    # 路由亲和键：跟随**会话**而不是 Agent 实例。恢复会话时必须沿用同一个值，
    # 否则"同一段对话被路由到另一台后端"就变成了默认行为。
    # 留空则从 session 取（session 自己会生成一个）。
    request_key: str = ""

    # 运行时状态（不进构造参数）：是否已记录过 header、上次请求时的视图版本
    _header_logged: bool = field(default=False, init=False, repr=False)
    _last_surface_generation: int = field(default=0, init=False, repr=False)

    # 计量器：按日志增量折叠。measure() 是纯读，不改日志。
    meter: TokenMeter = field(default_factory=TokenMeter)
    last_measurement: TokenMeasurement | None = field(default=None, init=False, repr=False)

    # 压缩：配置进构造，Compactor 在 __post_init__ 里造（它要用 meter 和 summarize）
    compaction_config: CompactionConfig = field(default_factory=CompactionConfig)
    compactor: Compactor | None = None
    compaction_log: list[CompactionResult] = field(default_factory=list, init=False, repr=False)

    # 工具流水线：pre-execute → execute → post-execute（Phase 9）。
    # 不传就造一条"无策略"的默认管线——行为与 Phase 2 的 ToolExecutor 完全一致，
    # 但所有调用都走同一条受控路径，以后加权限/审批/超时只改这里。
    pipeline: ToolPipeline | None = None

    # 记忆（Phase 10）：跨会话知识的注入器。不传就没有记忆——
    # 这保证了"记忆是可选能力"，关掉它 Agent 行为与 Phase 9 完全一致。
    memory: MemoryManager | None = None
    memory_log: list[object] = field(default_factory=list, init=False, repr=False)

    def __post_init__(self) -> None:
        # request_key 是会话属性：没显式给就沿用 session 上那个。
        # 这使「从磁盘恢复 → 重建 Agent → 继续问」不会因为进程重启而换路由。
        if not self.request_key:
            self.request_key = self.session.request_key
        # Session 不再存 system 消息；system 由 ContextBuilder 在每次 build 时注入
        if self.context_builder is None:
            self.context_builder = ContextBuilder(self.system_prompt)
        if self.compactor is None:
            # 默认用同一个 meter：压缩判断和策略必须看同一份数字，
            # 两个 meter 会各自折叠、各自锚定，结论可能不一致。
            self.compactor = Compactor(self.meter, self.compaction_config)
        if self.pipeline is None:
            self.pipeline = ToolPipeline(self.registry)

    def run(self, user_input: str) -> str:
        """跑一个 Turn：从用户输入到最终回答。

        结构对应 Harness 的 turn()：
            turn/start
            ├─ 每步：pre-step（压缩 + header）→ step/start → 请求与工具 → step/end
            └─ turn/end（带结束原因 + 聚合用量）

        每一步都先 append 事实到日志，再投影出模型视图：
            日志（记录）→ derive_messages()（投影）→ Context（视图）→ LLM

        为什么结束原因要写进日志、而不只是 return：
            返回值和日志是两条独立的证据链。调用方可能吞掉返回值、
            审计只看日志、崩溃恢复更只能看日志。结束原因必须两条链都拿得到，
            否则"这一轮为什么没干完"就永远答不上来。
        """
        turn = self.session.next_turn()
        self.session.append_turn_start(turn)

        # 记忆同步：这一轮的上下文准备。
        # 放在 turn/start 之后——它是"本轮开始时刷新环境"，不是上一轮的遗留。
        # 没变化时 sync() 返回 None，不写事件（日志噪音会让"请求为什么变"无从判断）。
        if self.memory is not None:
            event = self.memory.sync(self.session)
            if event is not None:
                self.memory_log.append(event)

        end: TurnEnd | None = None
        step_end: TurnEnd | None = None
        truncated = False
        last_content = ""

        try:
            self.session.append_user(user_input)

            for step in range(1, self.max_steps + 1):
                # pre-step：压缩 → header。两者都在 step/start 之前，
                # 因为它们是"这一步的准备工作"，step/start 声明的是"请求已就绪"。
                # 这两步的顺序也不能反：压缩会改变 surface_generation，
                # header 若先记，"视图被改写"这个 series 边界就漏掉了。
                self._maybe_compact()
                self._record_request_header()

                step_end = None
                self.session.append_step_start(turn, step)
                try:
                    # 计量：算出"这次请求"的压力（压缩之后重新测，数字才是最新的）
                    self.last_measurement = self.meter.measure(self.session)

                    # 投影日志 → 模型可见消息，再组装 Context
                    assert self.context_builder is not None
                    context = self.context_builder.build(
                        self.session.derive_messages(), self.registry.specs()
                    )
                    response = self.llm.chat(
                        context.messages, context.tools, request_key=self.request_key
                    )

                    # 模型的回复作为事实写入日志
                    self.session.append_assistant(response)
                    if response.content.strip():
                        last_content = response.content

                    finish = classify_finish(response.finish_reason)

                    # 没有工具调用 → 这就是最终答案，Turn 结束
                    if not response.tool_calls:
                        end = sticky_merge(end, finish)
                        return response.content

                    # 有工具调用 → 本轮还没结束，但**这一步可能已经被截断**。
                    # 如果只在"最后一步"看 finish_reason，前面被切断的文本
                    # 就会彻底消失，日志最后只留下一句"本轮正常完成"。
                    if finish.kind is TurnEndKind.MAX_TOKENS:
                        end = sticky_merge(end, finish)

                    # 先记全部 tool/call，再批量执行，按模型顺序结算
                    assert self.pipeline is not None
                    for call in response.tool_calls:
                        self.session.append_tool_call(call)

                    results = self.pipeline.run_batch(response.tool_calls)
                    for call, result in zip(response.tool_calls, results):
                        self.session.append_tool_result(
                            call, result.content, is_error=result.is_error
                        )
                except BaseException as exc:
                    # 这一步挂了。先把"哪一步、为什么"落进日志，再让原异常继续传播——
                    # 只记在 turn/end 上会丢掉步级粒度，排查时不知道坏在第几次请求。
                    step_end = TurnEnd(
                        TurnEndKind.ERROR, failure=f"{type(exc).__name__}: {exc}"
                    )
                    raise
                finally:
                    # 必须在 finally 里：return 会跳过 else 分支，
                    # 只有 finally 能保证"每次 step/start 都有配对的 step/end"。
                    self.session.append_step_end(turn, step, step_end)

            # 循环走完 = 撞上 max_steps。这一轮没干完，但不是错误。
            truncated = True
            end = TurnEnd(
                TurnEndKind.MAX_STEPS,
                detail=(
                    f"上限 {self.max_steps} 步；最后一步仍在请求工具"
                    if step_end is None
                    else f"上限 {self.max_steps} 步"
                ),
            )
        except BaseException as exc:
            # 异常优先于其他结束原因：max-tokens 是"被截断"，异常是"没走完"，
            # 后者信息量更大，不能被前者掩盖。
            end = TurnEnd(TurnEndKind.ERROR, failure=f"{type(exc).__name__}: {exc}")
            raise
        finally:
            # 收尾必须无条件执行：崩溃路径留下的悬空 turn/start 会让
            # "哪些轮没走完"这个判断彻底失效。
            self.session.append_turn_end(
                turn,
                end or TurnEnd(TurnEndKind.COMPLETED),
                self.session.turn_usage(turn),
            )

        if truncated:
            # 只在真正被截断时抛：调用方必须显式处理"这不是结论"。
            raise TurnTruncated(turn, self.max_steps, last_content)
        return last_content

    def _maybe_compact(self) -> None:
        """每步请求前的压缩门禁。对应 Harness compaction-basic 的 agent/pre-step。

        大多数 step 什么也不做（压力没到阈值）。只有跨过阈值时才：
            选区间 → 跑摘要事务 → 重测 → 若仍超阈值再压一轮

        压缩为什么不放在 LLM 报错之后再做？因为那已经太晚了：
        请求已经失败、用户已经看到错误。Harness 是**预防式**的——
        在压力接近上限时就动手，让请求根本不越界。
        （它同时也有 request-error 兜底，但那是最后一道防线。）
        """
        if self.compactor is None or not self.compactor.config.auto:
            return
        result = self.compactor.compact_if_needed(self.session)
        if result is not None:
            self.compaction_log.append(result)

    # ---------- 请求头记录 ----------

    def _record_request_header(self) -> None:
        """在每次 LLM 调用前记录请求头快照。

        对应 Harness ReactLoopAgent.buildRequest() 的 header 部分：
            header = canonicalHeader(config + tools)
            baseline = session.requestHeader()     # 增量折叠
            只有首次 / header 变化 / series 重置时才 append

        series = "字节前缀可复用的域"。三类情况必须重置：
            1. header 变了（配置或工具 schema 变了）→ 请求字节变了
            2. system prompt 变了 → 消息头变了
            3. surface 变了（压缩遮蔽过历史）→ 历史被改写
        其余情况（同一 Turn 内多 step）前缀天然稳定，不重置。
        """
        header = canonical_header(self.call_config, self.registry.specs())
        context = RequestContext(
            provider=self.call_config.provider,
            model=self.call_config.model,
            system_prompt_hash=self._system_prompt_hash(),
        )
        context_changed = self.session.request_context() != context
        surface_changed = self.session.surface_generation != self._last_surface_generation
        baseline = self.session.request_header()

        if not self._header_logged:
            self.session.append_request_header(
                header,
                reason="initial" if baseline is None else "resume",
                starts_series=True,
            )
            self._header_logged = True
        elif baseline is None or not header_equals(baseline, header):
            # 配置/工具集变了：字节前缀必然失效，必须标记新 series
            self.session.append_request_header(header, reason="change", starts_series=True)
        elif surface_changed or context_changed:
            # header 没变，但历史被压缩或 system 变了：前缀域必须重置
            self.session.append_request_header(header, reason="series")

        if context_changed:
            self.session.append_request_context(context)

        self._last_surface_generation = self.session.surface_generation

    def _system_prompt_hash(self) -> str:
        # 必须取 builder 实际使用的提示词：Agent.system_prompt 只是构造 builder 的初值，
        # 两者可能被分别修改。前缀是否稳定的判断依据是"真正发给模型的那份"。
        assert self.context_builder is not None
        return hashlib.sha256(self.context_builder.system_prompt.encode("utf-8")).hexdigest()[:12]

    def measure_context(self) -> TokenMeasurement:
        """立刻测量当前日志的压力（含最新锚点）。

        与 last_measurement 的区别：
            last_measurement  这次请求**发出前**的压力（Phase 7 的门禁依据）
            measure_context() 此刻的压力（含上一次调用的 usage 锚点，用于观察/调试）
        """
        return self.meter.measure(self.session)
