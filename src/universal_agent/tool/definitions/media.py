"""媒体类内置工具：把工作区里的图片交给模型看。

`read_file` 读到图片只能返回一段"这是二进制、不是文本"的说明——A02 的嗅探闸门
故意不让乱码进上下文。模型要真正"看懂"一张截图/图表/照片，需要走图片多模态链路：

    read_image → ToolOutcome.images（只存绝对路径）
              → Agent Loop `_image_blocks`（path → file:// URL）
              → openai_compat `_image_url`（发请求那一刻读文件转 data URL）

本模块只负责第一步：路径校验（工作区监狱）→ 大小与格式校验（**按文件头，不看后缀**）
→ 当前模型是否真的启用图片输入（`ToolContext.capability.image_input`，fail-closed）
→ 返回 `ToolImage`。不在这里编码、不在这里调模型。
"""

from __future__ import annotations

import asyncio
import struct

from pydantic import BaseModel, Field

from universal_agent.kernel.errors import ErrorCode
from universal_agent.model.types import JsonValue
from universal_agent.security.permission import DangerLevel
from universal_agent.tool.execution.local import (
    ExecError,
    LocalExecution,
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


class ReadImageArgs(BaseModel):
    path: str = Field(description="相对工作区根目录的图片路径（png/jpg/jpeg/webp/gif/bmp）")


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


def _describe_image(info: BinaryInfo, width: int | None, height: int | None) -> str:
    parts = [info.label or "图片"]
    if width and height:
        parts.append(f"{width}×{height}")
    return "，".join(parts)


def build_media_tools(
    execution: LocalExecution,
    *,
    max_image_bytes: int = DEFAULT_MAX_IMAGE_BYTES,
) -> list[ToolDefinition]:
    limit = max(1, int(max_image_bytes))
    limit_text = _format_size(limit)

    async def read_image(ctx: ToolContext, args: ReadImageArgs) -> ToolOutcome:
        # 先判模型能力再碰文件：模型看不了图时，读文件、探格式都没有意义。
        # 未知（None）同样按不可用处理——不猜，避免把图发给纯文本模型白花 token
        # 或换来一个 400。
        capability = ctx.capability
        if capability is None or capability.image_input is None:
            return ToolOutcome(
                content=(
                    "无法确认当前模型支持图片输入（模型能力未声明），read_image 未执行。"
                    "请在模型档案中打开「图片输入」开关（或设置 UA_LLM_IMAGES=1）后重试；"
                    "不要改用 read_file 读图片，它只会返回二进制说明。"
                ),
                is_error=True,
                code=str(ErrorCode.LLM_NO_IMAGE_INPUT),
            )
        if capability.image_input is not True:
            return ToolOutcome(
                content=(
                    "当前模型未启用图片输入，read_image 不能把图片交给它看。"
                    "请在模型档案中打开「图片输入」开关（或设置 UA_LLM_IMAGES=1）后重试；"
                    "不要改用 read_file 读图片，它只会返回二进制说明。"
                ),
                is_error=True,
                code=str(ErrorCode.LLM_NO_IMAGE_INPUT),
            )

        # 路径监狱：绝对路径也先 resolve 再判是否在工作区内（符号链接/.. 无法绕过）。
        target = execution.workspace.resolve(args.path)
        display = execution.workspace.display(target)

        def _probe() -> tuple[int, bytes]:
            stat = target.stat()
            with target.open("rb") as fh:
                head = fh.read(PROBE_BYTES)
            return stat.st_size, head

        try:
            size, head = await asyncio.to_thread(_probe)
        except FileNotFoundError:
            raise ExecError(
                f"image not found: {args.path}",
                code=ErrorCode.EXEC_FAILED,
                details={"path": args.path},
            ) from None
        except IsADirectoryError:
            raise ExecError(
                f"is a directory: {args.path}",
                code=ErrorCode.EXEC_FAILED,
                details={"path": args.path},
            ) from None
        except OSError as exc:
            raise ExecError(
                f"cannot read image {args.path}: {type(exc).__name__}: {exc}",
                code=ErrorCode.EXEC_FAILED,
                details={"path": args.path},
            ) from exc

        if size == 0:
            return ToolOutcome(
                content=f"{display} 是空文件，不是可读取的图片。",
                is_error=True,
                code=str(ErrorCode.MEDIA_UNSUPPORTED),
                value={"path": display, "bytes": size},
            )
        if size > limit:
            return ToolOutcome(
                content=(
                    f"{display} 有 {_format_size(size)}，超过 read_image 上限 "
                    f"{limit_text}。请先缩小或压缩图片后再读取。"
                ),
                is_error=True,
                code=str(ErrorCode.MEDIA_UNSUPPORTED),
                value={"path": display, "bytes": size, "max_bytes": limit},
            )

        media_type = _image_media_type(head)
        info = sniff_bytes(head, ext=target.suffix)
        if media_type is None:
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
        summary = _describe_image(info, width, height)
        caption = f"{display}（{summary}，{_format_size(size)}）"
        value: dict[str, JsonValue] = {
            "path": display,
            "media_type": media_type,
            "bytes": size,
            "width": width,
            "height": height,
        }
        return ToolOutcome(
            content=(
                f"已附上图片 {display}（{summary}，{_format_size(size)}）。"
                "请直接查看图片内容后继续；同一张图不要重复读取。"
            ),
            value=value,
            images=[
                ToolImage(
                    path=str(target),
                    media_type=media_type,
                    caption=caption,
                )
            ],
        )

    return [
        ToolDefinition(
            name="read_image",
            priority=4,
            category="files",
            always_visible=True,
            description=(
                "查看工作区内的图片文件并把图片附给模型。只支持 png/jpg/jpeg/webp/gif/bmp，"
                f"按文件头识别格式（不看后缀），单张不超过 {limit_text}。"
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
        )
    ]


__all__ = ["DEFAULT_MAX_IMAGE_BYTES", "ReadImageArgs", "build_media_tools"]
