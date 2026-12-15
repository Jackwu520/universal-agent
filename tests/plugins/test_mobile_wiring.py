"""Mobile World 的装配测试：配置解析、Runtime 装配、以及一次真实的 Agent 回合。

这里要证明的是"拆卸式装配"对手机同样成立：

1. 不配 `UA_MOBILE_WORLD` → 一个 `mobile_*` 工具都不存在（默认 off，不是 fake）；
2. `UA_MOBILE_WORLD=adb` 但没配 serial → **启动就失败**，而不是悄悄不装工具；
3. 配了 serial 但手机没插 → **启动成功**（手机是可选配件，不该拦住 Agent 起来），
   首次调用才报 UNREACHABLE；
4. Agent 能自己调 `mobile_observe` 回答"手机现在是什么屏幕"——不需要任何专用 Agent Loop。

第 4 条用的是 `FakeMobileStore`，所以它是**离线测试**，不能当成真机验收。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from fakes.fake_llm import FakeLlm, text_stream, tool_stream
from universal_agent.agent.context.session.events import SessionEventType, TurnEndReason
from universal_agent.agent.intelligence.contracts.types import ToolCallBlock, ToolResultMessage
from universal_agent.agent.intelligence.routing.registry import LlmRegistry, ModelSelection
from universal_agent.agent.kernel.exceptions.errors import ConfigError, ErrorCode
from universal_agent.extensions.capabilities.contracts.types import ActionStatus
from universal_agent.extensions.worlds.mobile.resources.model import MobileSnapshot
from universal_agent.platform.bootstrap.application import Runtime
from universal_agent.platform.configuration.config import Settings
from universal_agent.security.policy.permission import PermissionMode


def _settings(tmp_path: Path, **overrides: object) -> Settings:
    data = tmp_path / ".ua"
    base = Settings(
        workspace=tmp_path,
        data_dir=data,
        skills_dir=data / "skills",
        memory_file=data / "memory.jsonl",
        permission=PermissionMode.ALLOW,
    )
    return base.model_copy(update=overrides)


_SELECTION = ModelSelection(provider="fake", model="m")


def _registry(tmp_path: Path) -> LlmRegistry:
    registry = LlmRegistry()
    registry.register(FakeLlm([text_stream("ok")]), name="fake", make_default=_SELECTION)
    return registry


def test_mobile_world_defaults_to_off(tmp_path: Path) -> None:
    settings = Settings.load(workspace=tmp_path, env={}, dotenv=False)
    # 默认必须是 off：假手机被误当真机时，模型会笃定地描述一个不存在的屏幕。
    assert settings.mobile_world == "off"
    assert settings.mobile_serial == ""
    assert settings.attachments_dir == settings.data_dir / "attachments"


def test_mobile_env_is_parsed(tmp_path: Path) -> None:
    settings = Settings.load(
        workspace=tmp_path,
        env={
            "UA_MOBILE_WORLD": "adb",
            "UA_MOBILE_SERIAL": " 192.168.1.23:5555 ",
            "UA_MOBILE_ADB_PATH": "E:/platform-tools/adb.exe",
            "UA_MOBILE_TIMEOUT": "4.5",
        },
        dotenv=False,
    )
    assert settings.mobile_world == "adb"
    assert settings.mobile_serial == "192.168.1.23:5555"
    assert settings.mobile_adb_path == "E:/platform-tools/adb.exe"
    assert settings.mobile_adb_timeout_s == 4.5


def test_llm_images_switch_is_parsed(tmp_path: Path) -> None:
    """主模型直接看截图的开关。默认关：它让每次观察多一次截屏、多约 100KB 上下文。"""
    assert Settings.load(workspace=tmp_path, env={}, dotenv=False).llm_images is False
    for raw in ("1", "true", "YES"):
        settings = Settings.load(workspace=tmp_path, env={"UA_LLM_IMAGES": raw}, dotenv=False)
        assert settings.llm_images is True, raw
    settings = Settings.load(workspace=tmp_path, env={"UA_LLM_IMAGES": "0"}, dotenv=False)
    assert settings.llm_images is False


@pytest.mark.parametrize(
    ("llm_images", "expected", "absent"),
    [
        (True, "一律用节点编号或文字", "attach_image=true"),
        (False, "attach_image=true", "一律用节点编号或文字"),
    ],
)
async def test_llm_images_switch_reaches_the_mobile_tools(
    tmp_path: Path, llm_images: bool, expected: str, absent: str
) -> None:
    """描述随开关变：开关打开后不该再叫模型"自己加 attach_image"。"""
    settings = _settings(
        tmp_path,
        mobile_world="adb",
        mobile_serial="R5CT30TEST",
        mobile_adb_path=str(tmp_path / "missing-adb"),
        llm_images=llm_images,
    )
    runtime = await Runtime.create(settings, llm=_registry(tmp_path))
    try:
        description = runtime.tools.require("mobile_observe").schema().description
        assert expected in description
        assert absent not in description
    finally:
        await runtime.close()


@pytest.mark.parametrize(("llm_images", "pictures"), [(True, 1), (False, 0)])
async def test_observe_picture_reaches_the_model_request_only_when_the_switch_is_on(
    tmp_path: Path, llm_images: bool, pictures: int
) -> None:
    """配置 → 装配 → 工具 → 请求：模型没传 attach_image 时，带不带图只由开关决定。"""
    pytest.importorskip("PIL", reason="附图需要 Pillow 压缩截图")
    fake = FakeLlm(
        [
            tool_stream([("c1", "mobile_observe", {})]),
            text_stream("桌面上有「设置」「相册」。"),
        ]
    )
    registry = LlmRegistry()
    registry.register(fake, name="fake", make_default=_SELECTION)

    runtime = await Runtime.create(
        _settings(tmp_path, mobile_world="fake", llm_images=llm_images), llm=registry
    )
    try:
        log = await runtime.new_session(title="mobile view")
        agent = runtime.agent(log, permission=PermissionMode.ALLOW)
        agent.send("我手机现在是什么屏幕？")
        result = await agent.run_turn()

        assert result is not None
        assert result.reason is TurnEndReason.COMPLETED
        results = [
            message
            for message in fake.requests[1].messages
            if isinstance(message, ToolResultMessage)
        ]
        assert len(results) == 1
        images = results[0].images
        assert len(images) == pictures
        assert all(
            image.media_type == "image/jpeg" and (image.url or "").startswith("file://")
            for image in images
        ), "历史里只存路径：编码发生在发请求那一刻"
    finally:
        await runtime.close()


def test_invalid_mobile_world_fails_fast(tmp_path: Path) -> None:
    """写错成 `android` 却得到"一切正常、只是没有手机工具"，比启动失败难查得多。"""
    with pytest.raises(ConfigError) as exc:
        Settings.load(workspace=tmp_path, env={"UA_MOBILE_WORLD": "android"}, dotenv=False)
    assert "UA_MOBILE_WORLD" in str(exc.value)


async def test_off_mode_registers_no_mobile_tools(tmp_path: Path) -> None:
    runtime = await Runtime.create(_settings(tmp_path, mobile_world="off"), llm=_registry(tmp_path))
    try:
        names = runtime.tools.names
        assert not [name for name in names if name.startswith("mobile_")]
    finally:
        await runtime.close()


async def test_fake_mode_registers_mobile_tools(tmp_path: Path) -> None:
    runtime = await Runtime.create(
        _settings(tmp_path, mobile_world="fake"), llm=_registry(tmp_path)
    )
    try:
        mobile = [name for name in runtime.tools.names if name.startswith("mobile_")]
        assert sorted(mobile) == [
            "mobile_batch",
            "mobile_clear_text",
            "mobile_current_app",
            "mobile_device_info",
            "mobile_input_text",
            "mobile_launch_app",
            "mobile_list_apps",
            "mobile_list_devices",
            "mobile_observe",
            "mobile_open",
            "mobile_press_key",
            "mobile_screenshot",
            "mobile_scroll_to",
            "mobile_set_text",
            "mobile_set_wheel",
            "mobile_swipe",
            "mobile_swipe_page",
            "mobile_tap",
            "mobile_wait",
        ]
        # 工具描述必须自曝"这是模拟设备"。
        schema = runtime.tools.require("mobile_observe").schema()
        assert "模拟设备" in schema.description
    finally:
        await runtime.close()


async def test_adb_mode_without_serial_refuses_to_start(tmp_path: Path) -> None:
    with pytest.raises(ConfigError) as exc:
        await Runtime.create(
            _settings(tmp_path, mobile_world="adb", mobile_serial=""), llm=_registry(tmp_path)
        )
    assert "UA_MOBILE_SERIAL" in str(exc.value)


async def test_adb_mode_starts_even_when_phone_is_unplugged(tmp_path: Path) -> None:
    """手机没插不该让整个 Agent 起不来——首次调用才报 UNREACHABLE。"""
    settings = _settings(
        tmp_path,
        mobile_world="adb",
        mobile_serial="R5CT30TEST",
        mobile_adb_path=str(tmp_path / "missing-adb"),
    )
    runtime = await Runtime.create(settings, llm=_registry(tmp_path))
    try:
        assert "mobile_observe" in runtime.tools.names
        agent = runtime.agent(await runtime.new_session(title="unplugged"))
        outcome = await agent._executor.run(  # type: ignore[attr-defined]
            ToolCallBlock(id="c1", name="mobile_observe", arguments={}),
            _ctx(),
        )
        assert outcome.outcome.is_error is True
        assert outcome.outcome.action is not None
        assert outcome.outcome.action.status is ActionStatus.FAILED
        assert outcome.outcome.code == str(ErrorCode.TOOL_FAILED)
    finally:
        await runtime.close()


async def test_agent_answers_what_is_on_screen(tmp_path: Path) -> None:
    """验收 10 的离线版：Agent 自己调 mobile_observe，再根据返回内容回答。"""
    fake = FakeLlm(
        [
            tool_stream([("c1", "mobile_observe", {})]),
            text_stream(
                "手机现在停在设置页，屏幕上有「搜索设置」「网络和互联网」「WLAN」「电池」。"
            ),
        ]
    )
    registry = LlmRegistry()
    registry.register(fake, name="fake", make_default=_SELECTION)

    runtime = await Runtime.create(_settings(tmp_path, mobile_world="fake"), llm=registry)
    try:
        log = await runtime.new_session(title="mobile m0")
        agent = runtime.agent(log, permission=PermissionMode.ALLOW)
        agent.send("我手机现在是什么屏幕？")
        result = await agent.run_turn()

        assert result is not None
        assert result.reason is TurnEndReason.COMPLETED
        values = [
            event.tool_result_value()
            for event in log.events
            if event.type is SessionEventType.TOOL_RESULT
        ]
        assert values and values[0], "Agent 没有调用 mobile_observe"
        snapshot = MobileSnapshot.model_validate(values[0])
        assert snapshot.foreground is not None
        assert snapshot.foreground.package == "com.fake.launcher"
        assert any(node.text == "设置" for node in snapshot.nodes)
        # 只读工具不该触发审批。
        assert not [e for e in log.events if e.type is SessionEventType.APPROVAL_ASKED]
    finally:
        await runtime.close()


def _ctx():
    from universal_agent.extensions.capabilities.contracts.types import ToolContext

    return ToolContext(session_id="s", turn=1, step=1)


async def test_readonly_mode_blocks_write_tools(tmp_path: Path) -> None:
    """只读档必须拦住写操作——这是写操作标 WRITE 的唯一理由，必须真验一次。"""
    settings = _settings(tmp_path, mobile_world="fake", permission=PermissionMode.READONLY)
    runtime = await Runtime.create(settings, llm=_registry(tmp_path))
    try:
        log = await runtime.new_session(title="readonly")
        agent = runtime.agent(log, permission=PermissionMode.READONLY)
        outcome = await agent._executor.run(  # type: ignore[attr-defined]
            ToolCallBlock(id="c1", name="mobile_tap", arguments={"x": 10, "y": 10}),
            _ctx(),
        )
        assert outcome.outcome.is_error is True
        assert outcome.outcome.code == str(ErrorCode.TOOL_DENIED)
    finally:
        await runtime.close()


async def test_readonly_mode_still_allows_observe(tmp_path: Path) -> None:
    settings = _settings(tmp_path, mobile_world="fake", permission=PermissionMode.READONLY)
    runtime = await Runtime.create(settings, llm=_registry(tmp_path))
    try:
        log = await runtime.new_session(title="readonly-read")
        agent = runtime.agent(log, permission=PermissionMode.READONLY)
        outcome = await agent._executor.run(  # type: ignore[attr-defined]
            ToolCallBlock(id="c1", name="mobile_observe", arguments={}),
            _ctx(),
        )
        assert outcome.outcome.is_error is False
    finally:
        await runtime.close()
