"""Token 记账、上下文预算判定与压力估算。

记账口径必须统一，否则"这个会话烧了多少钱"永远算不对：`Usage` 四字段互斥，
`input_tokens` **不含**缓存命中部分。这里只做累加与压力估算，不做价格换算——
价格是配置，不是代码。

`estimate()` 是**发请求前的保守估算**，不是真实 token 计数：真计数要 tokenizer，
而不同 provider 的 tokenizer 不同，引进来就是一份永远对不齐的依赖。所以这里用字符
启发式 + 偏保守的系数，只在"显式声明了 token 窗口"时才有调用方（见 DEC-002）。
"""

from __future__ import annotations

import json
import math
from collections.abc import Sequence
from typing import Literal, overload

from universal_agent.agent.intelligence.contracts.types import (
    AssistantMessage,
    ImageBlock,
    Message,
    StrictModel,
    ToolSchema,
    Usage,
    UserMessage,
)
from universal_agent.agent.intelligence.routing.registry import BudgetDecision, ModelCapability

# 1 个 token 平均能装多少**非汉字**字符（英文/代码）。**故意取小**（宁可多压不可溢出）：
# 中文与代码类内容实测 1 token 约 1~3 字符，取 2.5 会让估算偏大，代价只是早压一次，
# 而低估的代价是请求被网关打回 400、整个 turn 白跑。以后按 provider 校准只改这一个数。
# 换算统一走下面两个公开函数（`chars_to_tokens` / `tokens_to_chars`）：`config.py` 的
# 字符预算夹取与 `compact.py` 的摘要输入夹取都 import 它们，不再各自乘这个系数。
CHARS_PER_TOKEN: float = 2.5

# 汉字的 token 密度比英文/代码高得多：实测中文 1 token 约 1~1.5 个汉字。
# 不分档会让同一字符数下的中文长上下文被系统性低估（2.5 字符/token 是给英文/代码的账）。
# 取 1.0 字/token 是偏保守的一端，与"只允许高估"的原则一致。
_CJK_CHARS_PER_TOKEN: float = 1.0

# 一张图在请求里折算成多少字符。**必须与 `agent/context/builder/builder.py` 的
# `IMAGE_CHARS` 同源**：Cognition（RANK 1）不能反向 import context（RANK 5），
# 所以两处各留一份常量，并由 `tests/unit/test_token_estimate.py` 断言相等钉住。
# 不在这里另立"每张图多少 token"——换算仍走 `CHARS_PER_TOKEN`。
IMAGE_CHARS = 8_000

# 压缩摘要消息的固定前缀。与 `agent/context/builder/compact.py` 的 `SUMMARY_MARK` 对齐；
# 同样因分层不能 import context 层，靠测试钉住两边一致。
_SUMMARY_MARK = "【上下文已压缩】"

# 每条消息的角色/结构开销（`<|im_start|>role` 一类的模板 token）。
# 不算进去时，几百条短消息的会话会被估算低估一大截。
_MESSAGE_OVERHEAD_TOKENS = 4

# `estimate_parts()` 的固定桶。`memory` 在消息层不可再分（见该函数 docstring）。
_PART_KEYS = ("rules", "task", "memory", "history", "summary", "tools", "images")


class MeterSnapshot(StrictModel):
    calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    last_prompt_tokens: int = 0
    context_pressure: float | None = None


def effective_input_budget(
    cap: ModelCapability,
    *,
    requested_output: int,
    safety_ratio: float = 0.05,
) -> BudgetDecision:
    """这一次最多能发多少 token 的输入。

    纯函数，三条硬约束：

    1. 输出预留不得超模型自身上限（`min(requested_output, max_output_tokens)`）；
    2. 输出预留 + 安全余量吃满窗口时明确返回 `enabled=False`（不给负数当预算），
       由上层用 `ErrorCode.CONFIG_INVALID` 报错；
    3. 安全余量不小于 256 token：估算是启发式，`_MESSAGE_OVERHEAD_TOKENS` 只算了角色
       开销，没算 provider 模板的 tool-use 包裹；`safety_ratio=5%` 只在大窗口时起作用。

    `context_window is None`（未声明）→ 整段跳过、不启用保护，且 `reason` 非空，
    调用方必须把它当成"没有保护"如实上报（禁止静默宣称已启用）。
    """
    if cap.context_window is None:
        return BudgetDecision(enabled=False, reason="context window unknown")
    window = cap.context_window
    if window <= 0:
        return BudgetDecision(enabled=False, reason=f"invalid context window {window}")

    out = max(requested_output, 0)
    if cap.max_output_tokens is not None:
        out = min(out, cap.max_output_tokens)
    margin = max(256, int(window * safety_ratio))

    if not cap.output_shares_window:
        # 输入输出独立计量的网关：窗口即输入上限，只扣余量。
        # **未验证**：当前没有这样的真实 provider 可跑（D7 保留该分支并明示）。
        budget = window - margin
        if budget <= 0:
            return BudgetDecision(
                enabled=False,
                output_reserve=out,
                safety_margin=margin,
                reason=f"margin {margin} >= input-only window {window}",
            )
        return BudgetDecision(
            enabled=True,
            input_budget=budget,
            output_reserve=out,
            safety_margin=margin,
            reason="ok",
        )

    usable = window - out - margin
    if usable <= 0:
        return BudgetDecision(
            enabled=False,
            output_reserve=out,
            safety_margin=margin,
            reason=f"output reserve {out} + margin {margin} >= window {window}",
        )
    return BudgetDecision(
        enabled=True,
        input_budget=usable,
        output_reserve=out,
        safety_margin=margin,
        reason="ok",
    )


class TokenMeter:
    def __init__(self, *, context_window: int | None = None) -> None:
        self._context_window = context_window
        self._snapshot = MeterSnapshot()

    def record(self, usage: Usage) -> None:
        current = self._snapshot
        self._snapshot = MeterSnapshot(
            calls=current.calls + 1,
            input_tokens=current.input_tokens + usage.input_tokens,
            output_tokens=current.output_tokens + usage.output_tokens,
            cache_read_tokens=current.cache_read_tokens + usage.cache_read_tokens,
            cache_write_tokens=current.cache_write_tokens + usage.cache_write_tokens,
            last_prompt_tokens=usage.input_tokens + usage.cache_read_tokens,
            context_pressure=self._pressure(usage),
        )

    def _pressure(self, usage: Usage) -> float | None:
        if not self._context_window:
            return None
        prompt = usage.input_tokens + usage.cache_read_tokens
        return round(prompt / self._context_window, 4)

    @overload
    def estimate(
        self,
        messages: Sequence[Message],
        tools: Sequence[ToolSchema] = (),
        *,
        breakdown: Literal[False] = False,
    ) -> int: ...

    @overload
    def estimate(
        self,
        messages: Sequence[Message],
        tools: Sequence[ToolSchema] = (),
        *,
        breakdown: Literal[True],
    ) -> dict[str, int]: ...

    def estimate(
        self,
        messages: Sequence[Message],
        tools: Sequence[ToolSchema] = (),
        *,
        breakdown: bool = False,
    ) -> int | dict[str, int]:
        """这次请求大概要占多少 token。**纯函数**：只读快照，不记账、不发请求。

        两段口径拼起来，取大者：

        1. **字符启发式**（下界）：消息文本 + assistant 的工具调用参数 + 每条消息的
           固定开销 + 工具 schema 的 `name + description + 参数 JSON` + 图片
           （每张 `IMAGE_CHARS` 字符，不再因为图片不在 `message.text` 里而漏算）。
           文本按 "汉字 1 字/token、其余 `CHARS_PER_TOKEN` 字符/token" 折算——同一
           字符数下中文估算大于英文/代码，避免中文长上下文被系统性低估。
        2. **锚点校正**（上界）：`record()` 记下的上一次真实 prompt tokens。启发式对
           图片、多字节文本、provider 模板一律偏乐观，而真实用量是 provider 亲口说的。
           有锚点时取 `max(启发式, 锚点)`——估算只允许比现实大，不允许比现实小。

        `breakdown=True` 时不返回总量，改返回 `estimate_parts()` 的七桶明细。

        为什么不是精确值：精确计数要引 tokenizer 依赖（各 provider 还不一样），
        本阶段只承诺"保守不溢出"（DEC-002 §6.3）。精度校准归 P3 真机契约回放。
        """
        if breakdown:
            return self.estimate_parts(messages, tools)
        return max(self._heuristic(messages, tools), self._snapshot.last_prompt_tokens)

    def _heuristic(self, messages: Sequence[Message], tools: Sequence[ToolSchema]) -> int:
        cjk = 0
        other = 0
        images = 0
        for message in messages:
            text = _message_text(message)
            count = _cjk_count(text)
            cjk += count
            other += len(text) - count
            images += _image_count(message)
        for tool in tools:
            text = _tool_text(tool)
            count = _cjk_count(text)
            cjk += count
            other += len(text) - count
        weighted = cjk / _CJK_CHARS_PER_TOKEN + (other + images * IMAGE_CHARS) / CHARS_PER_TOKEN
        return math.ceil(weighted) + _MESSAGE_OVERHEAD_TOKENS * len(messages)

    def estimate_parts(
        self,
        messages: Sequence[Message],
        tools: Sequence[ToolSchema] = (),
    ) -> dict[str, int]:
        """按来源拆分的输入 token 估算（供 C1-6 观测）。

        七个桶：

        - `rules`   system / developer 消息（系统提示词容器整体）
        - `task`    最后一条非摘要的 user 消息（当前任务）
        - `memory`  记忆/经验注入——`PromptBuilder` 把它们合进同一条 system 文本，
          消息层不可再分，**恒为 0**；要精确分段请看 Runtime 的 `BuiltPrompt` 分组
        - `history` 其余对话消息（更早的 user、assistant 含工具调用参数、tool 结果）
        - `summary` 以压缩摘要标记开头的消息
        - `tools`   工具 schema（name + description + 参数 JSON）
        - `images`  图片块（每张 `IMAGE_CHARS` 字符折算）

        每条消息的结构开销记入它所在的桶；各桶分别向上取整，合计可能比 `estimate()`
        大几个 token。纯函数，不读也不改快照（不含锚点校正）。
        """
        parts = {key: 0 for key in _PART_KEYS}
        task_index: int | None = None
        for index in range(len(messages) - 1, -1, -1):
            message = messages[index]
            if isinstance(message, UserMessage) and not _is_summary(message):
                task_index = index
                break
        for index, message in enumerate(messages):
            tokens = chars_to_tokens(_message_text(message)) + _MESSAGE_OVERHEAD_TOKENS
            if _is_summary(message):
                parts["summary"] += tokens
            elif message.role in ("system", "developer"):
                parts["rules"] += tokens
            elif index == task_index:
                parts["task"] += tokens
            else:
                parts["history"] += tokens
            parts["images"] += _image_tokens(message)
        for tool in tools:
            parts["tools"] += chars_to_tokens(_tool_text(tool))
        return parts

    def snapshot(self) -> MeterSnapshot:
        return self._snapshot


def _cjk_count(text: str) -> int:
    return sum(1 for ch in text if "\u4e00" <= ch <= "\u9fff")


def chars_to_tokens(text: str) -> int:
    """按全仓统一口径把一段文本折算成 token。

    口径与 `TokenMeter._heuristic` 完全一致：汉字（CJK 1 字/token）与其余字符
    （`CHARS_PER_TOKEN` 字符/token）分桶后向上取整。`TokenMeter`、配置预算换算
    （`platform/configuration/config.py`）与摘要输入夹取（`compact.py`）共用这一
    个口径，避免"字符预算按 2.5 折、token 估算按 1.0 折"的双账（P2-05）。
    """
    if not text:
        return 0
    cjk = _cjk_count(text)
    other = len(text) - cjk
    return math.ceil(cjk / _CJK_CHARS_PER_TOKEN + other / CHARS_PER_TOKEN)


def tokens_to_chars(tokens: int, *, cjk_share: float = 1.0) -> int:
    """把 token 预算折成字符上限（向下取整、偏保守）。

    `cjk_share` 是文本里汉字占比的**保守假设**，默认 1.0（全中文）：汉字 1 token
    只装 1 字，是容量最紧的写法。按默认值折算出的字符预算，在任何中英混合文本上
    实际 token 数都不会超过预算；旧实现按 `CHARS_PER_TOKEN=2.5` 线性折算，全中文
    场景把字符门限放宽约 2.5 倍（P2-05）。
    """
    if tokens <= 0:
        return 0
    share = min(max(cjk_share, 0.0), 1.0)
    chars_per_token = share * _CJK_CHARS_PER_TOKEN + (1.0 - share) * CHARS_PER_TOKEN
    return int(tokens * chars_per_token)


def _message_text(message: Message) -> str:
    """一条消息会进入请求的**文本类**内容（图片单独按张折算）。

    工具调用参数只在流里，不在 `message.text` 里，但对 gateway 是实打实的输入 token。
    不数它，一个"读整个文件"的调用就能让估算差出几千 token。
    """
    if not isinstance(message, AssistantMessage) or not message.tool_calls:
        return message.text
    pieces = [message.text]
    for call in message.tool_calls:
        pieces.append(call.name)
        pieces.append(_json_len(call.arguments))
    return "".join(pieces)


def _tool_text(tool: ToolSchema) -> str:
    return tool.name + tool.description + _json_len(tool.parameters)


def _image_count(message: Message) -> int:
    return sum(1 for block in message.content if isinstance(block, ImageBlock))


def _image_tokens(message: Message) -> int:
    return math.ceil(_image_count(message) * IMAGE_CHARS / CHARS_PER_TOKEN)


def _is_summary(message: Message) -> bool:
    return isinstance(message, UserMessage) and message.text.strip().startswith(_SUMMARY_MARK)


def _json_len(value: object) -> str:
    """把参数对象渲染成与请求里等价的字符串，只用来数字符。`sort_keys` 让结果稳定。"""
    try:
        return json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)
    except (TypeError, ValueError):
        # 参数里塞了不可序列化的东西时不许抛：估算失败不能反过来弄坏调用方。
        return str(value)
