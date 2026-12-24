"""`read_image` 在 Agent Loop 里的端到端接线：模型能力 → 工具上下文 → 图片块。

单元测试 `tests/unit/test_media_tools.py` 只验证工具本身的契约；本文件守的是
另外三件只有跑完整 turn 才看得见的事：

1. `ModelSelection.capability.image_input` 真的经 `CallSpec` → `_effective_capability`
   流到 `ToolContext.capability`（不是只在单测里手工塞进去的）；
2. 工具产出的 `ToolOutcome.images` 经 `_image_blocks` 变成 `ToolResultMessage.images`
   里的 `file://` 路径，且落盘的 session 事件里只有路径、没有 base64；
3. 未开启/未声明图片输入时 `read_image` 以 `LLM_NO_IMAGE_INPUT` 失败，不附图片。
"""

from __future__ import annotations

import json
import struct
import zlib
from pathlib import Path
from typing import Any

import pytest

from fakes.fake_llm import FakeLlm, text_stream, tool_stream
from universal_agent.bootstrap.application import Runtime
from universal_agent.config.settings import Settings
from universal_agent.kernel.errors import ErrorCode
from universal_agent.model.registry import (
    LlmRegistry,
    ModelCapability,
    ModelSelection,
)
from universal_agent.model.types import ToolResultMessage
from universal_agent.security.permission import PermissionMode
from universal_agent.session.events import SessionEventType, TurnEndReason


def _png(width: int = 4, height: int = 3) -> bytes:
    """造一张结构完整的最小 PNG：签名 + IHDR + IDAT + IEND。"""

    def chunk(kind: bytes, payload: bytes) -> bytes:
        return (
            struct.pack(">I", len(payload))
            + kind
            + payload
            + struct.pack(">I", zlib.crc32(kind + payload) & 0xFFFFFFFF)
        )

    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(b"\x00" * (width * 3 + 1) * height))
        + chunk(b"IEND", b"")
    )


def _settings(tmp_path: Path) -> Settings:
    data = tmp_path / ".ua"
    return Settings(
        workspace=tmp_path,
        env_file=tmp_path / ".env",
        data_dir=data,
        skills_dir=data / "skills",
        memory_file=data / "memory.jsonl",
        permission=PermissionMode.ALLOW,
    )


async def _runtime(
    tmp_path: Path, script: list[Any], *, image_input: bool | None
) -> tuple[Runtime, FakeLlm]:
    fake = FakeLlm(script)
    registry = LlmRegistry()
    registry.register(
        fake,
        name="fake",
        make_default=ModelSelection(
            provider="fake",
            model="vision-model" if image_input is True else "text-model",
            capability=ModelCapability(image_input=image_input),
        ),
    )
    return await Runtime.create(_settings(tmp_path), llm=registry), fake


async def test_read_image_round_trip_reaches_request_as_image_block(tmp_path: Path) -> None:
    """模型开了图片输入：read_image 成功，图片以 file:// 路径进下一次请求。"""
    pic = tmp_path / "pics" / "shot.png"
    pic.parent.mkdir()
    pic.write_bytes(_png(4, 5))
    script: list[Any] = [
        tool_stream([("c1", "read_image", {"path": "pics/shot.png"})]),
        text_stream("看到了一张 4×5 的图"),
    ]
    runtime, fake = await _runtime(tmp_path, script, image_input=True)
    log = await runtime.new_session(title="media-read")
    agent = runtime.agent(log)
    agent.send("看看 pics/shot.png")
    result = await agent.run_turn()

    assert result is not None and result.reason is TurnEndReason.COMPLETED
    assert result.error is None
    assert "read_image" in {schema.name for schema in fake.requests[0].tools}

    results = [event for event in log.events if event.type is SessionEventType.TOOL_RESULT]
    assert len(results) == 1
    assert results[0].tool_result_code() is None
    dumped = json.dumps(results[0].data, ensure_ascii=False)
    assert "已附上图片" in dumped
    assert "shot.png" in dumped and "base64" not in dumped

    messages = [m for m in fake.requests[1].messages if isinstance(m, ToolResultMessage)]
    assert len(messages) == 1
    assert [type(block).__name__ for block in messages[0].content] == ["TextBlock", "ImageBlock"]
    image = messages[0].images[0]
    assert image.media_type == "image/png"
    assert image.url is not None
    assert image.url.startswith("file://") and image.url.endswith("shot.png")


@pytest.mark.parametrize("image_input", [False, None], ids=["disabled", "unknown"])
async def test_read_image_without_image_input_fails_closed(
    tmp_path: Path, image_input: bool | None
) -> None:
    """未开启/未声明图片输入：工具以 LLM_NO_IMAGE_INPUT 失败，不把图交给模型。"""
    (tmp_path / "shot.png").write_bytes(_png(2, 2))
    script: list[Any] = [
        tool_stream([("c1", "read_image", {"path": "shot.png"})]),
        text_stream("当前模型看不了图片"),
    ]
    runtime, fake = await _runtime(tmp_path, script, image_input=image_input)
    log = await runtime.new_session(title="media-read-disabled")
    agent = runtime.agent(log)
    agent.send("看看 shot.png")
    result = await agent.run_turn()

    assert result is not None and result.reason is TurnEndReason.COMPLETED
    results = [event for event in log.events if event.type is SessionEventType.TOOL_RESULT]
    assert len(results) == 1
    assert results[0].tool_result_code() == ErrorCode.LLM_NO_IMAGE_INPUT
    assert "图片输入" in json.dumps(results[0].data, ensure_ascii=False)

    messages = [m for m in fake.requests[1].messages if isinstance(m, ToolResultMessage)]
    assert len(messages) == 1
    assert messages[0].images == []
    assert [type(block).__name__ for block in messages[0].content] == ["TextBlock"]
