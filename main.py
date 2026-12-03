"""Universal Agent — Phase 11 演示：Turn / Step 生命周期与结束原因。

运行：
    python main.py

应该看到：
    1. 一次工具调用的完整事实链 + 投影（模型视图 vs 日志）
    2. 压缩遮蔽：旧事件被摘要替代，日志一条没删
    3. request/header 与 series 边界（前缀缓存前提）
    4. token 计量：usage 锚点 + 有符号增量
    5. 压缩触发器：阈值/保留预算、工具配对保护、四事件事务、工具输出裁剪
    6. 工具流水线：pre-execute 洋葱链（deny/ask）、post-execute 改写与打回、
       超时包装、并发只对声明安全的工具开放
    7. 记忆：Markdown 解析 → 记录 → 渲染基线 → 变更走完整替换 → 压缩不得吞掉
    8. Turn 生命周期：turn/step 边界、结束原因、按轮聚合用量、截断不再伪装成答案
"""

import tempfile
import time
from pathlib import Path

from agent import (
    Agent,
    AutoApprove,
    PostDecision,
    PreDecision,
    Session,
    ToolPipeline,
    CompactionConfig,
    Compactor,
    LLMResponse,
    MockLLM,
    TokenMeter,
    TokenUsage,
    ToolCall,
    ToolDefinition,
    ToolRegistry,
    TurnEnd,
    TurnEndKind,
    TurnTruncated,
    DEFAULT_SCOPE,
    MemoryManager,
    message_prefix_keys,
    pairing_balance,
    prune_tool_result,
    resolve_scopes,
    resolve_spec,
    select_compactable_range,
    series_boundaries,
    shared_prefix_len,
)
from agent.llm import Message


class RecordingMock(MockLLM):
    """记录每次真正发给模型的消息，用来实测"前缀是否稳定"。"""

    def __init__(self) -> None:
        super().__init__()
        self.requests: list[list[Message]] = []

    def chat(self, messages, tools, request_key=None):  # type: ignore[override]
        self.requests.append(list(messages))
        return super().chat(messages, tools, request_key=request_key)


class UsageMock(MockLLM):
    """模拟 provider 回报 usage，用来演示"锚点"路径（真实 LLM 就是这样）。"""

    def chat(self, messages, tools, request_key=None):  # type: ignore[override]
        response = super().chat(messages, tools, request_key=request_key)
        response.usage = TokenUsage(input_tokens=1200, output_tokens=30)
        return response


# --- 两个演示工具（未来 Home / Mobile 的工具也长这个样子）---


def get_weather(city: str) -> str:
    """模拟天气查询。真实实现里这里会调 API / 设备 / Adapter。"""
    return f"{city}今天晴，24 摄氏度"


def calculator(expression: str) -> str:
    """演示用计算器：只做简单四则运算。"""
    try:
        return str(eval(expression, {"__builtins__": {}}, {}))  # noqa: S307 - 演示用
    except Exception as exc:
        return f"表达式错误: {exc}"


def make_registry() -> ToolRegistry:
    """演示用工具集。真实项目里这里会注册 Home / Mobile / Browser 适配器的工具。"""
    registry = ToolRegistry()
    registry.register(
        ToolDefinition(
            name="get_weather",
            description="查询指定城市的天气",
            parameters={"city": {"type": "string", "description": "城市名"}},
            handler=get_weather,
        )
    )
    registry.register(
        ToolDefinition(
            name="calculator",
            description="计算四则运算表达式",
            parameters={"expression": {"type": "string", "description": "如 12*8"}},
            handler=calculator,
        )
    )
    return registry


def build_agent(llm: MockLLM | None = None) -> Agent:
    return Agent(llm=llm or MockLLM(), registry=make_registry())


def print_series(agent: Agent) -> None:
    bounds = series_boundaries(agent.session.events)
    print(f"共 {len(bounds)} 个 series 起点：")
    for b in bounds:
        flag = "（前缀域从这里重置）" if b.starts_series else ""
        print(
            f"  seq {b.seq:>2}  reason={b.reason:<8} "
            f"model={b.header.config.model} tools={len(b.header.tools)} {flag}"
        )


def main() -> None:
    recorder = RecordingMock()
    agent = build_agent(recorder)

    print("=" * 60)
    print("跑两个 Turn（对话 / 天气）")
    print("=" * 60)
    for q in ["你好", "北京天气怎么样？"]:
        answer = agent.run(q)
        print(f"用户: {q}\nAgent: {answer}\n")

    print("=" * 60)
    print("① Session 事件日志（append-only 事实，含 tool/call 执行事实）")
    print("=" * 60)
    for ev in agent.session.events:
        if ev.kind == "request/header":
            desc = f"reason={ev.payload['reason']} starts_series={ev.payload['starts_series']}"
        elif ev.kind == "request/context":
            ctx = ev.payload["context"]
            desc = f"provider={ctx.provider} model={ctx.model} system={ctx.system_prompt_hash}"
        elif ev.message is not None:
            desc = ev.message.content
        elif ev.tool_call is not None:
            desc = f"请求执行 {ev.tool_call.name}"
        elif ev.kind == "turn/start":
            desc = f"turn={ev.payload['turn']}"
        elif ev.kind == "turn/end":
            desc = f"turn={ev.payload['turn']} reason={ev.payload['reason']['kind']}"
        elif ev.kind in ("step/start", "step/end"):
            desc = f"turn={ev.payload['turn']} step={ev.payload['step']}"
        else:
            # 兜底不能靠"没有 message 就当 tool/call"—— 新增事件类型会直接崩。
            desc = f"payload={ev.payload}"
        print(f"[seq {ev.seq:>2}] {ev.kind}: {desc}")

    print()
    print("=" * 60)
    print("② derive_messages() 投影（模型视图：request/* 与 tool/call 都不出现）")
    print("=" * 60)
    for i, msg in enumerate(agent.session.derive_messages()):
        print(f"[{i}] {msg.role}: {msg.content}")

    print()
    print("=" * 60)
    print("③ 前缀稳定性实测：同一 Turn 内的连续两次模型调用")
    print("=" * 60)
    weather_calls = recorder.requests[-2:]  # 天气这个 Turn 的两次调用
    for i, msgs in enumerate(weather_calls, start=1):
        print(f"  第 {i} 次调用：{len(msgs)} 条消息，前缀 key 数 {len(message_prefix_keys(msgs))}")
    if len(weather_calls) == 2:
        shared = shared_prefix_len(weather_calls[0], weather_calls[1])
        print(f"  共享前缀：{shared} 条（= 上一次请求的全部消息）")
        print("  → 旧消息字节不变、只有尾部增长，服务端 KV cache 才能命中。")
        print("  → 这就是为什么日志必须 append-only：就地改一条旧消息，前缀立刻全废。")

    print()
    print("=" * 60)
    print("④ 什么情况会开新 series")
    print("=" * 60)
    print("初始状态：")
    print_series(agent)

    agent.registry.register(
        ToolDefinition(
            name="get_time",
            description="查当前时间",
            parameters={},
            handler=lambda: "晚上 9 点",
        )
    )
    print("\n新增一个工具后（工具 schema 变了 → 请求字节变了）：")
    agent.run("你好")
    print_series(agent)

    agent.session.append_summary_with_replace("（摘要：前面的对话）", 0, 3)
    print("\n压缩遮蔽后（header 没变，但历史被改写 → 必须重置前缀域）：")
    agent.run("你好")
    print_series(agent)

    print()
    print("=" * 60)
    print("⑤ 压缩遮蔽：视图变了，日志没删")
    print("=" * 60)
    print("--- 投影（模型看到）---")
    for i, msg in enumerate(agent.session.derive_messages()):
        print(f"[{i}] {msg.role}: {msg.content}")
    print(f"\n--- 日志仍有 {len(agent.session.events)} 条事件（只增不减，可回放）---")

    print()
    print("=" * 60)
    print("⑥ token 计量：锚点 + 增量（Phase 6）")
    print("=" * 60)

    def show(m, label: str) -> None:
        print(
            f"  {label}: baseline={m.baseline_kind}({m.baseline_tokens}) "
            f"delta={m.surface_delta_tokens:+d} total={m.total_tokens} "
            f"surface={m.surface_tokens}"
        )

    print("A. 无 usage 的 mock：整份上下文按启发式计价，delta=0")
    plain = build_agent(MockLLM())
    plain.run("第一轮问题")
    show(plain.measure_context(), "调用后")
    plain.run("第二轮问题")
    show(plain.measure_context(), "第二轮后")
    seqs = plain.session.message_event_seqs()
    plain.session.append_summary_with_replace("（摘要：前面两轮）", seqs[0], seqs[1])
    show(plain.measure_context(), "压缩后")

    b = plain.meter.breakdown(plain.session, system_prompt=plain.context_builder.system_prompt)
    print(f"  构成：system={b.system_tokens} tools={b.tools_tokens} messages={b.message_tokens}")
    print("  注意：三项之和 ≠ total。total 锚在 provider，构成只是启发式近似。")

    print()
    print("B. provider 回报 usage：baseline 换成真实用量，只估算锚点之后的增量")
    with_usage = build_agent(UsageMock())
    with_usage.run("第一轮问题")
    show(with_usage.measure_context(), "调用后")
    with_usage.session.append_user("还没发给模型的新输入")
    show(with_usage.measure_context(), "新增输入后")
    seqs = with_usage.session.message_event_seqs()
    with_usage.session.append_summary_with_replace("（摘要）", seqs[0], seqs[1])
    show(with_usage.measure_context(), "压缩后")
    print("  → 压缩不需要 provider 回报，压力立刻下降：这就是 delta 的作用。")

    print()
    print("=" * 60)
    print("⑦ 压缩触发器：预算 → 选区间 → 四事件事务（Phase 7）")
    print("=" * 60)

    cfg = CompactionConfig(
        context_window=4_000, reserved_completion_tokens=400,
        headroom_tokens=400, threshold_ratio=0.8, retain_ratio=0.16,
    )
    spec = resolve_spec(cfg)
    print("A. 预算解析（比例 → 绝对 token）")
    print(f"  窗口={cfg.context_window} 预留输出={cfg.reserved_completion_tokens} headroom={cfg.headroom_tokens}")
    print(f"  → 阈值 threshold={spec.threshold_tokens}（= min(窗口×0.8, 压力预算)）")
    print(f"  → 尾部保留 retain={spec.retain_tokens}（= 消息预算×0.16）")

    print()
    print("B. 选区间：尾部保留 + 工具配对保护")
    pair_agent = Agent(
        llm=MockLLM(), registry=make_registry(), compaction_config=cfg,
    )
    # 造一段带工具对的历史，让切点正好落在 tool_call 与 tool_result 之间
    call = ToolCall(id="c1", name="get_weather", arguments={"city": "北京"})
    pair_agent.session.append_user("北京天气怎么样？")
    pair_agent.session.append_assistant(LLMResponse(tool_calls=[call]))
    pair_agent.session.append_tool_result(call, "北京今天晴，24 摄氏度")
    pair_agent.session.append_assistant(LLMResponse(content="北京今天晴，24 摄氏度。"))
    seqs = pair_agent.session.message_event_seqs()
    balanced = pairing_balance(pair_agent.session, seqs)
    names = ["user", "assistant(tool_call)", "tool/result", "assistant"]
    for i, seq in enumerate(seqs):
        mark = "平衡" if balanced[i] else "不平衡 ← 切在这里会拆开工具对"
        print(f"  切点{i}（{names[i]} 之前）: {mark}")

    print()
    print("C. 四事件事务（日志只增不减）")
    compactor = Compactor(TokenMeter(), cfg)
    long_agent = Agent(llm=MockLLM(), registry=make_registry(), compaction_config=cfg)
    for i in range(64):
        long_agent.session.append_user(f"第 {i} 轮：" + "请详细分析这段内容" * 10)
        long_agent.session.append_assistant(
            LLMResponse(content=f"第 {i} 轮回答：" + "这是分析结论" * 10)
        )
    m_before = compactor.meter.measure(long_agent.session)
    selected = select_compactable_range(long_agent.session, m_before, spec.retain_tokens)
    assert selected is not None
    over = "已越阈值 → 该压了" if m_before.total_tokens >= spec.threshold_tokens else "未到阈值"
    print(f"  压缩前：压力={m_before.total_tokens}（阈值 {spec.threshold_tokens}，{over}）日志={len(long_agent.session.events)} 条")
    print(f"  选中区间：{len(selected)} 个节点（尾部保留 {spec.retain_tokens} token 原文）")

    result = compactor.compact(long_agent.session, selected)
    m_after = compactor.meter.measure(long_agent.session)
    print(f"  压缩后：压力={m_after.total_tokens} 日志={len(long_agent.session.events)} 条")
    print()
    print("  新增的四条事件（顺序与 Harness 一致）：")
    for ev in long_agent.session.events[-4:]:
        extra = ""
        if ev.kind == "compaction/summary":
            extra = f" shadowed={ev.payload['shadowed_token_count']} token"
        elif ev.surface_op is not None:
            extra = f" replace [{ev.surface_op.start_seq}..{ev.surface_op.end_seq}]"
        print(f"    seq {ev.seq}: {ev.kind}{extra}")
    print()
    print("  模型视图（压缩后）：")
    for i, msg in enumerate(long_agent.session.derive_messages()[:3]):
        preview = msg.content.replace("\n", " ")[:56]
        print(f"    [{i}] {msg.role}: {preview}...")
    print(f"    ...共 {len(long_agent.session.derive_messages())} 条可见消息")
    print("  注意：compaction/start、summary、end 都不在视图里——它们是审计事实。")

    print()
    print("D. 工具结果裁剪：不调模型就能省 token")
    raw = "命令输出开始\n" + "重复的日志行\n" * 2_000 + "最后一行：错误已修复\n"
    pruned = prune_tool_result(raw)
    print(f"  原始 {len(raw)} 字符 → 裁剪后 {len(pruned)} 字符")
    print(f"  头部保留：{pruned[:20]!r}")
    print(f"  尾部保留：{pruned[-20:]!r}")
    print("  → 先裁剪（零成本）再摘要（一次模型调用）：成本差好几个数量级。")

    print()
    print("E. 自动触发：Agent 在 pre-step 自行压缩")
    auto_agent = Agent(
        llm=MockLLM(), registry=make_registry(),
        compaction_config=CompactionConfig(
            context_window=1_200, reserved_completion_tokens=100,
            headroom_tokens=100, retain_ratio=0.16,
        ),
    )
    for i in range(30):
        auto_agent.run(f"第 {i} 轮：" + "请分析这段较长的内容" * 8)
    print(f"  30 轮后自动压缩了 {len(auto_agent.compaction_log)} 次")
    if auto_agent.compaction_log:
        r = auto_agent.compaction_log[0]
        print(f"  首次：遮蔽 {len(r.shadowed_seqs)} 个节点，约 {r.shadowed_token_count} token")
        reasons = [b.reason for b in series_boundaries(auto_agent.session.events)]
        print(f"  series 边界原因序列：{reasons}")
        print("  → 压缩改写了视图，所以出现 'series'：旧前缀缓存作废。")

    demo_tool_pipeline()
    demo_memory()
    demo_turn()




def demo_turn() -> None:
    """Phase 11：一轮对话的边界、结束原因、聚合用量。

    演示五件事，每一件都对应一个"没有它就查不出来"的审计问题：
        A. 两步结构：一次工具往返 = 两个 step，边界清清楚楚
        B. 结束原因：completed 与 max-tokens 是两种事实，不能都叫"成功"
        C. 截断：max_steps 用尽会抛异常，而不是返回一句像答案的提示
        D. 聚合用量：这轮一共几次请求、多少 token
        E. 崩溃留痕：没写 turn/end 的轮次能被识别出来
    """
    print("=" * 60)
    print("⑨ Turn / Step 生命周期（Phase 11）")
    print("=" * 60)

    class Scripted:
        """按脚本返回响应，用来精确制造"被截断"和"中途崩溃"。"""

        def __init__(self, script):
            self.script = list(script)

        def chat(self, messages, tools, request_key=None):
            return self.script.pop(0)

    registry = ToolRegistry()
    registry.register(
        ToolDefinition(
            "get_weather", "查天气", {"city": {"type": "string"}}, lambda city: f"{city}晴"
        )
    )

    # A. 一次工具往返 = 两个 step
    agent = Agent(
        llm=Scripted(
            [
                LLMResponse(
                    content="我查一下",
                    tool_calls=[ToolCall(id="c1", name="get_weather", arguments={"city": "北京"})],
                    usage=TokenUsage(input_tokens=120, output_tokens=12),
                ),
                LLMResponse(
                    content="北京晴",
                    usage=TokenUsage(input_tokens=200, output_tokens=8),
                    finish_reason="stop",
                ),
            ]
        ),
        registry=registry,
    )
    agent.run("北京天气怎么样？")

    print("  A. 事件骨架（只看生命周期事件）")
    for event in agent.session.events:
        if event.kind.startswith(("turn/", "step/")):
            payload = event.payload or {}
            extra = ""
            if event.kind in ("step/start", "step/end"):
                extra = f" step={payload['step']}"
            elif event.kind == "turn/end":
                extra = f" reason={payload['reason']['kind']}"
            print(f"     seq={event.seq:2d} {event.kind}{extra}")

    # B/C. 结束原因是事实，不是措辞
    usage = agent.session.turn_usage(1)
    print(
        f"\n  B. 第 1 轮：{usage.steps} 次请求，{usage.total()} tokens"
        f"（input {usage.tokens.input_tokens} + output {usage.tokens.output_tokens}）"
    )
    print(f"     结束原因 = {agent.session.turn_ends()[1].kind.value}")

    truncated_llm = Scripted(
        [
            LLMResponse(
                content="先查一下",
                tool_calls=[ToolCall(id="c1", name="get_weather", arguments={"city": "北京"})],
            ),
            LLMResponse(
                content="再查一次",
                tool_calls=[ToolCall(id="c2", name="get_weather", arguments={"city": "上海"})],
            ),
        ]
    )
    limited = Agent(llm=truncated_llm, registry=registry, max_steps=2)
    try:
        limited.run("一直查下去")
    except TurnTruncated as exc:
        print(f"\n  C. max_steps=2 → 抛 TurnTruncated：{exc}")
        print(f"     日志里的结束原因 = {limited.session.turn_ends()[1].kind.value}")
        print("     → 旧写法 `return '达到最大步数'` 会把这句提示当成答案交付出去。")

    # D. 被截断的那一步，文本也要留住
    cut = Agent(
        llm=Scripted([LLMResponse(content="这个故事讲到一半", finish_reason="length")]),
        registry=registry,
    )
    cut.run("讲个长故事")
    end = cut.session.turn_ends()[1]
    print(f"\n  D. finish_reason=length → {end.kind.value}（ok={end.ok}）")
    print(f"     {end.detail}")

    # E. 崩溃留痕
    crash = Session()
    crash.append_turn_start(1)
    crash.append_step_start(1, 1)
    print(f"\n  E. 只写了 turn/start 没写 turn/end → dangling_turn() = {crash.dangling_turn()}")
    print("     → 恢复时据此知道'上一次没走完'，而不是当成一轮正常对话接着用。")


def demo_memory() -> None:
    """Phase 10：记忆是"不可变事实"，不是"每轮重读的配置"。

    演示五件事：
        A. Markdown 解析成结构化记录（档位 + 作用域 + 键）
        B. 首次注入写成一条 protected 消息（不是塞进 system）
        C. 内容没变 → 一个字节都不写（日志噪音会让"请求为什么变"无从判断）
        D. 文件变了 → 追加"完整替换"，不是增量补丁
        E. 压缩不能吃掉记忆（基线在最前面，最容易被误伤）
    """
    print("=" * 60)
    print("⑧ Memory：分档 / 作用域 / 压缩保护（Phase 10）")
    print("=" * 60)

    workspace = Path(tempfile.mkdtemp(prefix="ua-memory-"))
    (workspace / "AGENTS.md").write_text(
        "## 提交\n"
        "- 测试必须全绿\n"
        "- 提交信息用中文\n"
        "\n## 代码风格\n"
        "- 用类型标注: 是\n",
        encoding="utf-8",
    )
    (workspace / "MEMORY.md").write_text(
        "## 用户偏好\n"
        "- 称呼: 老板\n"
        "- 语言: 简体中文\n"
        "\n## 临时\n"
        "- 会议期间别推送通知  <!-- tier:T3 expires:2026-12-05 -->\n",
        encoding="utf-8",
    )

    manager = MemoryManager.from_workspace(workspace)

    print("  A. 解析（文件 → 结构化记录）")
    for document in manager.load():
        print(f"     {Path(document.source.path).name}: {len(document.records)} 条")
    for record in resolve_scopes(manager.all_records(), [DEFAULT_SCOPE]):
        print(f"     {record.tier.value} | {record.key:24s} = {record.value[:20]}")

    print("\n  B. 首次注入：写成一条 protected 消息")
    session = Session()
    baseline = manager.sync(session)
    print(f"     kind={baseline.kind} seq={baseline.seq} protected={baseline.protected}")
    print(f"     模型第 1 条消息（system 之后）开头：{baseline.message.content.splitlines()[1][:36]}…")

    print("\n  C. 内容没变 → 不写任何事件")
    before = len(session)
    manager.sync(session)
    print(f"     事件数 {before} → {len(session)}")

    print("\n  D. 改文件 → 追加完整替换（不是补丁）")
    (workspace / "MEMORY.md").write_text(
        "## 用户偏好\n- 称呼: 老板娘\n", encoding="utf-8"
    )
    update = manager.sync(session)
    print(f"     kind={update.kind} protected={update.protected}")
    print(f"     第 2 行：{update.message.content.splitlines()[1][:40]}…")
    print(f"     旧基线仍在日志里：seq={session.events[0].seq} kind={session.events[0].kind}")

    print("\n  E. 压缩不会吃掉记忆")
    filler = "以下是项目背景资料，用于把上下文压力推高。" * 14
    for i in range(28):
        session.append_user(f"第 {i + 1} 段背景：{filler}")
        session.append_assistant(LLMResponse(content=f"已记录第 {i + 1} 段。"))

    meter = TokenMeter()
    measurement = meter.measure(session)
    total = sum(node.tokens for node in measurement.nodes)
    selected = select_compactable_range(session, measurement, retain_tokens=max(1, total // 4))

    if selected is None:
        print("     历史还不够长，没有可压缩区间")
    else:
        print(f"     基线 seq={baseline.seq}，选中区间 [{selected.start}, {selected.end}]")
        print(f"     区间起点在基线之后：{selected.start > baseline.seq}")
        print("     → 若 first_idx 从 0 开始，区间会是 [0, …]，记忆第一次压缩就没了。")
        before_count = len(session.derive_messages())
        session.append_summary_with_replace(
            "（摘要）此前若干轮背景讨论。", selected.start, selected.end
        )
        visible = session.derive_messages()
        memory_still_visible = any("称呼: 老板娘" in m.content for m in visible)
        print(f"     视图消息数 {before_count} → {len(visible)}（区间被摘要替代）")
        print(f"     压缩后记忆仍在视图里：{memory_still_visible}")
        print(f"     视图里只有最新一份记忆：{sum('工作区记忆' in m.content for m in visible)} 条")


def demo_tool_pipeline() -> None:
    """Phase 9：把"调用工具"变成一条受控流水线。

    演示五件事，每件都对应真实 Agent 的一个风险点：
        阶段顺序    pre → guard → execute 外壳 → 本体 → post
        否决        deny 之后本体一次都不执行
        审批        ask 没有通道时降级为拒绝（安全默认值）
        打回        post 把"成功"改成"带反馈的失败"，模型下一 step 自纠
        并发        只对声明安全的工具开放，结果仍按模型顺序返回
    """
    print("=" * 60)
    print("⑦ Tool Pipeline：策略外壳（Phase 9）")
    print("=" * 60)

    order: list[str] = []

    def echo(text: str) -> str:
        order.append("body")
        return text

    def pre(ctx, nxt):
        order.append("pre")
        return nxt()

    def around(ctx, nxt):
        order.append("execute-wrapper")
        return nxt()

    def post(ctx, nxt):
        order.append("post")
        return nxt()

    registry = ToolRegistry()
    registry.register(
        ToolDefinition("echo", "回显文本", {"type": "object", "properties": {"text": {"type": "string"}}}, echo)
    )
    ToolPipeline(registry, pre_stages=[pre], execute_stages=[around], post_stages=[post]).execute(
        ToolCall(id="c1", name="echo", arguments={"text": "hi"})
    )
    print("  A. 阶段顺序:", " → ".join(order))

    def deny_all(ctx, nxt):
        return PreDecision.deny("示例策略：该工具在生产环境被禁用")

    bodies_before = order.count("body")
    denied = ToolPipeline(registry, pre_stages=[deny_all]).execute(
        ToolCall(id="c2", name="echo", arguments={"text": "x"})
    )
    bodies_after = order.count("body")
    print(f"  B. deny → {denied.content}（本体新增调用 {bodies_after - bodies_before} 次）")

    ask = ToolPipeline(registry, pre_stages=[lambda ctx, nxt: PreDecision.ask("要写入生产库")])
    print(f"  C1. ask 无通道 → {ask.execute(ToolCall(id='c3', name='echo', arguments={'text': 'x'})).content}")

    approve = ToolPipeline(
        registry,
        pre_stages=[lambda ctx, nxt: PreDecision.ask("要写入生产库")],
        approver=AutoApprove(),
    )
    print(f"  C2. ask 已批准 → {approve.execute(ToolCall(id='c4', name='echo', arguments={'text': 'ok'})).content}")

    blocked = ToolPipeline(registry, post_stages=[lambda ctx, nxt: PostDecision.block("结果缺少 --backup 说明，请重试")])
    b = blocked.execute(ToolCall(id="c5", name="echo", arguments={"text": "wrote"}))
    print(f"  D. post block → is_error={b.is_error}，{b.content}")

    def sleepy(seconds: float = 0.5) -> str:
        time.sleep(seconds)
        return "done"

    slow_registry = ToolRegistry()
    slow_registry.register(ToolDefinition("slow", "慢工具", {"type": "object"}, sleepy, timeout=0.1))
    started = time.perf_counter()
    t = ToolPipeline(slow_registry).execute(ToolCall(id="c6", name="slow", arguments={"seconds": 0.5}))
    print(f"  E. 超时 → {t.content}（用时 {time.perf_counter() - started:.2f}s，没被 0.5s 拖住）")

    def work(seconds: float = 0.15) -> str:
        time.sleep(seconds)
        return "ok"

    para_registry = ToolRegistry()
    para_registry.register(
        ToolDefinition("read", "只读", {"type": "object"}, work, is_concurrency_safe=lambda args: True)
    )
    para_registry.register(ToolDefinition("write", "写入", {"type": "object"}, work))
    calls = [ToolCall(id="a", name="read", arguments={}), ToolCall(id="b", name="read", arguments={})]
    started = time.perf_counter()
    ToolPipeline(para_registry).run_batch(calls)
    parallel_time = time.perf_counter() - started

    started = time.perf_counter()
    ToolPipeline(para_registry).run_batch(
        [ToolCall(id="c", name="write", arguments={}), ToolCall(id="d", name="write", arguments={})]
    )
    serial_time = time.perf_counter() - started
    print(f"  F. 两个安全工具并发 {parallel_time:.2f}s / 两个写工具串行 {serial_time:.2f}s")
    print("  → 并发是性能优化，猜错会写坏数据，所以未声明安全就一律串行（fail-closed）。")


if __name__ == "__main__":
    main()
