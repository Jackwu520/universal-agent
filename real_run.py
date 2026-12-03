"""Phase 8 联调脚本：用真实 provider 跑通整条链路。

与 main.py 的区别：
    main.py     全 MockLLM，验证"机制"（可离线、可重复、零成本）
    real_run.py 真实网络，验证"机制在真实世界里是否成立"（usage 口径、缓存命中、路由头）

它回答四个只有真实 provider 才能回答的问题：

    Q1 工具调用真的能往返吗？      → assistant.tool_calls 的 JSON 字符串能不能被我们解析、执行、回填
    Q2 usage 真的能当锚点吗？      → provider 报的 token 数是否 ≥ 我们的启发式估算
    Q3 前缀缓存真的会命中吗？      → 同一会话第二次请求的 cached_tokens 是否 > 0
    Q4 request series 有意义吗？   → header 只在配置变化/视图改写时追加，而不是每步一条

用法：
    python real_run.py              # 基础联调（2 个 turn）
    python real_run.py --compact    # 额外验证"真实 LLM 生成摘要"的压缩事务
    python real_run.py --resume     # 持久化演示：落盘 → 关进程 → 恢复 → 续聊
"""

from __future__ import annotations

import sys
import time
from datetime import datetime, timezone

from agent.compaction import CompactionConfig, Compactor
from agent.core import Agent
from agent.llm import LLMResponse, Message
from agent.llm.openai_compat import LLMError, OpenAIConfig, OpenAICompatibleLLM, load_env_file
from agent.session.persistence import SessionStore
from agent.context.meter import TokenMeter
from agent.tools import ToolDefinition, ToolRegistry

# 会话日志根目录。放工作区下，方便直接用编辑器打开看。
SESSIONS_DIR = "runs"

SYSTEM_PROMPT = (
    "你是一个简洁的工程助手。需要算术时优先调用 calculator 工具，"
    "拿到工具结果后再回答，不要自己心算。"
)

# 一段真实的项目档案：既让模型有背景，也把前缀撑过缓存的最小可缓存长度。
# 实测本 provider：prompt≈834 tokens 时 cached 恒为 0，≈1234 才开始出现命中，
# 所以"前缀缓存没命中"有时不是代码问题，而是前缀还不够长。
PROJECT_BRIEF = """
【项目档案】
我们在用 Python 复刻 DeepSeek Harness 的核心架构，构建一个与具体设备解耦的 Universal Agent。
核心概念：
1. Session 是只追加的事件日志，事件有自增 seq，类型包括 user/message、assistant/message、
   tool/call、tool/result、request/header、request/context、compaction/start、compaction/summary、
   compaction/end。任何模块都不能改写已有事件。
2. Context 是每步重新组装的视图，由 system prompt、运行时提示、工具 schema 和投影后的消息组成。
   视图可以变，日志不能变。
3. 压缩不是删除历史，而是向日志追加一条 user/message，携带 surface_op: replace，
   把 [startSeq, endSeq] 区间从模型视图中遮蔽，并在区间起点插入摘要文本。
   压缩事务严格四步：start → summary → user/message(replace) → end。
4. 压缩阈值 = min(窗口×0.8, 消息预算−headroom)，尾部保留 = 消息预算×0.16，
   切点必须落在工具配对平衡的位置，不能把 tool_call 和 tool_result 拆开。
5. token-meter 用启发式估算做增量定价，但总量必须锚定 provider 上报的 usage；
   只有当 usage 不小于启发式估算时才允许当锚点，否则锚点会偏低、压缩会迟到。
6. request/header 只在首次请求、配置变化、视图被改写时追加，不是每个 step 都写。
   它的作用是让"这次请求在什么条件下构造"可回放，也是前缀缓存分析的依据。
7. 前缀缓存的前提是字节前缀完全稳定，并且请求被路由到同一台后端；
   适配器通过会话路由头实现黏性路由，缓存写入是异步的，命中不是确定性的。
以上是背景资料，回答问题时不需要复述。
"""


# ---------------------------------------------------------------------------
# 工具（与 main.py 同一套，方便对照）
# ---------------------------------------------------------------------------


def calculator(expression: str) -> str:
    allowed = set("0123456789+-*/(). %")
    if not set(expression) <= allowed:
        raise ValueError(f"表达式只允许数字和 + - * / ( ) . %，收到: {expression}")
    return str(eval(expression, {"__builtins__": {}}, {}))  # noqa: S307 - 已限字符集


def get_weather(city: str) -> str:
    return f"{city}：晴，24°C（示例数据）"


def build_registry() -> ToolRegistry:
    registry = ToolRegistry()
    registry.register(
        ToolDefinition(
            name="calculator",
            description="计算一个算术表达式，例如 17*23+(5*6)",
            parameters={
                "type": "object",
                "properties": {"expression": {"type": "string", "description": "算术表达式"}},
                "required": ["expression"],
            },
            handler=calculator,
        )
    )
    registry.register(
        ToolDefinition(
            name="get_weather",
            description="查询城市天气",
            parameters={
                "type": "object",
                "properties": {"city": {"type": "string"}},
                "required": ["city"],
            },
            handler=get_weather,
        )
    )
    return registry


# ---------------------------------------------------------------------------
# 观察工具：一切数字都从日志里读，而不是从内存变量里读
# ---------------------------------------------------------------------------


def print_usage_table(session) -> None:
    """把每条 assistant/message 携带的 usage 摊开。

    注意数据来源是 Session 日志的 payload——这正好证明"用量是事实，可回放"：
    重启进程、重放日志，这张表还能一模一样地重建出来。
    """
    print("  seq | input | cache_read | output | total | finish")
    total_cached = 0
    for ev in session.events:
        if ev.kind != "assistant/message" or not ev.payload:
            continue
        usage = ev.payload.get("usage")
        if usage is None:
            continue
        total_cached += usage.cache_read_tokens
        print(
            f"  {ev.seq:>3} | {usage.input_tokens:>5} | {usage.cache_read_tokens:>10} | "
            f"{usage.output_tokens:>6} | {usage.total():>5} | {ev.payload.get('finish_reason')}"
        )
    print(f"  累计缓存命中: {total_cached} tokens")


def print_turn_table(session) -> None:
    """按轮摊开：怎么结束的、几步、多少 token。

    全部来自日志：turn/end 事件里既有结束原因，也有聚合用量。
    它回答的是"逐条 usage 表"回答不了的问题 —— 我这一次提问，总共花了多少。
    """
    ends = session.turn_ends()
    if not ends:
        print("  （没有已收尾的轮次）")
        return
    print("  turn | 结束原因   | 步数 | input | cache_read | output | total")
    for turn in sorted(ends):
        usage = session.turn_usage(turn)
        end = ends[turn]
        print(
            f"  {turn:>4} | {end.kind.value:<10} | {usage.steps:>4} | "
            f"{usage.tokens.input_tokens:>5} | {usage.tokens.cache_read_tokens:>10} | "
            f"{usage.tokens.output_tokens:>6} | {usage.total():>5}"
        )
    dangling = session.dangling_turn()
    print(f"  未收尾的轮次: {dangling if dangling is not None else '无'}")


def print_measurement(agent: Agent) -> None:
    m = agent.measure_context()
    print(
        f"  锚点类型={m.baseline_kind} 锚点={m.baseline_tokens} "
        f"增量={m.surface_delta_tokens:+d} 压力={m.total_tokens}"
    )
    print(f"  启发式 surface={m.surface_tokens}（与 provider 数字必然不同——所以锚在 usage 上）")


def print_series_summary(session) -> None:
    headers = [e.payload for e in session.events if e.kind == "request/header"]
    print(f"  request/header 事件 {len(headers)} 条：" + ", ".join(
        f"{h['reason']}{'*' if h['starts_series'] else ''}" for h in headers
    ))
    print(f"  surface_generation={session.surface_generation}（每压缩一次 +1）")


def make_summarizer(llm: OpenAICompatibleLLM, request_key: str):
    """真实摘要器：把待压缩的历史交给同一个模型压成要点。

    两个工程细节：
    1. 摘要请求也要带同一个 request_key——它复用的正是会话的前缀，
       不带就落到别的后端，白花钱。
    2. 摘要必须比原文短（Compactor 会断言收缩）。所以提示词里
       直接给字数上限，而不是只说"总结一下"。
    """

    def summarize(messages) -> str:
        transcript = "\n".join(f"[{m.role}] {m.content}" for m in messages)
        prompt = (
            "把下面的对话压缩成要点，保留关键事实、数字和结论。"
            "只输出摘要正文，不超过 200 字。\n\n" + transcript
        )
        response = llm.chat(
            [
                Message(role="system", content="你是上下文压缩器，只做信息浓缩，不回答问题。"),
                Message(role="user", content=prompt),
            ],
            [],
            request_key=request_key,
        )
        return response.content.strip()

    return summarize


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------


def describe_config(config: OpenAIConfig) -> None:
    masked = config.api_key[:10] + "..." + config.api_key[-4:]
    print(f"  base_url = {config.base_url}")
    print(f"  model    = {config.model}（provider={config.provider}）")
    print(f"  api_key  = {masked}")
    print(f"  路由头   = {config.session_header or '(无)'}")
    print(f"  usage 口径 = {config.usage_schema}（openai=prompt 含缓存，anthropic=input 不含缓存）")


def _agent_for(
    config: OpenAIConfig, llm: OpenAICompatibleLLM, session, meter: TokenMeter | None = None
) -> Agent:
    return Agent(
        llm=llm,
        registry=build_registry(),
        system_prompt=SYSTEM_PROMPT,
        call_config=config.call_config(),
        session=session,
        meter=meter or TokenMeter(),
    )


def run_resume_demo(config: OpenAIConfig, llm: OpenAICompatibleLLM) -> int:
    """Phase 12 演示：落盘 → 关闭 → 恢复 → 续聊，全程真实 provider。

    它回答三个只有"真的重启一次"才能回答的问题：
        Q1 恢复出来的历史，provider 会接受吗？（悬空工具调用会不会被 400）
        Q2 恢复后的第一次请求，日志里记的是 resume 还是 initial？
        Q3 全新的 TokenMeter 能从日志重建锚点吗？（锚点只存内存的话，重启就没了）
    """
    store = SessionStore(SESSIONS_DIR)
    sid = f"demo-{datetime.now(timezone.utc):%m%d-%H%M%S}"

    print("=" * 74)
    print("Phase 12 持久化演示（真实 provider）")
    print("=" * 74)
    describe_config(config)

    # ---------- 第一段：新会话，跑一轮 ----------
    print(f"\n[1] 新会话 {sid}")
    session = store.create(sid)
    agent = _agent_for(config, llm, session)
    q1 = "请用 calculator 计算 23*17，然后一句话说明结果。"
    a1 = agent.run(q1)
    print(f"  Q: {q1}")
    print(f"  A: {a1[:220]}")
    print(f"  事件 {len(session)} 条，下一轮编号 {session.next_turn()}")
    print(f"  结束原因 {[f'{k}:{v.kind.value}' for k, v in session.turn_ends().items()]}")
    session.close()

    log_path = store.log_path(sid)
    lines = log_path.read_text(encoding="utf-8").splitlines()
    print(f"  已落盘：{log_path}")
    print(f"  磁盘 {len(lines)} 行 = 1 行 header + {len(lines) - 1} 条事件，"
          f"{log_path.stat().st_size} 字节（纯文本，可直接打开）")

    # ---------- 第二段：模拟进程重启 ----------
    print("\n[2] 模拟进程重启：重新打开同一份日志")
    restored = store.open(sid)
    print(f"  恢复事件 {len(restored)} 条，下一轮编号 {restored.next_turn()}")
    print(f"  request_key 沿用 {restored.request_key}（路由亲和不该因重启漂移）")
    print(f"  崩溃修复：{restored.repair_report.describe()}")

    meter = TokenMeter()  # 全新计量器：锚点只能来自日志
    agent2 = _agent_for(config, llm, restored, meter)
    q2 = "刚才那个计算结果再加 1 是多少？直接回答，不要调用工具。"
    a2 = agent2.run(q2)
    print(f"  Q: {q2}")
    print(f"  A: {a2[:220]}")

    reasons = [
        ev.payload["reason"] for ev in restored.events if ev.kind == "request/header"
    ]
    print(f"  request/header 序列：{reasons}（期望 initial → resume）")

    measurement = meter.measure(restored)
    print(
        f"  恢复后计量：{measurement.total_tokens} tokens，"
        f"锚点类型 {measurement.baseline_kind}（{measurement.baseline_tokens}）"
        "，期望 usage = 锚点来自日志"
    )

    print("\n[3] 按轮审计（跨两次进程）")
    print_turn_table(restored)
    restored.close()

    print("\n完成。日志文件就在上面那个路径，可以关掉重跑看到 'resume' 被复用。")
    return 0


def main(argv: list[str]) -> int:
    load_env_file(".env")
    try:
        config = OpenAIConfig.from_env()
    except LLMError as exc:
        print(f"配置错误：{exc}")
        return 1

    llm = OpenAICompatibleLLM(config)
    meter = TokenMeter()

    if "--resume" in argv:
        return run_resume_demo(config, llm)

    print("=" * 74)
    print("Phase 8 真实 provider 联调")
    print("=" * 74)
    describe_config(config)

    # 小窗口 + 真实摘要器（只在 --compact 模式下启用自动压缩）
    compact_mode = "--compact" in argv
    # --cache：把前缀撑过最小可缓存长度，并用 3s 间隔等缓存落盘
    cache_mode = "--cache" in argv
    system_prompt = SYSTEM_PROMPT + ("\n" + PROJECT_BRIEF if cache_mode else "")
    compaction_config = CompactionConfig(
        context_window=6_000,
        reserved_completion_tokens=800,
        headroom_tokens=800,
        retain_tokens=800,
        auto=compact_mode,
    )
    compactor = Compactor(
        meter,
        compaction_config,
        summarize=make_summarizer(llm, "compact-summarizer"),
    )
    agent = Agent(
        llm=llm,
        registry=build_registry(),
        system_prompt=system_prompt,
        call_config=config.call_config(),
        compaction_config=compaction_config,
        compactor=compactor,
        meter=meter,
    )

    if compact_mode:
        seed_history(agent)

    # ---------- Turn 1：工具往返 ----------
    print("\n[1] 工具往返：让模型调用 calculator")
    q1 = "请用 calculator 工具计算 17*23+(5*6)，然后告诉我结果。"
    try:
        a1 = agent.run(q1)
    except LLMError as exc:
        print(f"  调用失败：{exc}")
        return 1
    print(f"  Q: {q1}")
    print(f"  A: {a1[:300]}")

    # ---------- Turn 2：同会话追加，观察缓存 ----------
    print("\n[2] 同会话第二轮：前缀应当命中缓存")
    if cache_mode:
        # 缓存写入是异步的：同一前缀立刻再发一次往往还不命中（实测），
        # 等几秒再发才看得到 cached_tokens。这不是"缓存不稳定"，
        # 而是缓存系统本来就是"尽力而为"的——所以计量不能依赖它命中。
        time.sleep(3)
    q2 = "把刚才的结果除以 2，直接给结论，不用工具。"
    try:
        a2 = agent.run(q2)
    except LLMError as exc:
        print(f"  调用失败：{exc}")
        return 1
    print(f"  Q: {q2}")
    print(f"  A: {a2[:300]}")

    # ---------- 观察 ----------
    print("\n[3] provider usage（来自 Session 日志的 assistant/message 事件）")
    print_usage_table(agent.session)

    print("\n[4] token-meter：锚点是否来自 provider")
    print_measurement(agent)

    print("\n[5] request series 与日志结构")
    print_series_summary(agent.session)
    print(f"  日志事件总数={len(agent.session)}，" f"模型可见消息={len(agent.session.derive_messages())}")
    print(f"  HTTP 调用次数={llm.call_count}")

    print("\n[6] 按轮审计：结束原因 + 聚合用量（来自 turn/end 事件）")
    print_turn_table(agent.session)

    if compact_mode:
        print("\n[7] 压缩事务（真实摘要器）")
        for result in agent.compaction_log:
            print(
                f"  压缩 {result.compaction_id}: 遮蔽事件 {result.shadowed_range}，"
                f"shadow price={result.shadowed_token_count} tokens，摘要 {len(result.summary)} 字"
            )
        kinds = [e.kind for e in agent.session.events if e.kind.startswith("compaction/")]
        replaced = [e for e in agent.session.events if e.surface_op is not None]
        print(f"  审计事件: {kinds}")
        for ev in replaced:
            print(
                f"  遮蔽指令: user/message(seq={ev.seq}) 接管 "
                f"[{ev.surface_op.start_seq}, {ev.surface_op.end_seq}]"
            )
            print(f"  摘要原文: {ev.message.content[:120]}...")
        print(f"  模型可见消息数（压缩后）={len(agent.session.derive_messages())}")

    print("\n完成。上面的数字都是真实 provider 报的，不是估算。")
    return 0


def seed_history(agent: Agent) -> None:
    """给一个"已存在的长会话"打底，避免为了触发压缩而真的跑十几轮请求。

    直接往 append-only 日志里追加历史，等价于"恢复一个旧会话"：
    这正是事件日志的好处——历史可以重建，不需要重新花钱跑一遍。
    """
    filler = (
        "以下是项目背景资料：Session 是只追加的事件日志，压缩不是删除历史，"
        "而是追加一条 replace 指令把区间从模型视图里遮蔽。日志仍然可回放、可审计。"
    )
    for i in range(9):
        agent.session.append_user(f"第 {i + 1} 段背景（请记住）：{filler * 30}")
        agent.session.append_assistant(LLMResponse(content=f"已记录第 {i + 1} 段背景。"))
    print(f"  已注入 {len(agent.session)} 条历史事件用于触发压缩")


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
