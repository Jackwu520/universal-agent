"""P2-5 接线：Runtime 装配桌面控制服务、注册桌面世界并经 _turn_deps 注入。

不触碰真实操作系统：只调用静态动作目录 `query_app_action`，以及把平台替成
非 Windows 后验证 `app_control` 的明确不可用错误；真实 Win32 调用只由
`test_desktop_tools.py` 的假后端覆盖。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from fakes.fake_llm import FakeLlm, text_stream, tool_stream
from universal_agent.agent.loop import Agent
from universal_agent.bootstrap.application import Runtime
from universal_agent.config.settings import Settings
from universal_agent.kernel.errors import ErrorCode
from universal_agent.model.registry import (
    LlmRegistry,
    ModelCapability,
    ModelSelection,
)
from universal_agent.security.permission import DangerLevel, PermissionMode
from universal_agent.session.events import SessionEventType, TurnEndReason
from universal_agent.world.desktop.controller import DesktopControl, DesktopController

DESKTOP_TOOLS = {"app_control", "query_app_action", "windows_control_mode"}


def _settings(tmp_path: Path) -> Settings:
    data = tmp_path / ".ua"
    return Settings(
        workspace=tmp_path,
        env_file=tmp_path / ".env",
        data_dir=data,
        skills_dir=data / "skills",
        memory_file=data / "memory.jsonl",
        permission=PermissionMode.ALLOW,
        task_driver=False,
        # 关掉工具发现，让工具 schema 直接进请求（脚本化模型只看名字）
        tool_discovery_threshold=100_000,
    )


async def _runtime(tmp_path: Path, script: list[Any]) -> tuple[Runtime, FakeLlm]:
    fake = FakeLlm(script)
    registry = LlmRegistry()
    registry.register(
        fake,
        name="fake",
        make_default=ModelSelection(
            provider="fake",
            model="desktop-test-model",
            capability=ModelCapability(image_input=True),
        ),
    )
    return await Runtime.create(_settings(tmp_path), llm=registry), fake


async def test_runtime_registers_desktop_world_and_service(tmp_path: Path) -> None:
    runtime, _fake = await _runtime(tmp_path, [])
    try:
        assert isinstance(runtime.desktop_control, DesktopControl)
        assert DESKTOP_TOOLS <= set(runtime.tools.names)
        status = {item["name"]: item for item in runtime.world_status()}
        assert status["desktop"]["enabled"] is True
        assert status["desktop"]["available"] is True
        assert status["desktop"]["tool_count"] == 3
        assert "桌面控制" in status["desktop"]["detail"]

        # 控制模式入口：enter 为 DESTRUCTIVE 且每次强制确认；只读动作按元数据为 READ。
        mode = runtime.tools.require("windows_control_mode")
        assert mode.always_confirm is True
        assert mode.danger_when is not None
        assert mode.danger_when({"action": "enter"}) is DangerLevel.DESTRUCTIVE
        assert mode.danger_when({"action": "status"}) is DangerLevel.READ
        control_tool = runtime.tools.require("app_control")
        assert control_tool.danger_when is not None
        assert control_tool.danger_when({"action": "click"}) is DangerLevel.EXEC
        assert control_tool.danger_when({"action": "list_windows"}) is DangerLevel.READ

        # 能力目录归类：桌面工具的 world/category 命中「设备与外部服务」域。
        for name in DESKTOP_TOOLS:
            assert Agent._domain_of(name, "desktop", "desktop") == "设备与外部服务"
    finally:
        await runtime.close()


async def test_runtime_turn_injects_desktop_service(tmp_path: Path) -> None:
    script: list[Any] = [
        tool_stream([("c1", "query_app_action", {"query": "点击", "group": "input"})]),
        text_stream("查询到点击动作"),
    ]
    runtime, fake = await _runtime(tmp_path, script)
    try:
        log = await runtime.new_session(title="p2-5-wiring")
        agent = runtime.agent(log)
        agent.send("桌面上怎么点击？")
        result = await agent.run_turn()

        assert result is not None and result.reason is TurnEndReason.COMPLETED
        assert result.error is None
        assert DESKTOP_TOOLS <= {schema.name for schema in fake.requests[0].tools}
        results = [event for event in log.events if event.type is SessionEventType.TOOL_RESULT]
        assert len(results) == 1
        assert results[0].tool_result_code() is None
        text = results[0].message().text
        assert "click" in text
        assert "需进入控制模式" in text
    finally:
        await runtime.close()


async def test_runtime_turn_maps_desktop_unavailable_code(tmp_path: Path) -> None:
    script: list[Any] = [
        tool_stream([("c1", "app_control", {"action": "list_windows"})]),
        text_stream("桌面不可用"),
    ]
    runtime, _fake = await _runtime(tmp_path, script)
    try:
        # 把平台固定成非 Windows，验证走完整链路时返回明确的不可用错误码。
        runtime.desktop_control = DesktopControl(controller=DesktopController(platform="linux"))
        log = await runtime.new_session(title="p2-5-unavailable")
        agent = runtime.agent(log)
        agent.send("列出桌面窗口")
        result = await agent.run_turn()

        assert result is not None and result.reason is TurnEndReason.COMPLETED
        results = [event for event in log.events if event.type is SessionEventType.TOOL_RESULT]
        assert len(results) == 1
        assert results[0].tool_result_code() == ErrorCode.CONFIG_INVALID
        assert "仅在 Windows 上可用" in results[0].message().text
    finally:
        await runtime.close()
