"""Token 记账测试：四字段互斥、累加、上下文压力、预算判定与估算口径。"""

from __future__ import annotations

from universal_agent.agent.intelligence.contracts.meter import (
    CHARS_PER_TOKEN,
    IMAGE_CHARS,
    TokenMeter,
    effective_input_budget,
)
from universal_agent.agent.intelligence.contracts.types import (
    ImageBlock,
    TextBlock,
    ToolResultMessage,
    ToolSchema,
    Usage,
    UserMessage,
)
from universal_agent.agent.intelligence.routing.registry import ModelCapability


def _tool(name: str, description: str) -> ToolSchema:
    return ToolSchema(
        name=name,
        description=description,
        parameters={"type": "object", "properties": {"path": {"type": "string"}}},
    )


def test_usage_fields_add_up_without_double_counting() -> None:
    meter = TokenMeter(context_window=1000)

    meter.record(Usage(input_tokens=100, output_tokens=20, cache_read_tokens=300))
    meter.record(Usage(input_tokens=50, output_tokens=10, cache_write_tokens=200))

    snapshot = meter.snapshot()
    assert snapshot.calls == 2
    assert snapshot.input_tokens == 150
    assert snapshot.output_tokens == 30
    assert snapshot.cache_read_tokens == 300
    assert snapshot.cache_write_tokens == 200
    assert snapshot.last_prompt_tokens == 50
    assert snapshot.context_pressure == 0.05


def test_pressure_is_none_without_context_window() -> None:
    meter = TokenMeter()
    meter.record(Usage(input_tokens=10))

    assert meter.snapshot().context_pressure is None


def test_usage_addition_preserves_all_fields() -> None:
    total = Usage(
        input_tokens=1, output_tokens=2, cache_read_tokens=3, cache_write_tokens=4
    ) + Usage(input_tokens=10, output_tokens=20, cache_read_tokens=30, cache_write_tokens=40)

    assert total == Usage(
        input_tokens=11, output_tokens=22, cache_read_tokens=33, cache_write_tokens=44
    )
    assert total.total() == 110


# —— C1 输出预留与预算判定（T04）——


def test_effective_input_budget_three_branches() -> None:
    """T04：共享窗口 / 独立计量 / 预留吃满窗口（以及未声明窗口）。"""
    shared = effective_input_budget(
        ModelCapability(context_window=4_000, source="explicit"), requested_output=2_048
    )
    assert shared.enabled is True
    assert shared.input_budget == 4_000 - 2_048 - 256
    assert shared.output_reserve == 2_048
    assert shared.safety_margin == 256
    assert shared.reason == "ok"

    # 输出预留不得超模型自身上限：max_output_tokens 更小时取它。
    clamped = effective_input_budget(
        ModelCapability(context_window=32_768, max_output_tokens=1_024, source="explicit"),
        requested_output=2_048,
    )
    margin = max(256, int(32_768 * 0.05))
    assert clamped.enabled is True
    assert clamped.output_reserve == 1_024
    assert clamped.safety_margin == margin
    assert clamped.input_budget == 32_768 - 1_024 - margin

    # 输入输出独立计量（D7 保留的未验证分支）：窗口即输入上限，只扣余量。
    independent = effective_input_budget(
        ModelCapability(context_window=10_000, output_shares_window=False, source="explicit"),
        requested_output=2_048,
    )
    assert independent.enabled is True
    assert independent.input_budget == 10_000 - max(256, int(10_000 * 0.05))
    assert independent.output_reserve == 2_048

    # 预留吃满窗口：不给负数当预算，明确关闭并带非空原因。
    full = effective_input_budget(
        ModelCapability(context_window=2_000, source="explicit"), requested_output=2_048
    )
    assert full.enabled is False
    assert full.input_budget == 0
    assert full.reason

    # 未声明窗口：关闭保护 + 非空原因（禁止静默宣称已启用）。
    unknown = effective_input_budget(ModelCapability(), requested_output=2_048)
    assert unknown.enabled is False
    assert unknown.reason


# —— C1 估算覆盖：工具 / 中英文 / 图片 ——————————————


def test_many_tool_schemas_inflate_the_estimate() -> None:
    """T11：20 个工具 schema 每一步都要重发，估算必须显著变大。"""
    import json

    meter = TokenMeter()
    messages = [UserMessage(content=[TextBlock(text="列目录并读文件")])]
    tools = [_tool(f"tool_{index}", f"第 {index} 个工具的说明" * 20) for index in range(20)]

    bare = meter.estimate(messages)
    loaded = meter.estimate(messages, tools)

    # 工具 schema 的字符量级与估算增量方向一致，且 20 个工具至少要带来几千 token。
    chars = len(json.dumps([tool.model_dump() for tool in tools], ensure_ascii=False))
    assert loaded - bare > 2_000
    assert loaded - bare >= chars / CHARS_PER_TOKEN


def test_chinese_text_estimates_higher_than_code_at_same_length() -> None:
    """T12：同一字符数下 中文 > 混合 > 英文/代码（2.5 字符/token 不是中文的账）。"""
    meter = TokenMeter()
    chinese = [UserMessage(content=[TextBlock(text="汉" * 120)])]
    mixed = [UserMessage(content=[TextBlock(text="汉" * 60 + "x" * 60)])]
    code = [UserMessage(content=[TextBlock(text="x" * 120)])]

    cn = meter.estimate(chinese)
    mx = meter.estimate(mixed)
    cd = meter.estimate(code)

    assert cn > mx > cd
    # 中文按 1 字/token 的保守下界：120 字至少 120 token（另加每条消息 4 token 开销）。
    assert cn >= 120


def test_images_are_counted_in_the_token_estimate() -> None:
    """T13：图片在 `message.text` 之外，但必须计入估算（此前 token 账严重低估）。"""
    meter = TokenMeter()
    image = ImageBlock(media_type="image/png", data_base64="aGk=")
    lower_bound = int(IMAGE_CHARS / CHARS_PER_TOKEN)

    text_only = [UserMessage(content=[TextBlock(text="看这一屏")])]
    with_image = [UserMessage(content=[TextBlock(text="看这一屏"), image])]
    assert meter.estimate(with_image) >= meter.estimate(text_only) + lower_bound

    # 工具结果里的图片同样要算：手机世界一次 observe 就带图。
    without = [ToolResultMessage(tool_call_id="c1", content=[TextBlock(text="截图")])]
    tool_image = [ToolResultMessage(tool_call_id="c1", content=[TextBlock(text="截图"), image])]
    assert meter.estimate(tool_image) >= meter.estimate(without) + lower_bound


# —— C1 reasoning token：拆分视图不重复计数（T14 离线部分）——


def test_reasoning_tokens_are_a_split_view_not_double_counted() -> None:
    usage = Usage(input_tokens=100, output_tokens=64, reasoning_tokens=60)
    # reasoning 已包含在 output_tokens 内，total() 语义不变。
    assert usage.total() == 100 + 64

    combined = usage + Usage(output_tokens=10, reasoning_tokens=5)
    assert combined.output_tokens == 74
    assert combined.reasoning_tokens == 65
    assert combined.total() == 100 + 74


# —— C1 旧校准数据：新 meter 不继承旧锚点（T20）——


def test_new_meter_does_not_inherit_old_anchor() -> None:
    """T20：rebind 重建 meter 后，旧模型的真实用量锚点不得成为新窗口的地板。"""
    old = TokenMeter(context_window=200_000)
    old.record(Usage(input_tokens=120_000))
    assert old.estimate([UserMessage(content=[TextBlock(text="好")])]) >= 120_000

    fresh = TokenMeter(context_window=8_000)  # 等价于 `Agent.rebind()` 里的重建
    assert fresh.snapshot().last_prompt_tokens == 0
    assert fresh.estimate([UserMessage(content=[TextBlock(text="好")])]) < 120_000
    # 账单累计跟会话走：旧 meter 的累计量不因新建另一个 meter 而消失。
    assert old.snapshot().input_tokens == 120_000
