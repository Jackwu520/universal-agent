"""Skill 与 MCP：扩展层的两端（纯指令 / 纯协议）。"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from universal_agent.extensions.mcp import (
    McpError,
    McpStdioClient,
    build_tool_definitions,
    python_server,
)
from universal_agent.extensions.skill import (
    SkillError,
    SkillRegistry,
    SkillSource,
    parse_skill_markdown,
)
from universal_agent.kernel.errors import ErrorCode
from universal_agent.llm.types import ToolCallBlock
from universal_agent.policy.permission import PermissionMode, Policy
from universal_agent.tools.executor import ToolExecutor
from universal_agent.tools.registry import ToolRegistry
from universal_agent.tools.types import ToolContext

SKILL = """---
name: coding
description: 修改代码时的工程约定
when: 代码, 重构, bug
tools: read_file, edit_file
---
# 流程
1. 先读文件。
2. 改完跑测试。
"""


def test_parse_skill() -> None:
    skill = parse_skill_markdown(SKILL)
    assert skill.name == "coding"
    assert skill.when == ("代码", "重构", "bug")
    assert skill.tools == ("read_file", "edit_file")
    assert "先读文件" in skill.instructions


def test_parse_rejects_bad_frontmatter() -> None:
    with pytest.raises(SkillError):
        parse_skill_markdown("no frontmatter here")
    with pytest.raises(SkillError):
        parse_skill_markdown("---\nname: Bad Name\ndescription: x\n---\nbody")
    with pytest.raises(SkillError):
        parse_skill_markdown("---\nname: ok\ndescription: x\n---\n")


def test_registry_loads_directory(tmp_path: Path) -> None:
    folder = tmp_path / "coding"
    folder.mkdir()
    (folder / "SKILL.md").write_text(SKILL, encoding="utf-8")
    registry = SkillRegistry.load_dir(tmp_path)
    assert registry.names == ("coding",)
    assert registry.get("coding") is not None


def test_source_activates_by_keyword_and_explicit(tmp_path: Path) -> None:
    folder = tmp_path / "coding"
    folder.mkdir()
    (folder / "SKILL.md").write_text(SKILL, encoding="utf-8")
    source = SkillSource(SkillRegistry.load_dir(tmp_path))

    source.observe("帮我重构一下这段代码")
    block = source.contribute()
    assert block is not None and "先读文件" in block.body

    source.observe("今天天气怎么样")
    assert source.contribute() is None

    source.observe("/coding 做点什么")
    assert source.active is not None and source.active.name == "coding"


def test_skill_activation_is_exclusive(tmp_path: Path) -> None:
    for name in ("alpha", "beta"):
        folder = tmp_path / name
        folder.mkdir()
        (folder / "SKILL.md").write_text(
            f"---\nname: {name}\ndescription: d\nwhen: 通用\n---\n{name} 的说明",
            encoding="utf-8",
        )
    source = SkillSource(SkillRegistry.load_dir(tmp_path))
    source.observe("通用任务")
    block = source.contribute()
    assert block is not None
    assert "alpha 的说明" in block.body
    assert "beta 的说明" not in block.body


SERVER = Path(__file__).parent / "fixtures" / "mcp_echo_server.py"


@pytest.mark.slow
async def test_mcp_stdio_roundtrip() -> None:
    client = python_server(str(SERVER), name="echo")
    await client.start()
    try:
        tools = await client.list_tools()
        assert {tool.name for tool in tools} == {"echo", "fail"}

        definitions = build_tool_definitions(client, tools, prefix="mcp")
        registry = ToolRegistry()
        registry.extend(definitions)
        executor = ToolExecutor(registry, Policy(mode=PermissionMode.ALLOW))

        ctx = ToolContext(session_id="s", turn=1, step=1)
        ok = await executor.run(
            ToolCallBlock(id="c1", name="mcp_echo", arguments={"text": "hi"}), ctx
        )
        assert ok.outcome.content == "echo:hi"
        assert ok.outcome.is_error is False

        failed = await executor.run(ToolCallBlock(id="c2", name="mcp_fail", arguments={}), ctx)
        assert failed.outcome.is_error is True
        assert failed.outcome.code == ErrorCode.MCP_ERROR
    finally:
        await client.close()


@pytest.mark.slow
async def test_mcp_missing_server_is_attributable() -> None:
    client = McpStdioClient([sys.executable, "-c", "import sys; sys.exit(1)"], name="bad")
    with pytest.raises(McpError):
        await client.start()
    await client.close()


@pytest.mark.slow
async def test_mcp_tool_schema_comes_from_server() -> None:
    client = python_server(str(SERVER), name="echo")
    await client.start()
    try:
        tools = await client.list_tools()
        definitions = build_tool_definitions(client, tools, prefix="mcp")
        schema = next(d for d in definitions if d.name == "mcp_echo").schema()
        assert schema.parameters["properties"]["text"]["type"] == "string"
    finally:
        await client.close()
