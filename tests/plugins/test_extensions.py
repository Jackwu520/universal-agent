"""Skill 与 MCP：扩展层的两端（纯指令 / 纯协议）。"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import pytest
from pydantic import ValidationError

from universal_agent.kernel.errors import ErrorCode
from universal_agent.mcp.client import (
    DEFAULT_NOTE,
    McpError,
    McpServerSpec,
    McpStdioClient,
    McpToolInfo,
    build_tool_definitions,
    load_mcp_server,
    python_server,
)
from universal_agent.model.types import ToolCallBlock
from universal_agent.security.permission import (
    DangerLevel,
    PermissionMode,
    Policy,
)
from universal_agent.skill.skill import (
    SkillError,
    SkillRegistry,
    SkillSource,
    parse_skill_markdown,
)
from universal_agent.tool.executor import ToolExecutor
from universal_agent.tool.registry import ToolRegistry
from universal_agent.tool.types import (
    ToolContext,
    ToolImage,
)
from universal_agent.world.mobile.resources.attachments import AttachmentStore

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

    # L0：默认只有有界目录，不把正文塞进 system prompt。
    block = source.contribute()
    assert block is not None
    assert "coding" in block.body
    assert "先读文件" not in block.body

    # `when` 关键词不再自动激活正文（TASK-02：模型自行发现与加载）。
    source.observe("帮我重构一下这段代码")
    assert source.active is None
    assert "先读文件" not in source.contribute().body

    # 显式 `/name` 才激活 L1。
    source.observe("/coding 做点什么")
    assert source.active is not None and source.active.name == "coding"
    assert "先读文件" in source.contribute().body


def test_skill_activation_is_exclusive(tmp_path: Path) -> None:
    """TASK-02：同一任务可并行使用多个技能，两者正文都注入，互不覆盖。"""
    for name in ("alpha", "beta"):
        folder = tmp_path / name
        folder.mkdir()
        (folder / "SKILL.md").write_text(
            f"---\nname: {name}\ndescription: d\nwhen: 通用\n---\n{name} 的说明",
            encoding="utf-8",
        )
    source = SkillSource(SkillRegistry.load_dir(tmp_path))
    source.activate("alpha")
    source.activate("beta")
    block = source.contribute()
    assert block is not None
    assert "alpha 的说明" in block.body
    assert "beta 的说明" in block.body


SERVER = Path(__file__).parents[1] / "fixtures" / "mcp_echo_server.py"


@pytest.mark.slow
async def test_mcp_stdio_roundtrip() -> None:
    client = python_server(str(SERVER), name="echo")
    await client.start()
    try:
        tools = await client.list_tools()
        assert {tool.name for tool in tools} == {"echo", "fail", "picture", "mixed", "slow"}

        definitions = build_tool_definitions(client, tools, prefix="mcp")
        registry = ToolRegistry()
        registry.extend(definitions)
        executor = ToolExecutor(
            registry,
            Policy(mode=PermissionMode.ALLOW),
            allow_external_tools=True,
        )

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


# —— 图片：MCP 允许 content 里放图，客户端必须真的把它交出去 ——


def _image_sink(store: AttachmentStore):
    def sink(data: bytes, media_type: str) -> ToolImage:
        ref = store.save_image(data, media_type)
        return ToolImage(path=str(store.absolute(ref)), media_type="image/jpeg")

    return sink


@pytest.mark.slow
async def test_mcp_image_block_becomes_a_real_attachment(tmp_path: Path) -> None:
    """图片块不能变成一句"image content omitted"。

    这是整条 MCP 适配里最容易写错、也最难发现的一条：客户端只捞 `type=="text"`
    的话，`get_screenshot` 会"成功"返回一段 `[图片 1：…]` 的说明，模型据此
    自信地描述一个它没看过的界面。
    """
    store = AttachmentStore(tmp_path / "attachments")
    client = python_server(str(SERVER), name="echo")
    await client.start()
    try:
        tools = await client.list_tools()
        definitions = build_tool_definitions(
            client, tools, prefix="mcp", image_sink=_image_sink(store)
        )
        registry = ToolRegistry()
        registry.extend(definitions)
        executor = ToolExecutor(
            registry,
            Policy(mode=PermissionMode.ALLOW),
            allow_external_tools=True,
        )
        ctx = ToolContext(session_id="s", turn=1, step=1)

        result = await executor.run(ToolCallBlock(id="c1", name="mcp_picture", arguments={}), ctx)
        assert result.outcome.is_error is False
        assert len(result.outcome.images) == 1
        path = Path(result.outcome.images[0].path)
        assert path.is_absolute(), "附图必须是绝对路径：下游适配器不知道工作区在哪"
        assert await asyncio.to_thread(lambda: path.exists() and path.stat().st_size > 0)
        assert "图片 1" in result.outcome.content
    finally:
        await client.close()


@pytest.mark.slow
async def test_mcp_mixed_content_keeps_every_block(tmp_path: Path) -> None:
    store = AttachmentStore(tmp_path / "attachments")
    client = python_server(str(SERVER), name="echo")
    await client.start()
    try:
        tools = await client.list_tools()
        definitions = build_tool_definitions(
            client, tools, prefix="mcp", image_sink=_image_sink(store)
        )
        registry = ToolRegistry()
        registry.extend(definitions)
        executor = ToolExecutor(
            registry,
            Policy(mode=PermissionMode.ALLOW),
            allow_external_tools=True,
        )
        ctx = ToolContext(session_id="s", turn=1, step=1)

        result = await executor.run(ToolCallBlock(id="c1", name="mcp_mixed", arguments={}), ctx)
        content = result.outcome.content
        assert "截图已生成" in content, "文本块丢了"
        assert "图片 1" in content, "图片块没有留下可核对的痕迹"
        assert "R" in content, "resource 块里的文本被丢了"
        assert len(result.outcome.images) == 1
    finally:
        await client.close()


@pytest.mark.slow
async def test_mcp_image_without_sink_is_loud_not_silent() -> None:
    """没配落盘通道时，结果里必须说明"图看不见"，不能假装一切正常。"""
    client = python_server(str(SERVER), name="echo")
    await client.start()
    try:
        tools = await client.list_tools()
        definitions = build_tool_definitions(client, tools, prefix="mcp")
        registry = ToolRegistry()
        registry.extend(definitions)
        executor = ToolExecutor(
            registry,
            Policy(mode=PermissionMode.ALLOW),
            allow_external_tools=True,
        )
        ctx = ToolContext(session_id="s", turn=1, step=1)

        result = await executor.run(ToolCallBlock(id="c1", name="mcp_picture", arguments={}), ctx)
        assert result.outcome.images == []
        assert "无法展示" in result.outcome.content
    finally:
        await client.close()


# —— 分页 / 超时 / 命名 / 描述 ——


@pytest.mark.slow
async def test_mcp_tools_list_follows_next_cursor() -> None:
    client = python_server(str(SERVER), "--paginate", name="echo")
    await client.start()
    try:
        tools = await client.list_tools()
        assert {tool.name for tool in tools} == {"echo", "fail", "picture", "mixed", "slow"}
    finally:
        await client.close()


@pytest.mark.slow
async def test_mcp_call_timeout_is_attributable() -> None:
    """超时必须报 `McpTimeout`（带 method），而不是被执行器一刀切成"工具超时"。"""
    client = python_server(str(SERVER), name="echo")
    await client.start()
    try:
        tools = await client.list_tools()
        definitions = build_tool_definitions(client, tools, prefix="mcp", timeout_s=0.2)
        registry = ToolRegistry()
        registry.extend(definitions)
        executor = ToolExecutor(
            registry,
            Policy(mode=PermissionMode.ALLOW),
            allow_external_tools=True,
        )
        ctx = ToolContext(session_id="s", turn=1, step=1)

        result = await executor.run(ToolCallBlock(id="c1", name="mcp_slow", arguments={}), ctx)
        assert result.outcome.is_error is True
        assert result.outcome.code == ErrorCode.MCP_TIMEOUT
        assert "tools/call" in result.outcome.content
    finally:
        await client.close()


def test_mcp_names_are_not_double_prefixed() -> None:
    """server 的工具已经带了 prefix 时不要再叠一层。"""
    client = McpStdioClient([sys.executable, "-c", "pass"], name="phone")
    definitions = build_tool_definitions(
        client,
        [
            McpToolInfo(name="phone_tap", description="", input_schema={}),
            McpToolInfo(name="get_screenshot", description="", input_schema={}),
        ],
        prefix="phone",
    )
    assert [d.name for d in definitions] == ["phone_tap", "phone_get_screenshot"]


def test_mcp_description_warns_that_success_is_unverified() -> None:
    """描述里必须写明"成功不等于生效"：MCP 没有效果断言的位置。"""
    client = McpStdioClient([sys.executable, "-c", "pass"], name="phone")
    info = McpToolInfo(name="tap", description="tap by text", input_schema={})
    definition = build_tool_definitions(client, [info])[0]
    assert definition.description.startswith("tap by text")
    assert "不代表副作用生效" in definition.description
    # 不编造动作状态：编一个 SUCCEEDED 等于把"我不知道"包装成"我确认了"。
    assert definition.danger is DangerLevel.EXEC
    assert definition.source == "mcp:phone"

    silent = build_tool_definitions(client, [info], note="")[0]
    assert silent.description == "tap by text"


def test_mcp_note_is_short_because_it_repeats_per_tool() -> None:
    """这句提醒每个工具都带一份。14 个工具 × 90 字 = 每轮白付 1200 token。

    第一版写了 90 字，实测一个 14 工具的 server 固定吃掉约 1200 token。
    这里钉住长度上限，防止将来"顺手把话说完整"。
    """
    assert len(DEFAULT_NOTE) <= 45, DEFAULT_NOTE


def test_mcp_env_does_not_leak_secrets_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    """默认不继承父进程环境：否则第三方 server 能读到你的全部密钥。"""
    monkeypatch.setenv("OPENAI_API_KEY", "sk-secret")
    monkeypatch.setenv("UA_HA_TOKEN", "ha-token")
    monkeypatch.setenv("SOME_PATH_LIKE", "/x")
    client = McpStdioClient([sys.executable, "-c", "pass"], name="x")
    assert "OPENAI_API_KEY" not in client._env
    assert "UA_HA_TOKEN" not in client._env
    # 白名单内的照常继承，否则普通进程跑不起来。
    assert "PATH" in client._env


def test_mcp_env_inherit_is_opt_in(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("UA_HA_TOKEN", "ha-token")
    client = McpStdioClient([sys.executable, "-c", "pass"], name="x", inherit_env=True)
    assert client._env["UA_HA_TOKEN"] == "ha-token"


def test_mcp_spec_accepts_comment_field() -> None:
    """`"_comment"` 必须能被接受：StrictModel 禁未知字段，而加注释是人的本能。"""
    spec = McpServerSpec(
        name="x",
        command=["a"],
        _comment="这条是给三个月后的我看的",
    )
    assert spec.comment == "这条是给三个月后的我看的"
    # 真拼错的字段仍然要炸，别把宽容变成纵容。
    with pytest.raises(ValidationError):
        McpServerSpec(name="x", command=["a"], comamnd="typo")


@pytest.mark.slow
async def test_load_mcp_server_honours_include_and_exclude() -> None:
    """环境依赖重的工具要能被挡掉：注册一个必然失败的工具，模型就会编造成功。"""
    spec = McpServerSpec(
        name="echo",
        command=[sys.executable, str(SERVER)],
        prefix="t",
        include=["echo", "fail", "mixed"],
        exclude=["fail"],
    )
    client, definitions = await load_mcp_server(spec)
    try:
        assert [d.name for d in definitions] == ["t_echo", "t_mixed"]
    finally:
        await client.close()


@pytest.mark.slow
async def test_mcp_client_can_restart_after_close() -> None:
    """`close()` 之后 `start()` 必须能重新拉起：否则一切"重连"都是假的。"""
    client = python_server(str(SERVER), name="echo")
    await client.start()
    await client.close()
    await client.start()
    try:
        assert {tool.name for tool in await client.list_tools()} >= {"echo"}
    finally:
        await client.close()


def test_mcp_env_can_extend_the_parent_path(monkeypatch: pytest.MonkeyPatch) -> None:
    """`env` 里要能引用父进程的 `${PATH}`。

    没有这一条，"把 platform-tools 加进 PATH"这种最常见的需求就只能改客户端代码——
    而 adb 恰恰不在系统 PATH 上（这个仓库用的是项目内自带的 adb）。
    """
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    client = McpStdioClient(
        [sys.executable, "-c", "pass"],
        name="phone",
        env={"PATH": "/opt/platform-tools:${PATH}", "EMPTY": "${NO_SUCH_VAR}-x"},
    )
    assert client._env["PATH"] == "/opt/platform-tools:/usr/bin:/bin"
    # 引用不存在的变量换成空串，而不是留下字面量 `${...}` 让子进程去猜。
    assert client._env["EMPTY"] == "-x"


def test_mcp_description_override_replaces_body_keeps_note() -> None:
    """description_overrides 只替换上游描述正文，安全 note 后缀必须保留。"""
    client = McpStdioClient([sys.executable, "-c", "pass"], name="serena")
    info = McpToolInfo(
        name="find_symbol",
        description="A very long upstream description with examples and repeated return-value prose. "
        * 10,
        input_schema={"type": "object", "properties": {"q": {"type": "string"}}, "required": ["q"]},
    )
    short = "按名称路径模式查找代码符号，返回符号及位置。"
    definition = build_tool_definitions(
        client,
        [info],
        prefix="serena",
        note="安全边界：只做只读查询。",
        description_overrides={"find_symbol": short},
    )[0]
    assert definition.description.startswith(short)
    assert "upstream description" not in definition.description
    assert "安全边界" in definition.description
    # 参数 schema 不受影响
    assert definition.schema().parameters["properties"]["q"]["type"] == "string"
    assert definition.schema().parameters["required"] == ["q"]


def test_mcp_description_override_unknown_tool_is_noop() -> None:
    """override 里没有的工具名保持上游描述，不影响其它工具。"""
    client = McpStdioClient([sys.executable, "-c", "pass"], name="serena")
    info = McpToolInfo(name="get_config", description="upstream text", input_schema={})
    definition = build_tool_definitions(
        client, [info], note="", description_overrides={"other_tool": "x"}
    )[0]
    assert definition.description == "upstream text"
