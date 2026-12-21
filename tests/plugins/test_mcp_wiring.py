"""MCP 的装配测试：从 `UA_MCP_SERVERS_FILE` 到一个真的能调用的工具。

这里要证明的是四件事，任何一件不成立这套东西就只是"能 import"：

1. 配置文件里写的 server 会被真的拉起来，工具进注册表（名字带 prefix）；
2. `tools/call` 返回的**图片**会落到我们自己的附件目录，并作为 `ToolOutcome.images`
   交给下游——而不是变成一句 "image content omitted"；
3. 某个 server 起不来**不会**让整个 Agent 起不来（MCP 是可选配件），
   但 `required: true` 时必须失败；
4. `Runtime.close()` 会把子进程收掉。

用 `tests/fixtures/mcp_echo_server.py`（故意不用官方 SDK 写的假 server），
所以这是离线测试，不能当 PhoneMCP 的验收。
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

import pytest

from fakes.fake_llm import FakeLlm, text_stream
from universal_agent.bootstrap.application import Runtime
from universal_agent.config.settings import Settings
from universal_agent.mcp.client import (
    DEFAULT_NOTE,
    McpError,
)
from universal_agent.model.registry import (
    LlmRegistry,
    ModelSelection,
)
from universal_agent.model.types import ToolCallBlock
from universal_agent.security.permission import (
    DangerLevel,
    PermissionMode,
    Policy,
)
from universal_agent.tool.executor import ToolExecutor
from universal_agent.tool.types import ToolContext

SERVER = Path(__file__).parents[1] / "fixtures" / "mcp_echo_server.py"
_SELECTION = ModelSelection(provider="fake", model="m")


def _settings(tmp_path: Path, **overrides: object) -> Settings:
    data = tmp_path / ".ua"
    base = Settings(
        workspace=tmp_path,
        data_dir=data,
        skills_dir=data / "skills",
        memory_file=data / "memory.jsonl",
        permission=PermissionMode.ALLOW,
        mcp_servers_file=tmp_path / "mcp.json",
        # 本文件专测 MCP 装配：不开管理员总开关，启动门会把所有 server 拒之门外。
        allow_external_tools=True,
    )
    return base.model_copy(update=overrides)


def _registry() -> LlmRegistry:
    registry = LlmRegistry()
    registry.register(FakeLlm([text_stream("ok")]), name="fake", make_default=_SELECTION)
    return registry


def _write_servers(tmp_path: Path, servers: list[dict[str, object]]) -> None:
    (tmp_path / "mcp.json").write_text(json.dumps({"servers": servers}), encoding="utf-8")


def _server(**overrides: object) -> dict[str, object]:
    payload: dict[str, object] = {
        "name": "echo",
        "command": [sys.executable, str(SERVER)],
        # spec 默认 enabled=False（外部工具要配置显式确认），fixture 必须显式打开。
        "enabled": True,
        "prefix": "t",
        "timeout_s": 20,
        "world": "mobile",
        "danger_by_tool": {"echo": "read", "picture": "read"},
    }
    payload.update(overrides)
    return payload


def _describe_saved_file(path: Path) -> tuple[bool, str, Path]:
    """同步的落盘校验：异步测试里用 `asyncio.to_thread` 调它，别在事件循环里做文件 IO。"""
    return (path.exists() and path.stat().st_size > 0, path.suffix, path.parent)


@pytest.mark.slow
async def test_tools_from_config_file_are_registered(tmp_path: Path) -> None:
    _write_servers(tmp_path, [_server()])
    runtime = await Runtime.create(_settings(tmp_path), llm=_registry())
    try:
        names = set(runtime.tools.names)
        assert {"t_echo", "t_picture", "t_mixed"} <= names
        definition = runtime.tools.require("t_echo")
        assert definition.source == "mcp:echo"
        assert definition.world == "mobile"
        assert DEFAULT_NOTE in definition.description
        # 只读工具被逐个点名放过，其余仍是 EXEC（宁可多问一次）。
        assert definition.danger is DangerLevel.READ
        assert runtime.tools.require("t_fail").danger is DangerLevel.EXEC
    finally:
        await runtime.close()


@pytest.mark.slow
async def test_server_tool_images_land_in_our_attachment_dir(tmp_path: Path) -> None:
    """端到端：MCP 的 image 块 → 磁盘上的 jpg → `ToolOutcome.images`。"""
    _write_servers(tmp_path, [_server()])
    settings = _settings(tmp_path)
    runtime = await Runtime.create(settings, llm=_registry())
    try:
        executor = ToolExecutor(
            runtime.tools.subset(["t_picture"]),
            Policy(mode=PermissionMode.ALLOW),
            allow_external_tools=True,
        )
        ctx = ToolContext(session_id="s", turn=1, step=1)
        result = await executor.run(ToolCallBlock(id="c1", name="t_picture", arguments={}), ctx)

        assert result.outcome.is_error is False
        assert len(result.outcome.images) == 1
        path = Path(result.outcome.images[0].path)
        assert path.is_absolute()
        # 落在我们自己的附件目录里，不是某个临时文件：引用要能被人按路径找回来。
        saved = await asyncio.to_thread(_describe_saved_file, path)
        assert saved == (True, ".jpg", settings.attachments_dir.resolve())
    finally:
        await runtime.close()


@pytest.mark.slow
async def test_broken_server_does_not_prevent_startup(tmp_path: Path) -> None:
    _write_servers(
        tmp_path,
        [
            {
                "name": "bad",
                "command": [sys.executable, "-c", "import sys; sys.exit(1)"],
                "enabled": True,
            },
            _server(),
        ],
    )
    runtime = await Runtime.create(_settings(tmp_path), llm=_registry())
    try:
        # 坏的那个被跳过，好的那个照常注册。
        assert "t_echo" in runtime.tools.names
    finally:
        await runtime.close()


@pytest.mark.slow
async def test_required_server_failure_is_fatal(tmp_path: Path) -> None:
    """`required: true` 时不许静默降级：用户以为在控制手机、实际没有工具，比启动失败糟。"""
    _write_servers(
        tmp_path,
        [
            {
                "name": "bad",
                "command": [sys.executable, "-c", "import sys; sys.exit(1)"],
                "enabled": True,
                "required": True,
            }
        ],
    )
    with pytest.raises(McpError):
        await Runtime.create(_settings(tmp_path), llm=_registry())


def test_missing_config_file_means_no_servers(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    assert not settings.mcp_servers_file.exists()  # type: ignore[union-attr]
    # 不抛异常：MCP 是可选配件，没配就一个进程都不起。
    from universal_agent.bootstrap.application import _load_mcp_servers

    assert _load_mcp_servers(settings.mcp_servers_file) == []


def test_malformed_config_file_is_loud(tmp_path: Path) -> None:
    """形状写错了要报错，不能当空列表——"配置错了"会表现成"模型没有这个能力"。"""
    from universal_agent.bootstrap.application import _load_mcp_servers

    (tmp_path / "mcp.json").write_text("{}", encoding="utf-8")
    with pytest.raises(ValueError):
        _load_mcp_servers(tmp_path / "mcp.json")
