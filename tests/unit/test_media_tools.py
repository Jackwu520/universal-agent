"""`read_image` 与模型图片输入能力（`ModelCapability.image_input`）的契约测试。

守四件事：
1. 正常路径：合法图片 → `ToolOutcome.images`（只存绝对路径，不存字节）+ 元数据；
2. 格式/大小/路径校验：按文件头识别、越界拒绝、超限/空文件/伪装图片明确失败；
3. 模型能力：`image_input` 未开启或未知时 fail-closed（`LLM_NO_IMAGE_INPUT`），
   且能力判定发生在读文件之前；
4. 装配：`UA_LLM_IMAGES` / 模型档案 `images` / `UA_MEDIA_MAX_IMAGE_BYTES` 真的
   流到能力声明、默认工具与 `read_image` 上限。
"""

from __future__ import annotations

import asyncio
import struct
import zlib
from pathlib import Path

import pytest

from universal_agent.bootstrap.default_tools import build_default_tools
from universal_agent.config.settings import Settings
from universal_agent.kernel.errors import ConfigError, ErrorCode
from universal_agent.model.catalog import ModelProfile
from universal_agent.model.registry import (
    LlmRegistry,
    ModelCapability,
    _capability_from_profile,
)
from universal_agent.security.permission import DangerLevel
from universal_agent.tool.definitions.media import (
    DEFAULT_MAX_IMAGE_BYTES,
    ReadImageArgs,
    build_media_tools,
)
from universal_agent.tool.execution.local import (
    ExecError,
    LocalExecution,
    Workspace,
)
from universal_agent.tool.types import ToolContext

_LLM_ENV = {
    "UA_LLM_BASE_URL": "https://gateway.test/v1",
    "UA_LLM_API_KEY": "sk-test",
    "UA_LLM_MODEL": "vision-model",
}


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


def _media_tools(tmp_path: Path, **kwargs: int) -> dict[str, object]:
    execution = LocalExecution(Workspace(tmp_path))
    return {tool.name: tool for tool in build_media_tools(execution, **kwargs)}


def _ctx(capability: ModelCapability | None) -> ToolContext:
    return ToolContext(session_id="s_media", turn=1, step=1, capability=capability)


def _vision_ctx() -> ToolContext:
    return _ctx(ModelCapability(image_input=True))


def test_read_image_returns_tool_image_for_vision_model(tmp_path: Path) -> None:
    pic = tmp_path / "pics" / "shot.png"
    pic.parent.mkdir()
    pic.write_bytes(_png(4, 5))
    tool = _media_tools(tmp_path)["read_image"]

    outcome = asyncio.run(
        tool.handler(_vision_ctx(), ReadImageArgs(path="pics/shot.png"))  # type: ignore[attr-defined]
    )

    assert outcome.is_error is False
    assert outcome.code is None
    assert len(outcome.images) == 1
    image = outcome.images[0]
    assert image.media_type == "image/png"
    assert image.path == str(pic.resolve())
    assert "PNG 图片" in image.caption and "4×5" in image.caption
    assert "已附上图片" in outcome.content
    assert isinstance(outcome.value, dict)
    assert outcome.value["path"] == "pics/shot.png"
    assert outcome.value["width"] == 4 and outcome.value["height"] == 5
    assert outcome.value["media_type"] == "image/png"
    assert outcome.value["bytes"] == len(pic.read_bytes())


def test_magic_bytes_beat_extension(tmp_path: Path) -> None:
    """PNG 字节改名 .txt 仍按 PNG 交给模型；后缀不参与格式判定。"""
    pic = tmp_path / "shot.txt"
    pic.write_bytes(_png(2, 3))
    tool = _media_tools(tmp_path)["read_image"]

    outcome = asyncio.run(
        tool.handler(_vision_ctx(), ReadImageArgs(path="shot.txt"))  # type: ignore[attr-defined]
    )

    assert outcome.is_error is False
    assert outcome.images and outcome.images[0].media_type == "image/png"
    assert isinstance(outcome.value, dict)
    assert outcome.value["width"] == 2 and outcome.value["height"] == 3


def test_gif_mime_and_dimensions(tmp_path: Path) -> None:
    (tmp_path / "a.gif").write_bytes(b"GIF89a" + struct.pack("<HH", 3, 7) + b"\x00" * 16)
    tool = _media_tools(tmp_path)["read_image"]

    outcome = asyncio.run(
        tool.handler(_vision_ctx(), ReadImageArgs(path="a.gif"))  # type: ignore[attr-defined]
    )

    assert outcome.is_error is False
    assert outcome.images[0].media_type == "image/gif"
    assert isinstance(outcome.value, dict)
    assert outcome.value["width"] == 3 and outcome.value["height"] == 7


def test_text_renamed_to_png_is_rejected(tmp_path: Path) -> None:
    """后缀是 .png 但文件内容是文本：按文件头判定，不给模型附一张假图。"""
    (tmp_path / "fake.png").write_text("这不是图片，只是改了后缀的文本。", encoding="utf-8")
    tool = _media_tools(tmp_path)["read_image"]

    outcome = asyncio.run(
        tool.handler(_vision_ctx(), ReadImageArgs(path="fake.png"))  # type: ignore[attr-defined]
    )

    assert outcome.is_error is True
    assert outcome.code == str(ErrorCode.MEDIA_UNSUPPORTED)
    assert outcome.images == []
    assert "不是 read_image 可读取的图片" in outcome.content


@pytest.mark.parametrize(
    "capability",
    [None, ModelCapability(), ModelCapability(image_input=False)],
    ids=["no-capability", "unknown", "disabled"],
)
def test_read_image_fails_closed_without_image_input(
    tmp_path: Path, capability: ModelCapability | None
) -> None:
    """未声明/未开启图片输入都不能执行；且先判能力再碰文件（缺失文件也不报 EXEC）。"""
    tool = _media_tools(tmp_path)["read_image"]

    outcome = asyncio.run(
        tool.handler(_ctx(capability), ReadImageArgs(path="missing.png"))  # type: ignore[attr-defined]
    )

    assert outcome.is_error is True
    assert outcome.code == str(ErrorCode.LLM_NO_IMAGE_INPUT)
    assert outcome.images == []
    assert "UA_LLM_IMAGES" in outcome.content


def test_path_escape_is_rejected(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    outside = tmp_path / "outside.png"
    outside.write_bytes(_png())
    tool = _media_tools(workspace)["read_image"]

    with pytest.raises(ExecError) as exc:
        asyncio.run(
            tool.handler(_vision_ctx(), ReadImageArgs(path=str(outside)))  # type: ignore[attr-defined]
        )

    assert exc.value.code is ErrorCode.EXEC_PATH_ESCAPE


def test_missing_file_reports_exec_failed(tmp_path: Path) -> None:
    tool = _media_tools(tmp_path)["read_image"]

    with pytest.raises(ExecError) as exc:
        asyncio.run(
            tool.handler(_vision_ctx(), ReadImageArgs(path="nope.png"))  # type: ignore[attr-defined]
        )

    assert exc.value.code is ErrorCode.EXEC_FAILED
    assert "image not found" in exc.value.message


def test_empty_file_is_media_unsupported(tmp_path: Path) -> None:
    (tmp_path / "empty.png").write_bytes(b"")
    tool = _media_tools(tmp_path)["read_image"]

    outcome = asyncio.run(
        tool.handler(_vision_ctx(), ReadImageArgs(path="empty.png"))  # type: ignore[attr-defined]
    )

    assert outcome.is_error is True
    assert outcome.code == str(ErrorCode.MEDIA_UNSUPPORTED)
    assert "空文件" in outcome.content


def test_oversized_image_is_rejected(tmp_path: Path) -> None:
    (tmp_path / "big.png").write_bytes(_png(64, 64))
    tool = _media_tools(tmp_path, max_image_bytes=10)["read_image"]

    outcome = asyncio.run(
        tool.handler(_vision_ctx(), ReadImageArgs(path="big.png"))  # type: ignore[attr-defined]
    )

    assert outcome.is_error is True
    assert outcome.code == str(ErrorCode.MEDIA_UNSUPPORTED)
    assert "超过 read_image 上限" in outcome.content
    assert outcome.images == []


def test_default_tools_register_read_image(tmp_path: Path) -> None:
    execution = LocalExecution(Workspace(tmp_path))
    tools = {tool.name: tool for tool in build_default_tools(execution)}

    assert "read_image" in tools
    definition = tools["read_image"]
    assert definition.danger is DangerLevel.READ
    assert definition.concurrency_safe is True
    assert definition.always_visible is True
    assert "5.0 MB" in definition.description
    assert "LLM_NO_IMAGE_INPUT" in definition.description

    tiny = {tool.name: tool for tool in build_default_tools(execution, max_image_bytes=1024)}[
        "read_image"
    ]
    assert "1.0 KB" in tiny.description


def test_env_image_switch_reaches_capability() -> None:
    on = LlmRegistry.from_env({**_LLM_ENV, "UA_LLM_IMAGES": "1"}).prepare().capability
    off = LlmRegistry.from_env({**_LLM_ENV, "UA_LLM_IMAGES": "false"}).prepare().capability
    unknown = LlmRegistry.from_env(_LLM_ENV).prepare().capability

    assert on is not None and on.image_input is True
    assert off is not None and off.image_input is False
    assert unknown is not None and unknown.image_input is None


def test_invalid_llm_images_env_raises_config_error() -> None:
    with pytest.raises(ConfigError, match="UA_LLM_IMAGES"):
        LlmRegistry.from_env({**_LLM_ENV, "UA_LLM_IMAGES": "maybe"})


def test_profile_images_reaches_capability() -> None:
    base = {"id": "m1", "name": "视觉", "base_url": "https://x/v1", "model": "vision"}
    on = _capability_from_profile(ModelProfile(**base, images=True))  # type: ignore[arg-type]
    # 窗口/输出没声明时 source 仍是 unknown，但显式勾选的图片能力必须带过去。
    assert on.image_input is True
    assert on.source == "unknown"

    off = _capability_from_profile(
        ModelProfile(**base, images=False, context_window=32_000)  # type: ignore[arg-type]
    )
    assert off.image_input is False
    assert off.source == "explicit"


def test_settings_media_max_image_bytes(tmp_path: Path) -> None:
    default = Settings.load(workspace=tmp_path, env={}, dotenv=False)
    assert default.media_max_image_bytes == DEFAULT_MAX_IMAGE_BYTES

    loaded = Settings.load(
        workspace=tmp_path, env={"UA_MEDIA_MAX_IMAGE_BYTES": "2048"}, dotenv=False
    )
    assert loaded.media_max_image_bytes == 2048


def test_read_file_on_image_points_to_read_image(tmp_path: Path) -> None:
    (tmp_path / "pic.png").write_bytes(_png(2, 3))
    execution = LocalExecution(Workspace(tmp_path))

    text, truncated = asyncio.run(execution.read_text("pic.png"))

    assert truncated is False
    assert "read_image" in text
    assert "\ufffd" not in text
