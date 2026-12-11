"""运行时能力开关：手机 / 家居 / MCP 三组工具的整体装卸。

为什么值得单独测：这个开关的直接后果是**模型看不见某些工具**。装错一次的表现是
"模型说它不会操作手机"，或者更糟——两套实现（`mobile_*` 与 `phone_*`）同时在场，
模型随机挑一套，行为不可复现。
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

from fakes.fake_llm import FakeLlm, text_stream
from universal_agent.agent.intelligence.routing.registry import LlmRegistry, ModelSelection
from universal_agent.platform.bootstrap.application import Runtime
from universal_agent.platform.configuration.config import Settings
from universal_agent.security.policy.permission import PermissionMode

_SELECTION = ModelSelection(provider="fake", model="m")


def _settings(tmp_path: Path, **overrides: object) -> Settings:
    data = tmp_path / ".ua"
    base = Settings(
        workspace=tmp_path,
        data_dir=data,
        skills_dir=data / "skills",
        memory_file=data / "memory.jsonl",
        permission=PermissionMode.ALLOW,
        home_world="mock",
        mobile_world="off",
    )
    return base.model_copy(update=overrides)


def _registry() -> LlmRegistry:
    registry = LlmRegistry()
    registry.register(FakeLlm([text_stream("ok")]), name="fake", make_default=_SELECTION)
    return registry


def _names(runtime: Runtime) -> set[str]:
    return set(runtime.tools.names)


def test_worlds_are_listed_with_tool_counts(tmp_path: Path) -> None:
    async def run() -> None:
        runtime = await Runtime.create(_settings(tmp_path, mobile_world="fake"), llm=_registry())
        try:
            status = {item["name"]: item for item in runtime.world_status()}
            assert status["home"]["enabled"] is True
            assert status["home"]["tool_count"] == 7
            # `off`/`fake` 也造定义：否则"点一下开启"就无法实现。
            assert status["mobile"]["enabled"] is True
            assert status["mobile"]["tool_count"] > 0
            assert "mobile_tap" in _names(runtime)
        finally:
            await runtime.close()

    asyncio.run(run())


def test_mobile_without_serial_is_unavailable_not_fatal(tmp_path: Path) -> None:
    """`off` 且没配序列号：这一组标成不可用，而不是让整个 Runtime 起不来。"""

    async def run() -> None:
        runtime = await Runtime.create(_settings(tmp_path), llm=_registry())
        try:
            status = {item["name"]: item for item in runtime.world_status()}
            assert status["mobile"]["available"] is False
            assert status["mobile"]["enabled"] is False
            assert status["mobile"]["tool_count"] == 0
            try:
                runtime.set_world_enabled("mobile", True)
            except ValueError:
                pass
            else:  # pragma: no cover
                raise AssertionError("unavailable world was enabled")
        finally:
            await runtime.close()

    asyncio.run(run())


def test_toggle_mobile_off_and_on(tmp_path: Path) -> None:
    async def run() -> None:
        runtime = await Runtime.create(_settings(tmp_path, mobile_world="fake"), llm=_registry())
        try:
            runtime.set_world_enabled("mobile", False)
            without = len(runtime.tools)
            assert "mobile_tap" not in _names(runtime)

            runtime.set_world_enabled("mobile", True)
            assert "mobile_tap" in _names(runtime)
            assert len(runtime.tools) > without

            runtime.set_world_enabled("mobile", False)
            assert "mobile_tap" not in _names(runtime)
            assert len(runtime.tools) == without
        finally:
            await runtime.close()

    asyncio.run(run())


def test_toggle_is_idempotent(tmp_path: Path) -> None:
    """重复点同一个状态不该抛 `ToolNameError`——前端连点两下是常事。"""

    async def run() -> None:
        runtime = await Runtime.create(_settings(tmp_path, mobile_world="fake"), llm=_registry())
        try:
            once = runtime.set_world_enabled("mobile", True)
            twice = runtime.set_world_enabled("mobile", True)
            assert once == twice
            assert "mobile_tap" in _names(runtime)
        finally:
            await runtime.close()

    asyncio.run(run())


def test_unknown_world_is_rejected(tmp_path: Path) -> None:
    async def run() -> None:
        runtime = await Runtime.create(_settings(tmp_path), llm=_registry())
        try:
            try:
                runtime.set_world_enabled("nope", False)
            except KeyError:
                pass
            else:  # pragma: no cover
                raise AssertionError("unknown world was accepted")
        finally:
            await runtime.close()

    asyncio.run(run())


def test_choice_survives_restart(tmp_path: Path) -> None:
    """`worlds.json` 记住用户的选择，且优先于 `.env` 的默认值。"""

    async def run() -> None:
        runtime = await Runtime.create(_settings(tmp_path, mobile_world="fake"), llm=_registry())
        try:
            runtime.set_world_enabled("mobile", False)
        finally:
            await runtime.close()

        saved = json.loads((tmp_path / ".ua" / "worlds.json").read_text(encoding="utf-8"))
        assert saved["mobile"] is False

        # `.env` 里仍是 `off`，但用户点过开启——应当以用户为准。
        again = await Runtime.create(_settings(tmp_path, mobile_world="fake"), llm=_registry())
        try:
            status = {item["name"]: item for item in again.world_status()}
            assert status["mobile"]["enabled"] is False
            assert "mobile_tap" not in _names(again)
        finally:
            await again.close()

    asyncio.run(run())


def test_broken_world_state_falls_back_to_defaults(tmp_path: Path) -> None:
    """坏掉的偏好文件退回默认值，不该让程序起不来。"""
    data = tmp_path / ".ua"
    data.mkdir(parents=True, exist_ok=True)
    (data / "worlds.json").write_text("{not json", encoding="utf-8")

    async def run() -> None:
        runtime = await Runtime.create(_settings(tmp_path), llm=_registry())
        try:
            status = {item["name"]: item for item in runtime.world_status()}
            assert status["home"]["enabled"] is True
            assert status["mobile"]["enabled"] is False
        finally:
            await runtime.close()

    asyncio.run(run())


def test_web_group_is_toggleable(tmp_path: Path) -> None:
    """web 工具跟其它世界一样进能力面板，关掉后从注册表消失。"""

    async def run() -> None:
        runtime = await Runtime.create(_settings(tmp_path, mobile_world="fake"), llm=_registry())
        try:
            status = {item["name"]: item for item in runtime.world_status()}
            assert status["web"]["enabled"] is True
            assert status["web"]["tool_count"] == 1
            assert "web_fetch" in _names(runtime)

            runtime.set_world_enabled("web", False)
            assert "web_fetch" not in _names(runtime)

            runtime.set_world_enabled("web", True)
            assert "web_fetch" in _names(runtime)
        finally:
            await runtime.close()

    asyncio.run(run())


def test_no_web_provider_means_no_web_tool(tmp_path: Path) -> None:
    """`UA_WEB_PROVIDER=off`：fail-closed，模型看不到 web 工具。"""

    async def run() -> None:
        runtime = await Runtime.create(
            _settings(tmp_path, mobile_world="fake", web_provider="off"), llm=_registry()
        )
        try:
            assert "web_fetch" not in _names(runtime)
            assert "web" not in {item["name"] for item in runtime.world_status()}
        finally:
            await runtime.close()

    asyncio.run(run())

