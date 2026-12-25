"""P2-4 接线：Runtime 按 Playwright 可用性注册浏览器世界，并经 _turn_deps 注入服务。

真实 Playwright 浏览器内核可能未安装（本机/CI），这里用 monkeypatch 控制
`playwright_available`，拒绝真实启动浏览器；只验证组合根装配、世界状态与
完整 turn 里的服务注入和错误映射。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

import universal_agent.bootstrap.application as application_module
from fakes.fake_llm import FakeLlm, text_stream, tool_stream
from universal_agent.bootstrap.application import Runtime
from universal_agent.config.settings import Settings
from universal_agent.kernel.errors import ErrorCode
from universal_agent.model.registry import (
    LlmRegistry,
    ModelCapability,
    ModelSelection,
)
from universal_agent.security.permission import PermissionMode
from universal_agent.session.events import SessionEventType, TurnEndReason
from universal_agent.world.browser.runtime import BrowserError, BrowserRuntime, PageInfo

BROWSER_TOOLS = {
    "browser_navigate",
    "browser_back",
    "browser_forward",
    "browser_reload",
    "browser_snapshot",
    "browser_batch",
    "browser_screenshot",
    "browser_click",
    "browser_type",
    "browser_press_key",
    "browser_wait",
    "browser_scroll",
    "browser_hover",
    "browser_select",
    "browser_evaluate",
    "browser_resize",
    "browser_close",
    "hidden_browser_read",
}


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


async def _runtime(
    tmp_path: Path,
    script: list[Any],
    monkeypatch: pytest.MonkeyPatch,
    *,
    available: bool,
) -> tuple[Runtime, FakeLlm]:
    monkeypatch.setattr(application_module, "playwright_available", lambda: available)
    fake = FakeLlm(script)
    registry = LlmRegistry()
    registry.register(
        fake,
        name="fake",
        make_default=ModelSelection(
            provider="fake",
            model="browser-test-model",
            capability=ModelCapability(image_input=True),
        ),
    )
    return await Runtime.create(_settings(tmp_path), llm=registry), fake


class _FakeNavigateBrowser(BrowserRuntime):
    def __init__(self) -> None:
        super().__init__()
        self.calls: list[tuple[str, str, str]] = []

    async def navigate(self, session_id: str, url: str, *, mode: str = "tab") -> PageInfo:
        self.calls.append((session_id, url, mode))
        return PageInfo(url=url, title="示例页面", status=200, mode=mode)


class _FailingBrowser(BrowserRuntime):
    async def navigate(self, session_id: str, url: str, *, mode: str = "tab") -> PageInfo:
        del session_id, url, mode
        raise BrowserError("浏览器启动失败：缺少 chromium", code=ErrorCode.CONFIG_INVALID)


async def test_runtime_registers_browser_world_when_playwright_available(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runtime, _fake = await _runtime(tmp_path, [], monkeypatch, available=True)
    try:
        assert isinstance(runtime.browser, BrowserRuntime)
        assert BROWSER_TOOLS <= set(runtime.tools.names)
        status = {item["name"]: item for item in runtime.world_status()}
        assert status["browser"]["available"] is True
        assert status["browser"]["enabled"] is True
        assert status["browser"]["tool_count"] == 18
        assert "Playwright" in status["browser"]["detail"]
    finally:
        await runtime.close()


async def test_runtime_marks_browser_unavailable_without_playwright(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runtime, _fake = await _runtime(tmp_path, [], monkeypatch, available=False)
    try:
        assert runtime.browser is None
        assert BROWSER_TOOLS.isdisjoint(set(runtime.tools.names))
        status = {item["name"]: item for item in runtime.world_status()}
        assert status["browser"]["available"] is False
        assert status["browser"]["enabled"] is False
        assert status["browser"]["tool_count"] == 0
        detail = status["browser"]["detail"]
        assert "pip install playwright" in detail
        assert "playwright install chromium" in detail
        with pytest.raises(ValueError, match="不可用"):
            runtime.set_world_enabled("browser", True)
    finally:
        await runtime.close()


async def test_runtime_turn_injects_browser_service(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    script: list[Any] = [
        tool_stream([("c1", "browser_navigate", {"url": "https://example.com/page"})]),
        text_stream("打开好了"),
    ]
    runtime, fake = await _runtime(tmp_path, script, monkeypatch, available=True)
    try:
        browser = _FakeNavigateBrowser()
        runtime.browser = browser
        log = await runtime.new_session(title="p2-4-wiring")
        agent = runtime.agent(log)
        agent.send("打开 example.com 的页面")
        result = await agent.run_turn()

        assert result is not None and result.reason is TurnEndReason.COMPLETED
        assert result.error is None
        assert BROWSER_TOOLS <= {schema.name for schema in fake.requests[0].tools}
        results = [event for event in log.events if event.type is SessionEventType.TOOL_RESULT]
        assert len(results) == 1
        assert results[0].tool_result_code() is None
        text = results[0].message().text
        assert "untrusted_observation" in text
        assert "网址：https://example.com/page" in text
        assert "标题：示例页面" in text
        assert len(browser.calls) == 1
        assert browser.calls[0][1:] == ("https://example.com/page", "tab")
    finally:
        await runtime.close()


async def test_runtime_turn_maps_browser_error_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    script: list[Any] = [
        tool_stream([("c1", "browser_navigate", {"url": "https://example.com/"})]),
        text_stream("浏览器不可用"),
    ]
    runtime, _fake = await _runtime(tmp_path, script, monkeypatch, available=True)
    try:
        runtime.browser = _FailingBrowser()
        log = await runtime.new_session(title="p2-4-error")
        agent = runtime.agent(log)
        agent.send("打开 example.com")
        result = await agent.run_turn()

        assert result is not None and result.reason is TurnEndReason.COMPLETED
        results = [event for event in log.events if event.type is SessionEventType.TOOL_RESULT]
        assert len(results) == 1
        assert results[0].tool_result_code() == ErrorCode.CONFIG_INVALID
        assert "缺少 chromium" in results[0].message().text
    finally:
        await runtime.close()
