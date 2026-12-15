"""经验的存在性提示：告诉模型"这里有 N 条已确认经验，可以去查"，但**不注入正文**。

## 为什么需要它

经验与记忆走的是两条完全不同的注入路径：

- 规则、偏好每轮全量注入；事实按相关性注入。三者模型都能**直接看见**。
- 经验只在 `experience_search` 被调用时才出现。于是模型必须先想到"我该查一下"，
  而它想不到——验收里 M07 无提示主动复用 0/3，加了暗示才 3/3。这不是描述写得不够
  清楚（描述里已经列了 5 条时机），是**它不知道该有东西可查**。

存在性提示解决的就是这一步：不告诉它内容，只告诉它"有货，且大概关于什么"。剩下的
它自己会做——`experience_search` 的说明已经写得很细。

## 为什么只计数、不注入正文

注入正文等于把经验变成"每轮必现的背景"，代价与风险都很具体：

- 预算：经验正文是几十到几百字一条，全量注入会稳定挤掉事实与偏好；
- 误导：经验有 `applies_to`（工具 / 环境 / 系统 / 路径）。不核对就注入，等于向模型
  保证"这条适用于当前情形"，而它可能只对了一半——`applies_to_gap` 那套"未校验就说
  未校验"的克制，在注入侧根本没有机会表达；
- 审核：candidate 要等用户点头才能用。存在性提示只数 confirmed，正文一旦注入，
  第一个被注入的就是尚未审核的内容。

## 稳定性

提示文本进的是 system 最前面那一段，一旦每轮抖动就会让 provider 的前缀缓存全废。
所以这里所有排序都是确定的：类型按固定枚举顺序，工具按"次数降序、名字升序"。
没有 confirmed 时返回 `None`——**不存在就不要提**，"本工作区有 0 条经验"是纯噪声。
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Sequence

from universal_agent.agent.context.memory.providers.scope import MemoryScope
from universal_agent.agent.context.memory.providers.store import (
    ExperienceType,
    MemoryRecord,
    MemoryStore,
)
from universal_agent.agent.intelligence.prompting.prompt import ContextSource, SourceBlock

# 提示的整体上限。它每轮都进 system，所以按"一句话"来设计：60~120 字是常态，
# 200 是硬顶（再多就该怀疑经验数量算错了）。
HINT_MAX_CHARS = 200

# 类型在提示里的中文名。顺序固定，渲染时按这个顺序数，不按出现顺序——
# 否则同一个集合两次算出来的文本可能不同，system 前缀缓存就白费。
_TYPE_LABELS: tuple[tuple[ExperienceType, str], ...] = (
    ("solution", "解法"),
    ("procedure", "流程"),
    ("pitfall", "坑"),
)

# 最多点几个工具名。三个足够让模型判断"跟我这次要做的事有没有关系"，
# 再多这句话就不像提示而像清单了。
TOOL_LIMIT = 3


class ExperienceHintSource(ContextSource):
    """把"有已确认经验"这件事渲染成 system 的一小节。

    `scope` 与 `MemorySource` 必须拿到**同一个对象**（装配侧负责）：两处各造一个，
    症状是"提示说有 5 条，搜出来 0 条"——因为提示按旧 profile 数，检索按新 profile 过滤。
    """

    name = "experience"

    def __init__(
        self,
        store: MemoryStore,
        *,
        scope: MemoryScope | None = None,
        max_chars: int = HINT_MAX_CHARS,
        tool_limit: int = TOOL_LIMIT,
    ) -> None:
        self._store = store
        self._scope = scope if scope is not None else MemoryScope()
        self._max_chars = max(1, max_chars)
        self._tool_limit = max(0, tool_limit)

    def contribute(self) -> SourceBlock | None:
        # 每轮现算 visible：profile 是每轮覆写的，缓存一次就把身份钉死在第一轮。
        records = self._store.experiences(status="confirmed", scopes=self._scope.visible)
        if not records:
            # 没有 confirmed 就不出现。candidate / rejected 一律不计：前者还没生效，
            # 后者是用户明确否掉的，把它们算进"存在 N 条"会让模型去搜一个搜不到的东西。
            return None
        body = self._render(len(records), records)
        if body is None:
            return None
        return SourceBlock(title="已确认经验", body=body)

    # —— 内部 ——

    def _render(self, count: int, records: Sequence[MemoryRecord]) -> str | None:
        """先试完整的，放不下退回最短的；两档都放不下就整节不出现。

        "整节不出现"而不是"截半句"：半句提示（"本工作区有 5 条已确认实践经验（解"）
        比没有更糟——它占着预算，还可能让模型以为经验类型只有一种。
        """
        full = self._full(count, records, self._top_tools(records))
        if len(full) <= self._max_chars:
            return full
        compact = f"本工作区有 {count} 条已确认实践经验，可用 experience_search 查询。"
        return compact if len(compact) <= self._max_chars else None

    def _full(
        self, count: int, records: Sequence[MemoryRecord], tools: tuple[str, ...]
    ) -> str:
        head = f"本工作区有 {count} 条已确认实践经验"
        kinds = "、".join(self._type_bits(records))
        if kinds:
            head += f"（{kinds}）"
        if tools:
            head += f"，涉及 {'、'.join(tools)}"
        return f"{head}。执行相关任务前可用 experience_search 查一下，别只凭印象动手。"

    def _type_bits(self, records: Sequence[MemoryRecord]) -> list[str]:
        counts = Counter(record.experience.type for record in records if record.experience)
        return [f"{label} {counts[kind]} 条" for kind, label in _TYPE_LABELS if counts.get(kind)]

    def _top_tools(self, records: Sequence[MemoryRecord]) -> tuple[str, ...]:
        """出现次数最多的几个工具名。次数相同按名字升序——排序必须确定，理由见模块头。"""
        counter: Counter[str] = Counter()
        for record in records:
            meta = record.experience
            if meta is None:
                continue
            for tool in meta.applies_to.tools:
                counter[str(tool)] += 1
        ranked = sorted(counter.items(), key=lambda item: (-item[1], item[0]))
        return tuple(name for name, _ in ranked[: self._tool_limit])


__all__ = ["HINT_MAX_CHARS", "TOOL_LIMIT", "ExperienceHintSource"]
