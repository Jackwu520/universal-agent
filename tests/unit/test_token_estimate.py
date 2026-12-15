"""发前 token 估算（`TokenMeter.estimate`）的契约测试。

四条会静默坏掉的地方：

1. **估算不随内容增长**：加了半本文件估算不变，等于没估——超限照样被 400 打回；
2. **漏算工具 schema**：schema 每一步都要重发，漏掉就是每一轮都低估同一份固定开销；
3. **不认真实用量**：启发式对多字节文本/图片一律偏乐观，而 provider 亲口说的
   prompt tokens 才是上界——不取大者，估算永远只报好消息；
4. **有副作用**：估算顺手记账，于是"估算"这个动作本身污染了成本统计与压力值，
   而账单对不上时没人会想到是一次只读调用改了状态。
"""

from __future__ import annotations

from universal_agent.agent.intelligence.contracts.meter import (
    CHARS_PER_TOKEN,
    IMAGE_CHARS,
    TokenMeter,
)
from universal_agent.agent.intelligence.contracts.types import (
    AssistantMessage,
    ImageBlock,
    SystemMessage,
    TextBlock,
    ToolCallBlock,
    ToolResultMessage,
    ToolSchema,
    Usage,
    UserMessage,
)


def _user(text: str) -> UserMessage:
    return UserMessage(content=[TextBlock(text=text)])


def _tool(name: str, description: str) -> ToolSchema:
    return ToolSchema(
        name=name,
        description=description,
        parameters={"type": "object", "properties": {"path": {"type": "string"}}},
    )


def test_estimate_grows_with_content() -> None:
    """单调性：同样内容加长（或多一条消息）→ 估算不减。"""
    meter = TokenMeter()
    short = [_user("你好")]
    longer_text = [_user("你好" + "补充说明" * 200)]
    more_messages = [*short, _user("再来一条" * 100)]

    assert isinstance(meter.estimate(short), int)
    assert meter.estimate(longer_text) > meter.estimate(short)
    assert meter.estimate(more_messages) > meter.estimate(short)
    # 加长一点点也要看得见：系数若被改成 inf 或估算被短路成常量，这里立刻红。
    assert meter.estimate([_user("你好" + "x")]) >= meter.estimate(short)


def test_tool_schemas_cost_tokens() -> None:
    """工具 schema 每步都重发，必须计入；不计入就是每轮固定低估。"""
    meter = TokenMeter()
    messages = [_user("列目录")]

    without_tools = meter.estimate(messages)
    with_tools = meter.estimate(messages, [_tool("list_dir", "列出目录内容" * 20)])

    assert with_tools > without_tools
    # 再加一个 schema 还要继续涨：说明是逐个累加，不是只看"有没有 tools"。
    assert (
        meter.estimate(
            messages, [_tool("list_dir", "列出目录内容" * 20), _tool("read_file", "读取文件")]
        )
        > with_tools
    )


def test_tool_call_arguments_are_counted() -> None:
    """assistant 的工具调用参数不在 `text` 里，但对 gateway 是实打实的输入 token。"""
    meter = TokenMeter()
    call = ToolCallBlock(id="c1", name="write_file", arguments={"path": "a.py", "text": "x" * 4000})
    with_call = [AssistantMessage(content=[TextBlock(text="我写一下"), call])]
    text_only = [AssistantMessage(content=[TextBlock(text="我写一下")])]

    assert meter.estimate(with_call) > meter.estimate(text_only)


def test_estimate_is_anchored_by_last_usage() -> None:
    """锚点校正：provider 说过上一次 prompt 有 N token，短消息的估算不得低于 N。"""
    meter = TokenMeter(context_window=200_000)
    meter.record(Usage(input_tokens=12_000))

    assert meter.estimate([_user("好")]) >= 12_000
    # 缓存命中的部分同样占窗口：`last_prompt_tokens` 的定义是 input + cache_read。
    meter.record(Usage(cache_read_tokens=30_000))
    assert meter.estimate([_user("好")]) >= 30_000


def test_estimate_is_pure() -> None:
    """纯函数：连续两次结果相同，且快照（含 calls/压力）前后不动。"""
    meter = TokenMeter(context_window=1000)
    meter.record(Usage(input_tokens=100, output_tokens=20))
    before = meter.snapshot()

    messages = [_user("第一句"), _user("第二句")]
    tools = [_tool("list_dir", "列出目录内容")]
    first = meter.estimate(messages, tools)
    second = meter.estimate(messages, tools)

    assert first == second
    assert isinstance(first, int)
    assert meter.snapshot() == before
    assert meter.snapshot().model_dump() == before.model_dump()


# —— 估算分段（C1-6 观测口径）+ 跨层常量对齐 ——————————————


def test_estimate_parts_buckets_by_source() -> None:
    meter = TokenMeter()
    messages = [
        SystemMessage(content=[TextBlock(text="系统规则：不要猜路径")]),
        UserMessage(
            content=[TextBlock(text="【上下文已压缩】以下是更早对话的摘要。\n\n【进展】- 做过")]
        ),
        _user("更早的问题"),
        AssistantMessage(content=[TextBlock(text="更早的回答")]),
        ToolResultMessage(tool_call_id="c1", content=[TextBlock(text="工具结果")]),
        _user("当前任务：继续"),
    ]
    tools = [_tool("list_dir", "列出目录内容")]

    parts = meter.estimate(messages, tools, breakdown=True)

    assert parts == meter.estimate_parts(messages, tools)
    assert set(parts) == {"rules", "task", "memory", "history", "summary", "tools", "images"}
    assert parts["memory"] == 0
    assert parts["rules"] > 0
    assert parts["summary"] > 0
    assert parts["task"] > 0
    assert parts["history"] > 0
    assert parts["tools"] > 0
    assert parts["images"] == 0
    # 各桶合计约等于总量（逐桶取整带来几个 token 的误差）。
    assert abs(sum(parts.values()) - meter.estimate(messages, tools)) < 10


def test_estimate_parts_counts_images_separately() -> None:
    meter = TokenMeter()
    image = ImageBlock(media_type="image/png", data_base64="aGk=")
    messages = [_user("看这一屏"), UserMessage(content=[image])]

    parts = meter.estimate(messages, breakdown=True)

    assert parts["images"] >= int(IMAGE_CHARS / CHARS_PER_TOKEN)
    assert parts["task"] > 0


def test_shared_constants_stay_aligned_across_layers() -> None:
    """跨层常量靠测试钉住：meter 不能反向 import context 层（分层规则）。"""
    from universal_agent.agent.context.builder.builder import IMAGE_CHARS as BUILDER_IMAGE_CHARS
    from universal_agent.agent.context.builder.compact import SUMMARY_MARK
    from universal_agent.agent.intelligence.contracts.meter import _SUMMARY_MARK

    assert IMAGE_CHARS == BUILDER_IMAGE_CHARS
    assert _SUMMARY_MARK == SUMMARY_MARK
    assert CHARS_PER_TOKEN == 2.5


def test_cjk_aware_conversion_is_shared_and_bounded() -> None:
    """P2-05：字符↔token 换算只有一套口径，中文场景的估算偏差有界。

    - `chars_to_tokens`：汉字 1 字/token、其余 `CHARS_PER_TOKEN` 字符/token；
    - `tokens_to_chars`：默认按全中文最坏情况 1 字/token 保守折算，只有显式给出
      更低 CJK 占比时才放宽到 2.5 字符/token；
    - 任意全中文/中英混合文本，只要长度不超过 `tokens_to_chars(budget)`，实际
      估算就不会超出该 token 预算（偏差只有每条消息 4 token 的固定开销）。
    """
    from universal_agent.agent.intelligence.contracts.meter import (
        chars_to_tokens,
        tokens_to_chars,
    )

    chinese = "上下文预算" * 1_000  # 5000 个汉字
    ascii_text = "abcde" * 1_000  # 5000 个 ASCII 字符
    assert chars_to_tokens(chinese) == 5_000
    assert chars_to_tokens(ascii_text) == 2_000
    assert chars_to_tokens("") == 0

    assert tokens_to_chars(1_000) == 1_000
    assert tokens_to_chars(1_000, cjk_share=0.0) == 2_500
    assert tokens_to_chars(1_000, cjk_share=1.0) == 1_000
    assert tokens_to_chars(0) == 0

    budget_tokens = 2_000
    chars_budget = tokens_to_chars(budget_tokens)
    assert chars_budget == budget_tokens  # 全中文最坏情况下 1 token 只给 1 字符
    meter = TokenMeter()
    assert meter.estimate([_user("汉" * chars_budget)]) <= budget_tokens + 4
    mixed = _user("汉" * (chars_budget // 2) + "a" * (chars_budget - chars_budget // 2))
    assert meter.estimate([mixed]) <= budget_tokens + 4
