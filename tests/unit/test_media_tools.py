"""`read_image` / `read_video` 与模型图片输入能力（`ModelCapability.image_input`）的契约测试。

守五件事：
1. 正常路径：合法图片 → `ToolOutcome.images`（只存绝对路径，不存字节）+ 元数据；
   视频 → 用 ffmpeg 均匀抽帧落盘到 `frames_dir`，每帧一个 `ToolImage`；
2. 格式/大小/路径校验：按文件头识别、越界拒绝、超限/空文件/伪装图片/伪装视频明确失败；
   长边超过 2048 的图缩成 JPEG 副本（缺 Pillow 或解码失败明确报错，不静默发原图），
   SVG 明确拒绝并提示先栅格化成 PNG；
3. 模型能力：`image_input` 未开启或未知时 fail-closed（`LLM_NO_IMAGE_INPUT`），
   且能力判定发生在读文件、找 ffmpeg 之前；
4. 外部依赖：缺 ffmpeg/ffprobe 报 `EXEC_FAILED`（带缺失清单），时长读不出/抽帧全失败
   报 `MEDIA_UNSUPPORTED`（并清理空目录），单帧超时收尸进程树并报 `TOOL_TIMEOUT`；
5. 装配：`UA_LLM_IMAGES` / 模型档案 `images` / `UA_MEDIA_MAX_IMAGE_BYTES` /
   `UA_MEDIA_MAX_VIDEO_BYTES` / `UA_MEDIA_MAX_VIDEO_FRAMES` 真的流到能力声明、
   默认工具与 `read_image` / `read_video` 上限与默认帧数。
"""

from __future__ import annotations

import asyncio
import struct
import zlib
from pathlib import Path
from typing import Any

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
from universal_agent.tool.definitions import media as media_module
from universal_agent.tool.definitions.media import (
    DEFAULT_MAX_IMAGE_BYTES,
    DEFAULT_MAX_VIDEO_BYTES,
    DEFAULT_MAX_VIDEO_FRAMES,
    MAX_VIDEO_FRAMES,
    ReadImageArgs,
    ReadVideoArgs,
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


def _media_tools(tmp_path: Path, **kwargs: Any) -> dict[str, Any]:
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


def _png_header(width: int, height: int) -> bytes:
    """只有签名 + IHDR 的坏 PNG：头里声明大尺寸，但没有可解码的像素数据。"""
    payload = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    crc = struct.pack(">I", zlib.crc32(b"IHDR" + payload) & 0xFFFFFFFF)
    return b"\x89PNG\r\n\x1a\n" + struct.pack(">I", len(payload)) + b"IHDR" + payload + crc


def _save_big_png(path: Path, width: int, height: int) -> None:
    from PIL import Image  # 测试造图：Pillow 是可选依赖，缺了这组用例会跳过

    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (width, height), (40, 120, 200)).save(path, format="PNG")


def test_large_image_is_downscaled_to_jpeg_copy(tmp_path: Path) -> None:
    """长边超过 2048 的图缩成 JPEG 副本再附给模型，原图与原始信息不动。"""
    pytest.importorskip("PIL")
    pic = tmp_path / "pics" / "big.png"
    _save_big_png(pic, 2200, 100)
    original_bytes = pic.stat().st_size
    tool = _media_tools(tmp_path)["read_image"]

    outcome = asyncio.run(
        tool.handler(_vision_ctx(), ReadImageArgs(path="pics/big.png"))  # type: ignore[attr-defined]
    )

    assert outcome.is_error is False
    assert len(outcome.images) == 1
    image = outcome.images[0]
    assert image.media_type == "image/jpeg"
    assert image.path != str(pic.resolve())
    derived = Path(image.path)
    assert derived.exists()
    # 副本落在 media/images 下（与抽帧目录同级的派生目录），按内容+边长命名
    assert derived.parent.name == "images" and derived.parent.parent.name == "media"
    assert derived.name.endswith("_2048.jpg")
    assert "2200×100 → 2048×93" in image.caption
    assert "已等比缩至 2048×93" in outcome.content
    assert "长边超过 2048px" in outcome.content

    from PIL import Image

    with Image.open(derived) as resized:
        assert resized.format == "JPEG"
        assert resized.size == (2048, 93)

    assert isinstance(outcome.value, dict)
    assert outcome.value["path"] == "pics/big.png"
    assert outcome.value["media_type"] == "image/png"
    assert outcome.value["bytes"] == original_bytes
    assert outcome.value["width"] == 2200 and outcome.value["height"] == 100
    assert outcome.value["max_edge"] == 2048
    assert outcome.value["resized"] == {
        "media_type": "image/jpeg",
        "bytes": derived.stat().st_size,
        "width": 2048,
        "height": 93,
        "path": str(derived),
    }

    # 同一张图再读一次：复用同一个副本文件（内容哈希命名），不重复堆积
    again = asyncio.run(
        tool.handler(_vision_ctx(), ReadImageArgs(path="pics/big.png"))  # type: ignore[attr-defined]
    )
    assert again.images[0].path == str(derived)
    assert [p.name for p in derived.parent.iterdir()] == [derived.name]


def test_large_image_without_pillow_fails_explicitly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """需要缩图但 Pillow 不可用：明确失败，不能静默发原图。"""
    import sys

    pic = tmp_path / "big.png"
    pic.write_bytes(_png_header(3000, 2000))
    monkeypatch.setitem(sys.modules, "PIL", None)
    tool = _media_tools(tmp_path)["read_image"]

    outcome = asyncio.run(
        tool.handler(_vision_ctx(), ReadImageArgs(path="big.png"))  # type: ignore[attr-defined]
    )

    assert outcome.is_error is True
    assert outcome.code == str(ErrorCode.MEDIA_UNSUPPORTED)
    assert outcome.images == []
    assert "Pillow" in outcome.content and "2048" in outcome.content


def test_undecodable_large_image_reports_resize_error(tmp_path: Path) -> None:
    """文件头声明超限但像素数据损坏：报 MEDIA_UNSUPPORTED，不附半张图。"""
    pytest.importorskip("PIL")
    (tmp_path / "broken.png").write_bytes(_png_header(3000, 2000))
    tool = _media_tools(tmp_path)["read_image"]

    outcome = asyncio.run(
        tool.handler(_vision_ctx(), ReadImageArgs(path="broken.png"))  # type: ignore[attr-defined]
    )

    assert outcome.is_error is True
    assert outcome.code == str(ErrorCode.MEDIA_UNSUPPORTED)
    assert outcome.images == []
    assert "无法处理图片 broken.png" in outcome.content
    assert isinstance(outcome.value, dict) and outcome.value["max_edge"] == 2048


@pytest.mark.parametrize("name", ["icon.svg", "icon.xml"], ids=["svg-suffix", "xml-suffix"])
def test_svg_is_rejected_with_rasterize_hint(tmp_path: Path, name: str) -> None:
    """SVG 不当作图片读取：明确拒绝并给出转 PNG 的可操作提示。"""
    svg = '<svg xmlns="http://www.w3.org/2000/svg"><rect width="4" height="4"/></svg>'
    (tmp_path / name).write_text(svg, encoding="utf-8")
    size = (tmp_path / name).stat().st_size
    tool = _media_tools(tmp_path)["read_image"]

    outcome = asyncio.run(
        tool.handler(_vision_ctx(), ReadImageArgs(path=name))  # type: ignore[attr-defined]
    )

    assert outcome.is_error is True
    assert outcome.code == str(ErrorCode.MEDIA_UNSUPPORTED)
    assert outcome.images == []
    assert "SVG" in outcome.content and "PNG" in outcome.content
    assert isinstance(outcome.value, dict)
    assert outcome.value == {"path": name, "bytes": size, "reason": "svg"}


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
    assert "2048px" in definition.description and "Pillow" in definition.description
    assert "SVG" in definition.description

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


# ---------------------------------------------------------------------------
# read_video：ffmpeg 均匀抽帧（本机未装 ffmpeg 也必须能测——外部进程一律打桩）
# ---------------------------------------------------------------------------
def _mp4_bytes(extra: int = 64) -> bytes:
    """最小 MP4 头：偏移 4 的 `ftyp` box，足够让 sniff 识别为视频容器。"""
    return b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom" + b"\x00" * extra


def _fake_media_tools(monkeypatch: pytest.MonkeyPatch) -> None:
    """假装本机 PATH 里有 ffmpeg/ffprobe。"""
    monkeypatch.setattr(
        media_module,
        "_find_media_tools",
        lambda: ("/usr/bin/ffmpeg", "/usr/bin/ffprobe"),
    )


def _fake_duration(value: float | None) -> Any:
    async def _probe(ffprobe: str, target: Path, **_kwargs: Any) -> float | None:
        return value

    return _probe


def test_read_video_extracts_uniform_frames(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clip = tmp_path / "clip.mp4"
    clip.write_bytes(_mp4_bytes())
    frames_dir = tmp_path / "frames"
    tool = _media_tools(tmp_path, frames_dir=frames_dir)["read_video"]
    timestamps: list[float] = []

    async def fake_extract(
        ffmpeg: str, target: Path, output: Path, *, timestamp_s: float, **_kwargs: Any
    ) -> tuple[bool, str]:
        timestamps.append(timestamp_s)
        await asyncio.to_thread(output.write_bytes, _png(2, 2))
        return True, ""

    _fake_media_tools(monkeypatch)
    monkeypatch.setattr(media_module, "_probe_duration", _fake_duration(10.0))
    monkeypatch.setattr(media_module, "_extract_frame", fake_extract)

    outcome = asyncio.run(
        tool.handler(_vision_ctx(), ReadVideoArgs(path="clip.mp4", frames=3))  # type: ignore[attr-defined]
    )

    assert outcome.is_error is False
    assert outcome.code is None
    assert len(outcome.images) == 3
    # 均匀取每段中点：10s 分 3 段 → 1.667 / 5.0 / 8.333
    assert timestamps == pytest.approx([10 * (i + 0.5) / 3 for i in range(3)])
    for index, image in enumerate(outcome.images):
        frame = Path(image.path)
        assert frame.exists()
        assert frame.name == f"frame_{index + 1:02d}.png"
        # 帧落在 frames_dir/<单次调用目录>/ 下，不是随手丢临时目录
        assert frame.parent.parent == frames_dir.resolve()
        assert image.media_type == "image/png"
        assert f"clip.mp4 第 {index + 1}/3 帧" in image.caption
    assert "· 1.67s" in outcome.images[0].caption
    assert isinstance(outcome.value, dict)
    assert outcome.value["path"] == "clip.mp4"
    assert outcome.value["duration_s"] == 10.0
    assert outcome.value["frames_requested"] == 3
    assert len(outcome.value["frames"]) == 3
    assert outcome.value["frames"][0]["index"] == 1
    assert outcome.value["frames"][0]["timestamp_s"] == pytest.approx(1.667)
    assert "已从视频 clip.mp4" in outcome.content
    assert "均匀抽取 3 帧" in outcome.content
    assert "时长 10.0s" in outcome.content


@pytest.mark.parametrize(
    "capability",
    [None, ModelCapability(), ModelCapability(image_input=False)],
    ids=["no-capability", "unknown", "disabled"],
)
def test_read_video_fails_closed_without_image_input(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capability: ModelCapability | None
) -> None:
    """未声明/未开启图片输入：直接失败，且不找 ffmpeg、不碰文件。"""

    def _no_lookup() -> tuple[str | None, str | None]:
        raise AssertionError("能力未开启时不应查找 ffmpeg")

    monkeypatch.setattr(media_module, "_find_media_tools", _no_lookup)
    tool = _media_tools(tmp_path)["read_video"]

    outcome = asyncio.run(
        tool.handler(_ctx(capability), ReadVideoArgs(path="missing.mp4"))  # type: ignore[attr-defined]
    )

    assert outcome.is_error is True
    assert outcome.code == str(ErrorCode.LLM_NO_IMAGE_INPUT)
    assert outcome.images == []
    assert "read_video" in outcome.content and "UA_LLM_IMAGES" in outcome.content


def test_read_video_path_escape_is_rejected(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    outside = tmp_path / "outside.mp4"
    outside.write_bytes(_mp4_bytes())
    tool = _media_tools(workspace)["read_video"]

    with pytest.raises(ExecError) as exc:
        asyncio.run(
            tool.handler(_vision_ctx(), ReadVideoArgs(path=str(outside)))  # type: ignore[attr-defined]
        )

    assert exc.value.code is ErrorCode.EXEC_PATH_ESCAPE


def test_read_video_missing_file_reports_exec_failed(tmp_path: Path) -> None:
    tool = _media_tools(tmp_path)["read_video"]

    with pytest.raises(ExecError) as exc:
        asyncio.run(
            tool.handler(_vision_ctx(), ReadVideoArgs(path="nope.mp4"))  # type: ignore[attr-defined]
        )

    assert exc.value.code is ErrorCode.EXEC_FAILED
    assert "video not found" in exc.value.message


def test_read_video_empty_file_is_media_unsupported(tmp_path: Path) -> None:
    (tmp_path / "empty.mp4").write_bytes(b"")
    tool = _media_tools(tmp_path)["read_video"]

    outcome = asyncio.run(
        tool.handler(_vision_ctx(), ReadVideoArgs(path="empty.mp4"))  # type: ignore[attr-defined]
    )

    assert outcome.is_error is True
    assert outcome.code == str(ErrorCode.MEDIA_UNSUPPORTED)
    assert "空文件" in outcome.content


def test_read_video_oversized_is_rejected(tmp_path: Path) -> None:
    (tmp_path / "big.mp4").write_bytes(_mp4_bytes())
    tool = _media_tools(tmp_path, max_video_bytes=10)["read_video"]

    outcome = asyncio.run(
        tool.handler(_vision_ctx(), ReadVideoArgs(path="big.mp4"))  # type: ignore[attr-defined]
    )

    assert outcome.is_error is True
    assert outcome.code == str(ErrorCode.MEDIA_UNSUPPORTED)
    assert "超过 read_video 上限" in outcome.content
    assert isinstance(outcome.value, dict) and outcome.value["max_bytes"] == 10
    assert outcome.images == []


def test_read_video_rejects_image_with_read_image_hint(tmp_path: Path) -> None:
    """图片改名 .mp4：按文件头认出图片，指回 read_image，不交给 ffmpeg。"""
    (tmp_path / "pic.mp4").write_bytes(_png(3, 3))
    tool = _media_tools(tmp_path)["read_video"]

    outcome = asyncio.run(
        tool.handler(_vision_ctx(), ReadVideoArgs(path="pic.mp4"))  # type: ignore[attr-defined]
    )

    assert outcome.is_error is True
    assert outcome.code == str(ErrorCode.MEDIA_UNSUPPORTED)
    assert "是图片，不是视频" in outcome.content and "read_image" in outcome.content


def test_read_video_rejects_text_renamed_to_mp4(tmp_path: Path) -> None:
    """文本改名 .mp4 仍是文本：UTF-8 探测先于扩展名旁证。"""
    (tmp_path / "fake.mp4").write_text("这不是视频，只是改了后缀的文本。", encoding="utf-8")
    tool = _media_tools(tmp_path)["read_video"]

    outcome = asyncio.run(
        tool.handler(_vision_ctx(), ReadVideoArgs(path="fake.mp4"))  # type: ignore[attr-defined]
    )

    assert outcome.is_error is True
    assert outcome.code == str(ErrorCode.MEDIA_UNSUPPORTED)
    assert "不是 read_video 可读取的视频" in outcome.content
    assert "文本内容" in outcome.content
    assert "改后缀名不会改变结果" in outcome.content


@pytest.mark.parametrize(
    ("found", "missing"),
    [
        ((None, "/usr/bin/ffprobe"), ["ffmpeg"]),
        (("/usr/bin/ffmpeg", None), ["ffprobe"]),
        ((None, None), ["ffmpeg", "ffprobe"]),
    ],
    ids=["no-ffmpeg", "no-ffprobe", "no-both"],
)
def test_read_video_without_ffmpeg_reports_missing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    found: tuple[str | None, str | None],
    missing: list[str],
) -> None:
    (tmp_path / "clip.mp4").write_bytes(_mp4_bytes())
    monkeypatch.setattr(media_module, "_find_media_tools", lambda: found)
    tool = _media_tools(tmp_path)["read_video"]

    outcome = asyncio.run(
        tool.handler(_vision_ctx(), ReadVideoArgs(path="clip.mp4"))  # type: ignore[attr-defined]
    )

    assert outcome.is_error is True
    assert outcome.code == str(ErrorCode.EXEC_FAILED)
    assert isinstance(outcome.value, dict) and outcome.value["missing"] == missing
    assert "未找到" in outcome.content and "安装 ffmpeg" in outcome.content


def test_read_video_unknown_duration_is_media_unsupported(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "clip.mp4").write_bytes(_mp4_bytes())
    _fake_media_tools(monkeypatch)
    monkeypatch.setattr(media_module, "_probe_duration", _fake_duration(None))
    tool = _media_tools(tmp_path)["read_video"]

    outcome = asyncio.run(
        tool.handler(_vision_ctx(), ReadVideoArgs(path="clip.mp4"))  # type: ignore[attr-defined]
    )

    assert outcome.is_error is True
    assert outcome.code == str(ErrorCode.MEDIA_UNSUPPORTED)
    assert "无法读取" in outcome.content and "视频时长" in outcome.content


def test_read_video_partial_frames_note(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "clip.mp4").write_bytes(_mp4_bytes())
    frames_dir = tmp_path / "frames"
    _fake_media_tools(monkeypatch)
    monkeypatch.setattr(media_module, "_probe_duration", _fake_duration(9.0))
    calls = 0

    async def fake_extract(
        ffmpeg: str, target: Path, output: Path, *, timestamp_s: float, **_kwargs: Any
    ) -> tuple[bool, str]:
        nonlocal calls
        calls += 1
        if calls == 2:
            return False, "no frame at this position"
        await asyncio.to_thread(output.write_bytes, _png(2, 2))
        return True, ""

    monkeypatch.setattr(media_module, "_extract_frame", fake_extract)
    tool = _media_tools(tmp_path, frames_dir=frames_dir)["read_video"]

    outcome = asyncio.run(
        tool.handler(_vision_ctx(), ReadVideoArgs(path="clip.mp4", frames=3))  # type: ignore[attr-defined]
    )

    assert outcome.is_error is False
    assert len(outcome.images) == 2
    # 第 2 帧缺失后，第 3 帧的编号与时间点仍按原计划走（不重新编号）
    assert "第 1/3 帧" in outcome.images[0].caption
    assert "第 3/3 帧" in outcome.images[1].caption
    assert "均匀抽取 2 帧，其中 1 帧在该时间点未取到" in outcome.content
    assert isinstance(outcome.value, dict)
    assert outcome.value["frames_requested"] == 3
    assert len(outcome.value["frames"]) == 2


def test_read_video_all_frames_fail_cleans_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "clip.mp4").write_bytes(_mp4_bytes())
    frames_dir = tmp_path / "frames"
    _fake_media_tools(monkeypatch)
    monkeypatch.setattr(media_module, "_probe_duration", _fake_duration(4.0))

    async def failing_extract(
        ffmpeg: str, target: Path, output: Path, *, timestamp_s: float, **_kwargs: Any
    ) -> tuple[bool, str]:
        return False, "decoder error: invalid NAL unit"

    monkeypatch.setattr(media_module, "_extract_frame", failing_extract)
    tool = _media_tools(tmp_path, frames_dir=frames_dir)["read_video"]

    outcome = asyncio.run(
        tool.handler(_vision_ctx(), ReadVideoArgs(path="clip.mp4", frames=2))  # type: ignore[attr-defined]
    )

    assert outcome.is_error is True
    assert outcome.code == str(ErrorCode.MEDIA_UNSUPPORTED)
    assert "未得到任何图片" in outcome.content
    assert "（ffmpeg：decoder error: invalid NAL unit）" in outcome.content
    assert outcome.images == []
    # 一帧都没出来：单次调用目录必须清掉，不留空壳
    assert frames_dir.exists()
    assert list(frames_dir.iterdir()) == []


def test_run_argv_timeout_terminates_process(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ffmpeg 超时：收掉进程树并报 TOOL_TIMEOUT，不能挂死工具调用。"""
    stopped: list[object] = []

    class HangingProc:
        returncode: int | None = None

        async def communicate(self) -> tuple[bytes, bytes]:
            await asyncio.sleep(5)
            return b"", b""

    async def fake_spawn(argv: list[str], workdir: Path) -> HangingProc:
        return HangingProc()

    async def fake_terminate(proc: object) -> None:
        stopped.append(proc)

    monkeypatch.setattr(media_module, "spawn_argv", fake_spawn)
    monkeypatch.setattr(media_module, "terminate", fake_terminate)

    with pytest.raises(ExecError) as exc:
        asyncio.run(media_module._run_argv(["ffmpeg"], tmp_path, timeout_s=0.01))

    assert exc.value.code is ErrorCode.TOOL_TIMEOUT
    assert len(stopped) == 1


def test_default_tools_register_read_video(tmp_path: Path) -> None:
    execution = LocalExecution(Workspace(tmp_path))
    tools = {tool.name: tool for tool in build_default_tools(execution)}

    assert "read_video" in tools
    definition = tools["read_video"]
    assert definition.danger is DangerLevel.READ
    assert definition.always_visible is True
    # 抽帧要起 ffmpeg 子进程，必须串行，不能与并发工具一起跑
    assert definition.concurrency_safe is False
    assert definition.timeout_s == 120.0
    assert "100.0 MB" in definition.description
    assert "LLM_NO_IMAGE_INPUT" in definition.description
    assert "ffmpeg" in definition.description

    tuned = {
        tool.name: tool
        for tool in build_default_tools(execution, max_video_bytes=1024, max_video_frames=3)
    }["read_video"]
    assert "1.0 KB" in tuned.description
    assert "默认抽 3 帧" in tuned.description

    clamped = {
        tool.name: tool
        for tool in build_default_tools(execution, max_video_frames=MAX_VIDEO_FRAMES + 5)
    }["read_video"]
    assert f"默认抽 {MAX_VIDEO_FRAMES} 帧" in clamped.description


def test_settings_media_video_defaults(tmp_path: Path) -> None:
    default = Settings.load(workspace=tmp_path, env={}, dotenv=False)
    assert default.media_max_video_bytes == DEFAULT_MAX_VIDEO_BYTES
    assert default.media_max_video_frames == DEFAULT_MAX_VIDEO_FRAMES
    assert default.media_frames_dir == default.data_dir / "media" / "frames"

    loaded = Settings.load(
        workspace=tmp_path,
        env={"UA_MEDIA_MAX_VIDEO_BYTES": "4096", "UA_MEDIA_MAX_VIDEO_FRAMES": "4"},
        dotenv=False,
    )
    assert loaded.media_max_video_bytes == 4096
    assert loaded.media_max_video_frames == 4
