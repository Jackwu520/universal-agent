"""媒体类内置工具：把工作区里的图片/视频交给模型看。

`read_file` 读到图片/视频只能返回一段"这是二进制、不是文本"的说明——A02 的嗅探闸门
故意不让乱码进上下文。模型要真正"看懂"一张截图/图表/照片/视频，需要走图片多模态链路：

    read_image / read_video → ToolOutcome.images（只存绝对路径）
                            → Agent Loop `_image_blocks`（path → file:// URL）
                            → openai_compat `_image_url`（发请求那一刻读文件转 data URL）

- `read_image`：路径校验（工作区监狱）→ 大小与格式校验（**按文件头，不看后缀**）
  → 当前模型是否真的启用图片输入（`ToolContext.capability.image_input`，fail-closed）
  → 长边超过 `IMAGE_MAX_EDGE` 的图用 Pillow（可选依赖）等比缩成 JPEG 副本落盘
  → 返回 `ToolImage`。不在这里发请求、不在这里调模型。
  SVG 明确不支持：它是可含脚本的 XML 文本，多数网关也不收 `image/svg+xml`，
  返回可操作提示让调用方先栅格化成 PNG。
- `read_video`：同一套能力闸门与路径监狱；用本机 `ffmpeg`/`ffprobe` 按时间均匀抽帧
  到 `frames_dir`（产品层传 `data_dir/media/frames`），每帧一个 PNG 交给同一条链路。
  **不直传视频**：模型消息里只有图片输入块（`ImageBlock`），没有视频块，抽帧是让
  视觉模型"看到"视频画面的可靠通路。ffmpeg 缺失、视频无画面、时长未知都明确失败，
  不静默返回空结果。
"""

from __future__ import annotations

import asyncio
import hashlib
import io
import math
import os
import shutil
import struct
import uuid
from pathlib import Path
from typing import cast

from pydantic import BaseModel, Field

from universal_agent.kernel.errors import ErrorCode
from universal_agent.model.registry import ModelCapability
from universal_agent.model.types import JsonValue
from universal_agent.security.permission import DangerLevel
from universal_agent.tool.execution.local import (
    ExecError,
    LocalExecution,
)
from universal_agent.tool.execution.process import (
    spawn_argv,
    terminate,
)
from universal_agent.tool.execution.sniff import (
    PROBE_BYTES,
    BinaryInfo,
    sniff_bytes,
)
from universal_agent.tool.types import (
    ResultPolicy,
    ToolContext,
    ToolDefinition,
    ToolImage,
    ToolOutcome,
)

# 与 `attachment/store.py` 的图片白名单保持一致（不含 SVG：多数网关不接受
# image/svg+xml，且矢量/脚本内容不适合当"图片"直接喂给模型）。
# 单张 5 MiB 是保守上限：图片会以 data URL 随请求发送（base64 约 ×1.33），
# 再大就会把单次请求体推到十几 MB，且一张图本身也吃大量视觉 token。
DEFAULT_MAX_IMAGE_BYTES = 5 * 1024 * 1024
# 发送给模型前的长边上限：超过就等比缩小并转成 JPEG 副本。2048px 足够看清
# 截图/照片里的文字与细节；再大对视觉模型识别没有收益，只是白吃 token。
IMAGE_MAX_EDGE = 2048
_RESIZED_QUALITY = 85
_RESIZED_MEDIA_TYPE = "image/jpeg"
# 视频通常比图片大一个量级；默认 100 MiB。ffmpeg 按时间点 seek 抽帧，不会整段
# 读进内存，但更大的文件仍应让用户先裁剪片段。
DEFAULT_MAX_VIDEO_BYTES = 100 * 1024 * 1024
# 默认抽 6 帧：每帧约 800–1600 tokens，6 帧足以覆盖一段短视频的起承转合，
# 又不至于一上来就吃掉一两万 token。
DEFAULT_MAX_VIDEO_FRAMES = 6
# 单次最多 12 帧：再多应让调用方先裁剪片段或只看单帧（read_image）。
MAX_VIDEO_FRAMES = 12
# 抽出来的帧长边上限：帧会作为图片发给模型，4K 原图只是白吃视觉 token。
FRAME_MAX_EDGE = 1024
_VIDEO_PROBE_TIMEOUT_S = 15.0
_VIDEO_FRAME_TIMEOUT_S = 30.0


class ReadImageArgs(BaseModel):
    path: str = Field(description="相对工作区根目录的图片路径（png/jpg/jpeg/webp/gif/bmp）")


class ReadVideoArgs(BaseModel):
    path: str = Field(
        description=("相对工作区根目录的视频路径（mp4/mov/webm/mkv/avi 等 ffmpeg 可解码格式）")
    )
    frames: int | None = Field(
        default=None,
        ge=1,
        le=MAX_VIDEO_FRAMES,
        description=f"均匀抽取多少帧（1–{MAX_VIDEO_FRAMES}）；不填用默认值",
    )


def _format_size(num_bytes: int) -> str:
    if num_bytes >= 1024 * 1024:
        return f"{num_bytes / (1024 * 1024):.1f} MB"
    if num_bytes >= 1024:
        return f"{num_bytes / 1024:.1f} KB"
    return f"{num_bytes} B"


def _image_media_type(head: bytes) -> str | None:
    """按文件头返回规范 MIME；不认识的返回 None（调用方不得用后缀兜底）。

    判定规则与 `sniff._SIGNATURES` 一致，这里额外给出可直接发请求的 MIME——
    `sniff_bytes` 只回答"是不是二进制/是哪类"，不承担协议 MIME 的职责。
    """
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if head.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if head.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if head.startswith(b"RIFF") and head[8:12] == b"WEBP":
        return "image/webp"
    if head.startswith(b"BM") and len(head) >= 18:
        # 与 sniff 同一条二次校验：文本 "BMW..." 不能因为两个字节就判成 BMP。
        if struct.unpack_from("<I", head, 14)[0] in (40, 108, 124):
            return "image/bmp"
    return None


def _looks_like_svg(suffix: str, head: bytes) -> bool:
    """SVG 是 XML 文本，走不到文件头签名；按扩展名与起始标签做明确识别。"""
    if suffix.lower() in (".svg", ".svgz"):
        return True
    text = head.lstrip(b"\xef\xbb\xbf \t\r\n").lower()
    return text.startswith(b"<svg") or (text.startswith(b"<?xml") and b"<svg" in text)


class _ResizeError(Exception):
    """图片解码/降采样失败；调用方转成 `MEDIA_UNSUPPORTED`，绝不静默发送原图。"""


def _resize_to_jpeg(data: bytes, *, max_edge: int) -> tuple[bytes, int, int]:
    """把图片等比缩到长边 `max_edge` 并转 JPEG；返回 (字节, 新宽, 新高)。

    只在确实要缩图时才导入 Pillow（可选依赖 `image`）：不超限的小图不依赖它。
    缩图失败绝不退回原图——一张 8000px 的照片直接发出去，视觉 token 与请求体
    都会成倍膨胀，比明确报错糟得多。手机照片按 EXIF 方向先转正；动图只取
    第一帧（要逐帧看请用 read_video 抽帧）。
    """
    try:
        from PIL import Image, ImageOps
    except ImportError as exc:  # pragma: no cover - 依赖缺失是环境问题
        raise _ResizeError(
            f"本机未安装 Pillow（可选依赖 image），无法把长边超过 {max_edge}px 的图片降采样。"
            f"请安装 Pillow（pip install Pillow），或先把图片缩到长边 {max_edge}px 以内再读取。"
        ) from exc

    try:
        with Image.open(io.BytesIO(data)) as source:
            upright = ImageOps.exif_transpose(source) or source
            rgb = upright.convert("RGB")
            width, height = rgb.size
            scale = min(1.0, max_edge / max(width, height))
            if scale < 1.0:
                rgb = rgb.resize(
                    (max(1, round(width * scale)), max(1, round(height * scale))),
                    Image.Resampling.LANCZOS,
                )
            buffer = io.BytesIO()
            rgb.save(buffer, format="JPEG", quality=_RESIZED_QUALITY, optimize=True)
            out_width, out_height = rgb.size
            return buffer.getvalue(), int(out_width), int(out_height)
    except Exception as exc:
        raise _ResizeError(
            f"无法解码图片（{len(data)} 字节）：{type(exc).__name__}: {exc}"
        ) from exc


async def _read_image_bytes(target: Path, requested: str) -> bytes:
    """整读图片字节（只在需要降采样时调用）；OS 层错误包成 `EXEC_FAILED`。"""
    try:
        return await asyncio.to_thread(target.read_bytes)
    except OSError as exc:
        raise ExecError(
            f"cannot read image {requested}: {type(exc).__name__}: {exc}",
            code=ErrorCode.EXEC_FAILED,
            details={"path": requested},
        ) from exc


async def _store_derived(path: Path, payload: bytes) -> None:
    """把降采样副本写入派生目录；按内容哈希命名，同一张图重复读取不重复写。"""

    def _write() -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists():
            return
        tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex[:8]}.tmp")
        try:
            tmp.write_bytes(payload)
            os.replace(tmp, path)
        finally:
            tmp.unlink(missing_ok=True)

    try:
        await asyncio.to_thread(_write)
    except OSError as exc:
        raise ExecError(
            f"cannot write resized image {path}: {type(exc).__name__}: {exc}",
            code=ErrorCode.EXEC_FAILED,
        ) from exc


def _describe_image(info: BinaryInfo, width: int | None, height: int | None) -> str:
    parts = [info.label or "图片"]
    if width and height:
        parts.append(f"{width}×{height}")
    return "，".join(parts)


def _no_image_input(capability: ModelCapability | None, tool: str) -> ToolOutcome | None:
    """模型看不了图时返回失败结果；能力明确开启（True）才放行。

    未知（None）同样按不可用处理——不猜，避免把图发给纯文本模型白花 token
    或换来一个 400。`read_image` 与 `read_video` 共用这一条闸门。
    """
    if capability is not None and capability.image_input is True:
        return None
    if capability is None or capability.image_input is None:
        reason = "无法确认当前模型支持图片输入（模型能力未声明）"
        tail = f"{tool} 未执行。"
    else:
        reason = "当前模型未启用图片输入"
        tail = f"{tool} 不能把图片交给它看。"
    return ToolOutcome(
        content=(
            f"{reason}，{tail}"
            "请在模型档案中打开「图片输入」开关（或设置 UA_LLM_IMAGES=1）后重试；"
            "不要改用 read_file 读取，它只会返回二进制说明。"
        ),
        is_error=True,
        code=str(ErrorCode.LLM_NO_IMAGE_INPUT),
    )


async def _probe_file(target: Path, requested: str, noun: str) -> tuple[int, bytes]:
    """读文件大小与头部字节；OS 层错误统一包成 `ExecError(EXEC_FAILED)`。"""

    def _probe() -> tuple[int, bytes]:
        stat = target.stat()
        with target.open("rb") as fh:
            head = fh.read(PROBE_BYTES)
        return stat.st_size, head

    try:
        return await asyncio.to_thread(_probe)
    except FileNotFoundError:
        raise ExecError(
            f"{noun} not found: {requested}",
            code=ErrorCode.EXEC_FAILED,
            details={"path": requested},
        ) from None
    except IsADirectoryError:
        raise ExecError(
            f"is a directory: {requested}",
            code=ErrorCode.EXEC_FAILED,
            details={"path": requested},
        ) from None
    except OSError as exc:
        raise ExecError(
            f"cannot read {noun} {requested}: {type(exc).__name__}: {exc}",
            code=ErrorCode.EXEC_FAILED,
            details={"path": requested},
        ) from exc


def _find_media_tools() -> tuple[str | None, str | None]:
    """查找 ffmpeg / ffprobe 可执行文件（返回绝对路径或 None）。"""
    return shutil.which("ffmpeg"), shutil.which("ffprobe")


async def _run_argv(argv: list[str], workdir: Path, *, timeout_s: float) -> tuple[int, str, str]:
    """跑一个外部程序并收齐 stdout/stderr；超时或取消时整棵进程树都要收掉。"""
    try:
        proc = await spawn_argv(argv, workdir)
    except OSError as exc:
        raise ExecError(
            f"cannot start {argv[0]}: {type(exc).__name__}: {exc}",
            code=ErrorCode.EXEC_FAILED,
        ) from exc
    try:
        raw_out, raw_err = await asyncio.wait_for(proc.communicate(), timeout=timeout_s)
    except TimeoutError:
        await terminate(proc)
        raise ExecError(
            f"{Path(argv[0]).name} timed out after {timeout_s:g}s",
            code=ErrorCode.TOOL_TIMEOUT,
        ) from None
    except BaseException:  # 取消或其它异常：收尸后原样抛出，不留孤儿进程
        await terminate(proc)
        raise
    code = proc.returncode if proc.returncode is not None else -1
    return (
        code,
        raw_out.decode("utf-8", "replace"),
        raw_err.decode("utf-8", "replace"),
    )


def _stderr_tail(text: str, limit: int = 300) -> str:
    """把 ffmpeg 多行 stderr 压成一行、只留末尾一段，避免撑爆错误文本。"""
    cleaned = " ".join(text.split())
    if len(cleaned) <= limit:
        return cleaned
    return "…" + cleaned[-limit:]


async def _probe_duration(
    ffprobe: str,
    target: Path,
    *,
    timeout_s: float = _VIDEO_PROBE_TIMEOUT_S,
) -> float | None:
    """读视频时长（秒）：先试容器时长，再试第一条视频流；拿不到返回 None。"""
    probes: tuple[tuple[str, ...], ...] = (
        ("-show_entries", "format=duration"),
        ("-select_streams", "v:0", "-show_entries", "stream=duration"),
    )
    for extra in probes:
        argv = [
            ffprobe,
            "-v",
            "error",
            *extra,
            "-of",
            "default=noprint_wrappers=1:nokey=1",
            str(target),
        ]
        code, out, _err = await _run_argv(argv, target.parent, timeout_s=timeout_s)
        if code != 0:
            continue
        for line in out.splitlines():
            value = line.strip()
            if not value or value.upper() == "N/A":
                continue
            try:
                duration = float(value)
            except ValueError:
                continue
            if math.isfinite(duration) and duration > 0:
                return duration
    return None


async def _extract_frame(
    ffmpeg: str,
    target: Path,
    output: Path,
    *,
    timestamp_s: float,
    max_edge: int = FRAME_MAX_EDGE,
    timeout_s: float = _VIDEO_FRAME_TIMEOUT_S,
) -> tuple[bool, str]:
    """在 `timestamp_s` 处抽一帧 PNG；返回 (是否成功, 失败原因)。"""
    # -ss 放在 -i 之前：先快速 seek 再解码一帧（现代 ffmpeg 仍会精确到目标时间）。
    # 缩放表达式把长边限制在 max_edge 内、永不放大；表达式里的逗号用单引号保护，
    # 避免被 ffmpeg filtergraph 当成分隔符。
    scale = (
        f"scale=w='min({max_edge},iw)':h='min({max_edge},ih)':force_original_aspect_ratio=decrease"
    )
    argv = [
        ffmpeg,
        "-hide_banner",
        "-loglevel",
        "error",
        "-nostdin",
        "-ss",
        f"{max(timestamp_s, 0.0):.3f}",
        "-i",
        str(target),
        "-frames:v",
        "1",
        "-vf",
        scale,
        "-y",
        str(output),
    ]
    code, _out, err = await _run_argv(argv, target.parent, timeout_s=timeout_s)
    if code != 0:
        return False, _stderr_tail(err) or f"ffmpeg exited with code {code}"

    def _written_size() -> int:
        return output.stat().st_size

    try:
        written = await asyncio.to_thread(_written_size)
    except OSError:
        return False, "ffmpeg 没有写出帧文件"
    if written <= 0:
        return False, "ffmpeg 写出的帧文件是空的"
    return True, ""


def build_media_tools(
    execution: LocalExecution,
    *,
    max_image_bytes: int = DEFAULT_MAX_IMAGE_BYTES,
    max_video_bytes: int = DEFAULT_MAX_VIDEO_BYTES,
    max_video_frames: int = DEFAULT_MAX_VIDEO_FRAMES,
    frames_dir: Path | None = None,
) -> list[ToolDefinition]:
    image_limit = max(1, int(max_image_bytes))
    image_limit_text = _format_size(image_limit)
    video_limit = max(1, int(max_video_bytes))
    video_limit_text = _format_size(video_limit)
    default_video_frames = max(1, min(MAX_VIDEO_FRAMES, int(max_video_frames)))
    # 抽帧文件要随会话保留（后续请求仍按 file:// 路径再读），所以放数据目录而不是
    # 临时目录；默认落在工作区 .ua 下，产品层显式传 data_dir/media/frames。
    frames_root = (
        Path(frames_dir).expanduser()
        if frames_dir is not None
        else execution.workspace.root / ".ua" / "media" / "frames"
    ).resolve()
    # 降采样副本与抽帧同属媒体派生产物：放 frames 的兄弟目录（产品层即
    # data_dir/media/images），/media/file 的媒体根白名单覆盖它们的共同父目录。
    images_root = frames_root.parent / "images"
    image_max_edge = max(1, int(IMAGE_MAX_EDGE))

    async def read_image(ctx: ToolContext, args: ReadImageArgs) -> ToolOutcome:
        # 先判模型能力再碰文件：模型看不了图时，读文件、探格式都没有意义。
        denied = _no_image_input(ctx.capability, "read_image")
        if denied is not None:
            return denied

        # 路径监狱：绝对路径也先 resolve 再判是否在工作区内（符号链接/.. 无法绕过）。
        target = execution.workspace.resolve(args.path)
        display = execution.workspace.display(target)
        size, head = await _probe_file(target, args.path, "image")

        if size == 0:
            return ToolOutcome(
                content=f"{display} 是空文件，不是可读取的图片。",
                is_error=True,
                code=str(ErrorCode.MEDIA_UNSUPPORTED),
                value={"path": display, "bytes": size},
            )
        if size > image_limit:
            return ToolOutcome(
                content=(
                    f"{display} 有 {_format_size(size)}，超过 read_image 上限 "
                    f"{image_limit_text}。请先缩小或压缩图片后再读取。"
                ),
                is_error=True,
                code=str(ErrorCode.MEDIA_UNSUPPORTED),
                value={"path": display, "bytes": size, "max_bytes": image_limit},
            )

        media_type = _image_media_type(head)
        info = sniff_bytes(head, ext=target.suffix)
        if media_type is None:
            if _looks_like_svg(target.suffix, head):
                return ToolOutcome(
                    content=(
                        f"{display} 是 SVG 矢量图，read_image 不支持直接读取。"
                        "SVG 是 XML 文本而非位图：多数模型网关不接受 image/svg+xml，"
                        "且可内嵌脚本，不适合直接交给模型。请先把 SVG 渲染成 PNG"
                        "（浏览器打开截图，或用 rsvg-convert / ImageMagick / Inkscape 转换），"
                        "再用 read_image 查看。"
                    ),
                    is_error=True,
                    code=str(ErrorCode.MEDIA_UNSUPPORTED),
                    value={"path": display, "bytes": size, "reason": "svg"},
                )
            detail = info.label or "文本或其他非图片内容"
            return ToolOutcome(
                content=(
                    f"{display} 不是 read_image 可读取的图片（文件头识别为：{detail}）。"
                    "read_image 只支持 png/jpg/jpeg/webp/gif/bmp，且按文件头识别，"
                    "改后缀名不会改变结果。"
                ),
                is_error=True,
                code=str(ErrorCode.MEDIA_UNSUPPORTED),
                value={"path": display, "bytes": size},
            )

        width, height = info.width, info.height
        image_path = target
        sent_media_type = media_type
        sent_width, sent_height = width, height
        sent_bytes = size
        resized_value: dict[str, JsonValue] | None = None
        if width and height and max(width, height) > image_max_edge:
            raw = await _read_image_bytes(target, args.path)
            try:
                payload, sent_width, sent_height = await asyncio.to_thread(
                    _resize_to_jpeg, raw, max_edge=image_max_edge
                )
            except _ResizeError as exc:
                return ToolOutcome(
                    content=f"无法处理图片 {display}：{exc}",
                    is_error=True,
                    code=str(ErrorCode.MEDIA_UNSUPPORTED),
                    value={"path": display, "bytes": size, "max_edge": image_max_edge},
                )
            digest = hashlib.sha256(raw).hexdigest()[:24]
            derived = images_root / f"{digest}_{image_max_edge}.jpg"
            await _store_derived(derived, payload)
            image_path = derived
            sent_media_type = _RESIZED_MEDIA_TYPE
            sent_bytes = len(payload)
            resized_value = {
                "media_type": sent_media_type,
                "bytes": sent_bytes,
                "width": sent_width,
                "height": sent_height,
                "path": str(derived),
            }

        if resized_value is not None:
            summary = (
                f"{info.label or '图片'} {width}×{height} → {sent_width}×{sent_height}，"
                f"{_format_size(size)} → {_format_size(sent_bytes)}"
            )
            content = (
                f"已附上图片 {display}（原图 {width}×{height}，长边超过 "
                f"{image_max_edge}px，已等比缩至 {sent_width}×{sent_height} 并转成 "
                f"JPEG 后发送）。请直接查看图片内容后继续；同一张图不要重复读取。"
            )
        else:
            summary = _describe_image(info, width, height)
            content = (
                f"已附上图片 {display}（{summary}，{_format_size(size)}）。"
                "请直接查看图片内容后继续；同一张图不要重复读取。"
            )
        caption = f"{display}（{summary}）"
        value: dict[str, JsonValue] = {
            "path": display,
            "media_type": media_type,
            "bytes": size,
            "width": width,
            "height": height,
        }
        if resized_value is not None:
            value["max_edge"] = image_max_edge
            value["resized"] = resized_value
        return ToolOutcome(
            content=content,
            value=value,
            images=[
                ToolImage(
                    path=str(image_path),
                    media_type=sent_media_type,
                    caption=caption,
                )
            ],
        )

    async def read_video(ctx: ToolContext, args: ReadVideoArgs) -> ToolOutcome:
        # 与 read_image 同一条能力闸门：未声明/未开启图片输入就不碰文件、不找 ffmpeg。
        denied = _no_image_input(ctx.capability, "read_video")
        if denied is not None:
            return denied

        target = execution.workspace.resolve(args.path)
        display = execution.workspace.display(target)
        size, head = await _probe_file(target, args.path, "video")

        if size == 0:
            return ToolOutcome(
                content=f"{display} 是空文件，不是可读取的视频。",
                is_error=True,
                code=str(ErrorCode.MEDIA_UNSUPPORTED),
                value={"path": display, "bytes": size},
            )
        if size > video_limit:
            return ToolOutcome(
                content=(
                    f"{display} 有 {_format_size(size)}，超过 read_video 上限 "
                    f"{video_limit_text}。请先裁剪或压缩视频后再读取。"
                ),
                is_error=True,
                code=str(ErrorCode.MEDIA_UNSUPPORTED),
                value={"path": display, "bytes": size, "max_bytes": video_limit},
            )

        # 先用 sniff 初筛：文件头画面/扩展名旁证只用来挡住明显的非视频；
        # 真正的解码能力由 ffprobe/ffmpeg 判定（不认识的新容器不在这里判死）。
        info = sniff_bytes(head, ext=target.suffix)
        if info.kind == "image":
            return ToolOutcome(
                content=f"{display} 是图片，不是视频；请改用 read_image 查看。",
                is_error=True,
                code=str(ErrorCode.MEDIA_UNSUPPORTED),
                value={"path": display, "bytes": size},
            )
        if info.kind != "video":
            detail = info.label or ("文本内容" if info.kind == "text" else "未知二进制内容")
            return ToolOutcome(
                content=(
                    f"{display} 不是 read_video 可读取的视频（文件头识别为：{detail}）。"
                    "read_video 支持 mp4/mov/m4v/webm/mkv/avi/flv 等 ffmpeg 可解码格式；"
                    "按文件头/扩展名初筛，改后缀名不会改变结果。"
                ),
                is_error=True,
                code=str(ErrorCode.MEDIA_UNSUPPORTED),
                value={"path": display, "bytes": size},
            )

        ffmpeg, ffprobe = _find_media_tools()
        if ffmpeg is None or ffprobe is None:
            missing = [
                name for name, path in (("ffmpeg", ffmpeg), ("ffprobe", ffprobe)) if path is None
            ]
            return ToolOutcome(
                content=(
                    f"本机未找到 {'、'.join(missing)}，read_video 无法抽帧。"
                    "请安装 ffmpeg（包含 ffprobe）并确保在 PATH 中后重试；"
                    "也可以先自行把视频转成帧图片，再用 read_image 查看。"
                ),
                is_error=True,
                code=str(ErrorCode.EXEC_FAILED),
                # list[str] 在 JSON 层面就是合法的 JsonValue，只是 list 不变性过不了类型检查。
                value={"missing": cast(JsonValue, missing)},
            )

        duration = await _probe_duration(ffprobe, target)
        if duration is None:
            return ToolOutcome(
                content=(
                    f"无法读取 {display} 的视频时长（ffprobe 未返回有效信息）。"
                    "文件可能已损坏、只有音频流，或不是 ffmpeg 能解码的视频。"
                ),
                is_error=True,
                code=str(ErrorCode.MEDIA_UNSUPPORTED),
                value={"path": display, "bytes": size},
            )

        count = default_video_frames if args.frames is None else int(args.frames)
        count = max(1, min(MAX_VIDEO_FRAMES, count))
        call_dir = frames_root / uuid.uuid4().hex[:16]
        try:
            await asyncio.to_thread(call_dir.mkdir, parents=True, exist_ok=False)
        except OSError as exc:
            raise ExecError(
                f"cannot create frames dir {call_dir}: {type(exc).__name__}: {exc}",
                code=ErrorCode.EXEC_FAILED,
            ) from exc

        images: list[ToolImage] = []
        frame_values: list[JsonValue] = []
        failures: list[str] = []
        for index in range(count):
            # 均匀取每段的中点：避开片头片尾常见的黑场/过场。
            timestamp = duration * (index + 0.5) / count
            # 极短视频（或浮点误差）可能越界：夹在 [0, duration - 0.05] 内。
            timestamp = max(0.0, min(timestamp, max(duration - 0.05, 0.0)))
            output = call_dir / f"frame_{index + 1:02d}.png"
            ok, detail = await _extract_frame(ffmpeg, target, output, timestamp_s=timestamp)
            if not ok:
                failures.append(detail)
                continue
            images.append(
                ToolImage(
                    path=str(output),
                    media_type="image/png",
                    caption=f"{display} 第 {index + 1}/{count} 帧 · {timestamp:.2f}s",
                )
            )
            frame_values.append(
                {
                    "index": index + 1,
                    "timestamp_s": round(timestamp, 3),
                    "path": str(output),
                }
            )

        if not images:
            # 一帧都没抽出来：清掉空目录，把 ffmpeg 的最后一条错误带给模型/用户。
            await asyncio.to_thread(shutil.rmtree, call_dir, ignore_errors=True)
            last_error = next((item for item in reversed(failures) if item), "")
            hint = f"（ffmpeg：{last_error}）" if last_error else ""
            return ToolOutcome(
                content=(
                    f"从 {display} 抽取视频帧失败，未得到任何图片{hint}。"
                    "文件可能没有视频画面（只有音频）、已损坏或编码不受支持。"
                ),
                is_error=True,
                code=str(ErrorCode.MEDIA_UNSUPPORTED),
                value={"path": display, "bytes": size, "duration_s": round(duration, 3)},
            )

        missed = count - len(images)
        note = f"，其中 {missed} 帧在该时间点未取到" if missed else ""
        value: dict[str, JsonValue] = {
            "path": display,
            "bytes": size,
            "duration_s": round(duration, 3),
            "frames_requested": count,
            "frames": frame_values,
        }
        return ToolOutcome(
            content=(
                f"已从视频 {display} 均匀抽取 {len(images)} 帧{note}"
                f"（时长 {duration:.1f}s）。帧图片已附上，请结合时间戳查看画面内容；"
                "同一段视频不要重复读取。"
            ),
            value=value,
            images=images,
        )

    return [
        ToolDefinition(
            name="read_image",
            priority=4,
            category="files",
            always_visible=True,
            description=(
                "查看工作区内的图片文件并把图片附给模型。只支持 png/jpg/jpeg/webp/gif/bmp，"
                f"按文件头识别格式（不看后缀），单张不超过 {image_limit_text}；长边超过 "
                f"{image_max_edge}px 的图会等比缩到 {image_max_edge}px 并转 JPEG 后发送"
                "（需要 Pillow）。不支持 SVG（请先栅格化成 PNG）。"
                "只有当前模型启用图片输入（模型档案「图片输入」/ UA_LLM_IMAGES=1）时可用，"
                "否则返回 LLM_NO_IMAGE_INPUT。每张图约消耗 800–1600 tokens："
                "同一张图不要重复读取，只需要文字时用 read_file。"
            ),
            args_model=ReadImageArgs,
            handler=read_image,
            danger=DangerLevel.READ,
            concurrency_safe=True,
            # 结果文本很短且图片只以路径存在 ToolOutcome.images 里；落盘文本没有意义。
            spillable=False,
            result_policy=ResultPolicy.TEXT,
        ),
        ToolDefinition(
            name="read_video",
            priority=4,
            category="files",
            always_visible=True,
            description=(
                "查看工作区内的视频文件：用本机 ffmpeg 按时间均匀抽取若干帧，把帧图片"
                "附给模型看。支持 mp4/mov/webm/mkv/avi 等 ffmpeg 可解码格式，"
                f"单文件不超过 {video_limit_text}，默认抽 {default_video_frames} 帧"
                f"（可用 frames 指定 1–{MAX_VIDEO_FRAMES} 帧）。只有当前模型启用图片输入"
                "（模型档案「图片输入」/ UA_LLM_IMAGES=1）且本机 PATH 里有 ffmpeg/ffprobe "
                "时可用，否则返回 LLM_NO_IMAGE_INPUT / EXEC_FAILED。每帧约消耗 800–1600 "
                "tokens：帧数越多越贵，同一段视频不要重复读取；只看单张图片时用 read_image。"
            ),
            args_model=ReadVideoArgs,
            handler=read_video,
            danger=DangerLevel.READ,
            # 抽帧要起 ffmpeg 子进程，批量并发会抢 CPU/磁盘；串行执行更可控。
            concurrency_safe=False,
            spillable=False,
            result_policy=ResultPolicy.TEXT,
            timeout_s=120.0,
        ),
    ]


__all__ = [
    "DEFAULT_MAX_IMAGE_BYTES",
    "DEFAULT_MAX_VIDEO_BYTES",
    "DEFAULT_MAX_VIDEO_FRAMES",
    "IMAGE_MAX_EDGE",
    "MAX_VIDEO_FRAMES",
    "ReadImageArgs",
    "ReadVideoArgs",
    "build_media_tools",
]
