"""P2-3 接线：Runtime 装配语音/翻译/OCR/生成工具，并经 _turn_deps 注入服务。

守的是只有跑组合根才看得见的几件事：
1. `build_voice_tools` / `build_llm_media_tools` / `build_generation_tools` 的工具都在
   Runtime 的工具注册表里；
2. `Runtime.voice` / `Runtime.generation` 真的被装配并注入服务袋——`translate_text`
   经完整 turn 能拿到当前会话模型，`generate_image` 未配置时明确报 CONFIG_INVALID；
3. `Runtime.close()` 能收掉生成服务的后台任务。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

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
from universal_agent.voice.service import VoiceService
from universal_agent.world.generation.service import GenerationKind, GenerationService

P2_3_TOOLS = {
    "text_to_speech",
    "transcribe_audio",
    "translate_text",
    "ocr",
    "generate_image",
    "generate_video",
    "check_gen",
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


async def _runtime(tmp_path: Path, script: list[Any]) -> tuple[Runtime, FakeLlm]:
    fake = FakeLlm(script)
    registry = LlmRegistry()
    registry.register(
        fake,
        name="fake",
        make_default=ModelSelection(
            provider="fake",
            model="media-model",
            capability=ModelCapability(image_input=True),
        ),
    )
    return await Runtime.create(_settings(tmp_path), llm=registry), fake


async def test_runtime_wires_p2_3_tools_and_services(tmp_path: Path) -> None:
    script: list[Any] = [
        tool_stream([("c1", "translate_text", {"text": "你好", "target": "英文"})]),
        text_stream("Hello"),
        text_stream("翻译好了"),
    ]
    runtime, fake = await _runtime(tmp_path, script)
    try:
        assert isinstance(runtime.voice, VoiceService)
        assert isinstance(runtime.generation, GenerationService)
        assert runtime.generation.configured(GenerationKind.IMAGE) is False
        assert P2_3_TOOLS <= set(runtime.tools.names)

        log = await runtime.new_session(title="p2-3-wiring")
        agent = runtime.agent(log)
        agent.send("把「你好」翻译成英文")
        result = await agent.run_turn()

        assert result is not None and result.reason is TurnEndReason.COMPLETED
        assert result.error is None
        assert P2_3_TOOLS <= {schema.name for schema in fake.requests[0].tools}
        results = [event for event in log.events if event.type is SessionEventType.TOOL_RESULT]
        assert len(results) == 1
        assert results[0].tool_result_code() is None
        assert "Hello" in results[0].message().text
        # 翻译请求用的是当前会话模型
        assert fake.requests[1].model == "media-model"
    finally:
        await runtime.close()


async def test_runtime_generation_unconfigured_returns_explicit_error(tmp_path: Path) -> None:
    script: list[Any] = [
        tool_stream([("c1", "generate_image", {"prompt": "一只橘猫"})]),
        text_stream("未配置图像生成"),
    ]
    runtime, _fake = await _runtime(tmp_path, script)
    try:
        log = await runtime.new_session(title="p2-3-unconfigured")
        agent = runtime.agent(log)
        agent.send("帮我生成一张橘猫图片")
        result = await agent.run_turn()

        assert result is not None and result.reason is TurnEndReason.COMPLETED
        results = [event for event in log.events if event.type is SessionEventType.TOOL_RESULT]
        assert len(results) == 1
        assert results[0].tool_result_code() == ErrorCode.CONFIG_INVALID
        text = results[0].message().text
        assert "未配置图像生成" in text
        assert "UA_IMAGE_GEN_BASE_URL" in text
    finally:
        await runtime.close()
