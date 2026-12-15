"""内联图表：服务端契约、工具输出、UI 通道、模型上下文隔离。"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from fakes.fake_llm import FakeLlm, text_stream
from universal_agent.agent.intelligence.contracts.types import (
    TextBlock,
    ToolResultMessage,
    WidgetBlock,
)
from universal_agent.agent.intelligence.providers.openai_compat import to_openai_messages
from universal_agent.agent.intelligence.routing.registry import LlmRegistry, ModelSelection
from universal_agent.extensions.capabilities.contracts.types import ToolContext
from universal_agent.extensions.capabilities.tools.definitions.visual import (
    WidgetError,
    build_visual_tools,
    svg_doc,
    validate,
)
from universal_agent.extensions.capabilities.tools.definitions.visual.charts import (
    BarArgs,
    FlowArgs,
    LineArgs,
)
from universal_agent.platform.bootstrap.application import Runtime
from universal_agent.platform.configuration.config import Settings
from universal_agent.security.policy.permission import PermissionMode

_CTX = ToolContext(session_id="visual-test", turn=1, step=1)
_SELECTION = ModelSelection(provider="fake", model="m")


@pytest.mark.parametrize(
    "markup",
    [
        '<svg viewBox="0 0 680 100"><script>alert(1)</script></svg>',
        '<svg viewBox="0 0 680 100"><foreignObject>hi</foreignObject></svg>',
        '<svg viewBox="0 0 680 100"><rect onclick="x()" /></svg>',
        '<svg viewBox="0 0 680 100"><rect fill="#ff0000" /></svg>',
        '<svg viewBox="0 0 680 100"><a href="javascript:alert(1)">x</a></svg>',
        '<svg viewBox="0 0 680 100"><rect style="fill:url(#x)" /></svg>',
        "<svg><rect /></svg>",
        '<div viewBox="0 0 680 100"></div>',
    ],
)
def test_validator_rejects_unsafe_markup(markup: str) -> None:
    with pytest.raises(WidgetError):
        validate(markup)


def test_validator_accepts_generated_markup() -> None:
    svg = svg_doc(
        title="标题 <b>安全</b>", height=100, body='<rect x="1" y="1" width="2" height="2" />'
    )
    assert "&lt;b&gt;" in svg
    assert validate(svg) == svg


def test_three_tools_emit_valid_widgets() -> None:
    async def run() -> None:
        tools = {tool.name: tool for tool in build_visual_tools()}
        cases = [
            (
                "chart_bar",
                BarArgs(
                    title="调用量",
                    items=[{"label": "周一", "value": 3}, {"label": "周二", "value": 7}],
                    unit="次",
                ),
            ),
            (
                "chart_line",
                LineArgs(
                    title="趋势",
                    labels=["一", "二", "三"],
                    series=[{"name": "A", "values": [3, 7, 5]}],
                ),
            ),
            ("diagram_flow", FlowArgs(title="流程", steps=["抓取", "提取", "渲染"])),
        ]
        for name, args in cases:
            outcome = await tools[name].handler(_CTX, args)
            assert outcome.is_error is False
            assert len(outcome.widgets) == 1
            widget = outcome.widgets[0]
            assert widget.format == "svg"
            assert widget.markup.startswith("<svg")
            assert 'viewBox="0 0 680' in widget.markup
            assert validate(widget.markup)
            assert widget.markup not in outcome.content  # 模型侧文字里没有 markup

    asyncio.run(run())


def test_empty_data_is_a_clear_error() -> None:
    async def run() -> None:
        tool = build_visual_tools()[0]
        outcome = await tool.handler(_CTX, BarArgs(title="空", items=[]))
        assert outcome.is_error is True
        assert outcome.widgets == []

    asyncio.run(run())


def test_widget_stays_out_of_model_messages() -> None:
    """核心隔离：图只给人看，发给 provider 的 messages 里不能出现 markup。"""
    markup = svg_doc(title="秘密标记", height=100, body="<rect />")
    message = ToolResultMessage(
        tool_call_id="c1",
        content=[TextBlock(text="已生成图表"), WidgetBlock(title="秘密标记", markup=markup)],
    )
    assert message.widgets and message.widgets[0].markup == markup
    assert "秘密标记" not in message.text

    converted = to_openai_messages([message])
    blob = json.dumps(converted, ensure_ascii=False)
    assert "viewBox" not in blob
    assert "已生成图表" in blob


def test_widget_survives_event_serialization() -> None:
    markup = svg_doc(title="T", height=100, body="<rect />")
    message = ToolResultMessage(
        tool_call_id="c1", content=[TextBlock(text="ok"), WidgetBlock(markup=markup)]
    )
    payload = json.loads(message.model_dump_json())
    blocks = payload["content"]
    assert any(block.get("type") == "widget" and block.get("markup") == markup for block in blocks)


def _settings(tmp_path: Path, **overrides: object) -> Settings:
    data = tmp_path / ".ua"
    base = Settings(
        workspace=tmp_path,
        data_dir=data,
        skills_dir=data / "skills",
        memory_file=data / "memory.jsonl",
        permission=PermissionMode.ALLOW,
        mobile_world="off",
        home_world="off",
    )
    return base.model_copy(update=overrides)


def test_visual_group_is_registered_and_toggleable(tmp_path: Path) -> None:
    async def run() -> None:
        registry = LlmRegistry()
        registry.register(FakeLlm([text_stream("ok")]), name="fake", make_default=_SELECTION)
        runtime = await Runtime.create(_settings(tmp_path), llm=registry)
        try:
            status = {item["name"]: item for item in runtime.world_status()}
            assert status["visual"]["enabled"] is True
            assert status["visual"]["tool_count"] == 3
            assert "chart_bar" in runtime.tools.names

            runtime.set_world_enabled("visual", False)
            assert "chart_bar" not in runtime.tools.names
        finally:
            await runtime.close()

    asyncio.run(run())
