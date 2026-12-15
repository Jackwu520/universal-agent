"""结构化数据 → SVG 图表工具。

模型只提供数据，不提供 markup。这样三件事同时成立：风格统一、无 XSS、
模型上下文里不出现几千字符的 SVG。生成后的 markup 一定过 `contract.validate()`。

三种图：柱状图（分类对比）、折线图（趋势）、流程图（步骤）。
不做饼图：占比用表格更准，饼图在文字界面里几乎读不出来。
"""

from __future__ import annotations

import html
from typing import Any

from pydantic import BaseModel, Field

from universal_agent.agent.intelligence.contracts.types import WidgetBlock
from universal_agent.agent.kernel.exceptions.errors import ErrorCode
from universal_agent.extensions.capabilities.contracts.types import (
    ToolContext,
    ToolDefinition,
    ToolOutcome,
)
from universal_agent.extensions.capabilities.tools.definitions.visual.contract import (
    COLORS,
    SERIES,
    VIEWBOX_WIDTH,
    WidgetError,
    svg_doc,
)
from universal_agent.security.policy.permission import DangerLevel


def _esc(value: object) -> str:
    return html.escape(str(value), quote=True)


def _tool_outcome(title: str, markup: str, summary: str) -> ToolOutcome:
    return ToolOutcome(
        content=summary,
        value={"title": title, "kind": "chart", "rendered": True},
        widgets=[WidgetBlock(title=title, format="svg", markup=markup)],
    )


def _error(message: str) -> ToolOutcome:
    return ToolOutcome(content=message, is_error=True, code=ErrorCode.TOOL_INVALID_ARGUMENTS.value)


class BarItem(BaseModel):
    label: str
    value: float


class BarArgs(BaseModel):
    title: str = Field(description="图表标题")
    items: list[BarItem] = Field(description="分类与数值，最多 12 项")
    unit: str = Field(default="", description="数值单位，如 次 / 元，可留空")


class SeriesArgs(BaseModel):
    name: str
    values: list[float]


class LineArgs(BaseModel):
    title: str = Field(description="图表标题")
    labels: list[str] = Field(description="横轴标签，如日期")
    series: list[SeriesArgs] = Field(description="每条线的名字与数值")


class FlowArgs(BaseModel):
    title: str = Field(description="图表标题")
    steps: list[str] = Field(description="步骤文字，按顺序，最多 8 步")


def _bar_markup(args: BarArgs) -> str:
    items = args.items[:12]
    if not items:
        raise WidgetError("至少给一项数据")
    top = max(abs(item.value) for item in items) or 1.0
    row_h = 36
    height = 46 + row_h * len(items)
    rows: list[str] = []
    for index, item in enumerate(items):
        y = 40 + index * row_h
        width = max(2.0, 420 * abs(item.value) / top)
        label = _esc(item.label)[:22]
        rows.append(
            f'<text x="40" y="{y + 14}" font-size="12" fill="{COLORS["text"]}">{label}</text>'
            f'<rect x="170" y="{y + 3}" width="420" height="14" rx="4" '
            f'fill="{COLORS["surface"]}"/>'
            f'<rect x="170" y="{y + 3}" width="{width:.1f}" height="14" rx="4" '
            f'fill="{SERIES[0]}"/>'
            f'<text x="608" y="{y + 14}" font-size="12" fill="{COLORS["muted"]}" '
            f'text-anchor="end">{_esc(item.value):s}{_esc(args.unit)}</text>'
        )
    return svg_doc(title=args.title, height=height, body="".join(rows))


def _line_markup(args: LineArgs) -> str:
    if not args.labels or not args.series:
        raise WidgetError("折线图需要 labels 与 series")
    height = 250
    left, right, top, bottom = 60, VIEWBOX_WIDTH - 40, 40, 210
    all_values = [v for series in args.series for v in series.values[: len(args.labels)]]
    if not all_values:
        raise WidgetError("series 里没有数值")
    low, high = min(all_values), max(all_values)
    span = high - low or 1.0
    count = len(args.labels)

    def px(i: int) -> float:
        return left + (right - left) * (i / max(1, count - 1))

    def py(value: float) -> float:
        return bottom - (bottom - top) * (value - low) / span

    parts = [
        f'<line x1="{left}" y1="{bottom}" x2="{right}" y2="{bottom}" '
        f'stroke="{COLORS["border"]}" stroke-width="1" fill="none"/>',
        f'<text x="{left}" y="{top - 12}" font-size="12" fill="{COLORS["muted"]}">'
        f"{_esc(high):s}</text>",
        f'<text x="{left}" y="{bottom + 14}" font-size="12" fill="{COLORS["muted"]}">'
        f"{_esc(low):s}</text>",
    ]
    for i, label in enumerate(args.labels):
        parts.append(
            f'<text x="{px(i):.1f}" y="{bottom + 14}" font-size="11" '
            f'fill="{COLORS["muted"]}" text-anchor="middle">{_esc(label)[:8]}</text>'
        )
    for s_index, series in enumerate(args.series):
        points = " ".join(f"{px(i):.1f},{py(v):.1f}" for i, v in enumerate(series.values[:count]))
        color = SERIES[s_index % len(SERIES)]
        parts.append(
            f'<polyline points="{points}" fill="none" stroke="{color}" '
            f'stroke-width="2" stroke-linejoin="round"/>'
        )
        parts.append(
            f'<text x="{right - s_index * 90}" y="{top - 12}" font-size="11" '
            f'fill="{color}" text-anchor="end">{_esc(series.name)[:10]}</text>'
        )
    return svg_doc(title=args.title, height=height, body="".join(parts))


def _flow_markup(args: FlowArgs) -> str:
    steps = args.steps[:8]
    if not steps:
        raise WidgetError("至少给一个步骤")
    row_h = 62
    height = 34 + row_h * len(steps)
    parts: list[str] = []
    for index, step in enumerate(steps):
        y = 24 + index * row_h
        parts.append(
            f'<rect x="60" y="{y}" width="560" height="40" rx="8" '
            f'fill="{COLORS["surface"]}" stroke="{COLORS["border"]}" stroke-width="0.5"/>'
            f'<text x="80" y="{y + 25}" font-size="13" fill="{COLORS["text"]}">'
            f"{index + 1}. {_esc(step)[:42]}</text>"
        )
        if index < len(steps) - 1:
            parts.append(
                f'<path d="M340 {y + 40} L340 {y + row_h - 4}" fill="none" '
                f'stroke="{COLORS["accent"]}" stroke-width="1.5"/>'
            )
    return svg_doc(title=args.title, height=height, body="".join(parts))


def build_visual_tools() -> list[ToolDefinition]:
    async def bar(context: ToolContext, args: BarArgs) -> ToolOutcome:
        try:
            markup = _bar_markup(args)
        except WidgetError as exc:
            return _error(str(exc))
        return _tool_outcome(
            args.title, markup, f"已生成柱状图（{len(args.items)} 项），用户可见。"
        )

    async def line(context: ToolContext, args: LineArgs) -> ToolOutcome:
        try:
            markup = _line_markup(args)
        except WidgetError as exc:
            return _error(str(exc))
        return _tool_outcome(
            args.title, markup, f"已生成折线图（{len(args.series)} 条线），用户可见。"
        )

    async def flow(context: ToolContext, args: FlowArgs) -> ToolOutcome:
        try:
            markup = _flow_markup(args)
        except WidgetError as exc:
            return _error(str(exc))
        return _tool_outcome(
            args.title, markup, f"已生成流程图（{len(args.steps)} 步），用户可见。"
        )

    # 显式标 `dict[str, Any]`：裸 `dict(...)` 会被推成 `dict[str, object]`，
    # 三个 `**common` 就各报 7 条 arg-type。共用这段配置是为了让三张图的危险级
    # 与 source 写在一处——分开写时"只改一张图"的差异没人看得见。
    common: dict[str, Any] = dict(
        danger=DangerLevel.READ,
        source="visual",
        concurrency_safe=True,
        spillable=False,
    )
    return [
        ToolDefinition(
            name="chart_bar",
            description="把分类数据画成柱状图。只传 title/items/unit，不需要写 SVG；图会直接显示在对话里。",
            args_model=BarArgs,
            handler=bar,
            **common,
        ),
        ToolDefinition(
            name="chart_line",
            description="把带标签的序列画成折线图，用于趋势。只传 labels/series，不需要写 SVG；图会直接显示在对话里。",
            args_model=LineArgs,
            handler=line,
            **common,
        ),
        ToolDefinition(
            name="diagram_flow",
            description="把步骤画成纵向流程图。只传按顺序的 steps，不需要写 SVG；图会直接显示在对话里。",
            args_model=FlowArgs,
            handler=flow,
            **common,
        ),
    ]
