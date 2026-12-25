"""模型辅助内置工具：`translate_text`（翻译）与 `ocr`（图片文字识别）。

两者都复用**当前会话模型**（`ctx.services["llm"]` 的 `LlmRegistry` +
`ctx.services["llm_selection"]` 的会话绑定模型，缺省回落默认模型），不新增任何外部配置：

- `translate_text`：纯文本翻译，只返回译文。
- `ocr`：本地读图 → 以 `ImageBlock` 随请求交给模型。必须同时满足模型能力声明
  `image_input is True`（模型档案「图片输入」/ `UA_LLM_IMAGES=1`）与工作区内图片可读；
  否则明确返回 `LLM_NO_IMAGE_INPUT` / `MEDIA_UNSUPPORTED`（fail-closed，不猜）。

图片格式白名单与文件头嗅探直接复用 `media.py`（与 `read_image` 同一套判定），
避免 OCR 与看图工具对"什么算图片"出现两套口径。
"""

from __future__ import annotations

import asyncio
import base64
from pathlib import Path

from pydantic import BaseModel, Field

from universal_agent.kernel.errors import ConfigError, ErrorCode, LlmError
from universal_agent.model.fold import fold_chunks
from universal_agent.model.registry import (
    LlmRegistry,
    ModelCapability,
    ModelSelection,
)
from universal_agent.model.types import (
    FinishReason,
    ImageBlock,
    JsonValue,
    ReasoningBlock,
    SystemMessage,
    TextBlock,
    UserMessage,
)
from universal_agent.security.permission import DangerLevel
from universal_agent.tool.definitions.media import (
    DEFAULT_MAX_IMAGE_BYTES,
    _image_media_type,
    _looks_like_svg,
)
from universal_agent.tool.execution.local import LocalExecution
from universal_agent.tool.execution.sniff import PROBE_BYTES
from universal_agent.tool.types import (
    ToolContext,
    ToolDefinition,
    ToolOutcome,
)

# 单次翻译文本上限：超过应让调用方分段，避免一次请求把上下文窗口吃满。
MAX_TRANSLATE_CHARS = 20_000
MAX_OCR_PROMPT_CHARS = 500

_TRANSLATE_SYSTEM = (
    "你是专业翻译。只输出译文：不要解释、不要加引号、不要复述原文。"
    "保持原文的段落、换行、列表与代码片段格式；专有名词按通用译法，"
    "原文中的数字与单位不要改动。"
)
_OCR_SYSTEM = (
    "你是 OCR 助手。逐字提取图片中的文字，保持原有阅读顺序与大致排版"
    "（段落换行、表格按行输出）。不要翻译、不要解释、不要补写图中没有的内容；"
    "看不清的字用 [?] 标注。只输出识别出的文字。"
)


class TranslateTextArgs(BaseModel):
    text: str = Field(min_length=1, max_length=MAX_TRANSLATE_CHARS, description="待翻译文本")
    target: str = Field(
        min_length=1,
        max_length=40,
        description="目标语言（如 中文 / 英文 / 日文，或语言代码 zh / en / ja）",
    )
    source: str = Field(
        default="",
        max_length=40,
        description="可选源语言；留空由模型自动识别",
    )


class OcrArgs(BaseModel):
    path: str = Field(
        min_length=1,
        description="工作区内的图片路径（png/jpg/jpeg/webp/gif/bmp，按文件头识别）",
    )
    prompt: str = Field(
        default="",
        max_length=MAX_OCR_PROMPT_CHARS,
        description="可选额外要求（如「只提取表格」）；留空识别全部文字",
    )


def _error(
    code: ErrorCode,
    message: str,
    *,
    value: dict[str, JsonValue] | None = None,
) -> ToolOutcome:
    return ToolOutcome(content=message, is_error=True, code=str(code), value=value)


def _no_image_input(capability: ModelCapability | None) -> ToolOutcome | None:
    """当前模型不能看图时返回失败结果；能力明确开启（True）才放行（fail-closed）。"""
    if capability is not None and capability.image_input is True:
        return None
    if capability is None or capability.image_input is None:
        reason = "无法确认当前模型支持图片输入（模型能力未声明）"
    else:
        reason = "当前模型未启用图片输入"
    return _error(
        ErrorCode.LLM_NO_IMAGE_INPUT,
        f"{reason}，ocr 不能把图片交给它识别。"
        "请在模型档案中打开「图片输入」开关（或设置 UA_LLM_IMAGES=1）后重试。",
    )


async def _ask_model(
    ctx: ToolContext,
    *,
    action: str,
    system: str,
    content: list[TextBlock | ImageBlock],
    value: dict[str, JsonValue],
) -> tuple[str | None, ToolOutcome | None]:
    """用当前会话模型做一次单轮请求，返回 `(正文, 失败结果)` 二选一。"""
    llm = ctx.optional("llm", LlmRegistry)
    if llm is None:
        return None, _error(
            ErrorCode.CONFIG_INVALID,
            f"{action}不可用：当前运行时未装配模型服务。",
            value=value,
        )
    selection = ctx.optional("llm_selection", ModelSelection)
    try:
        spec = llm.prepare(selection)
        adapter = llm.adapter_for(spec.provider)
        request = llm.build_request(
            spec,
            [
                SystemMessage(content=[TextBlock(text=system)]),
                UserMessage(content=content),
            ],
            session_id=ctx.session_id,
        )
    except ConfigError as exc:
        return None, _error(
            ErrorCode.CONFIG_INVALID,
            f"{action}不可用：{exc.message}",
            value=value,
        )
    except Exception as exc:
        return None, _error(
            ErrorCode.TOOL_FAILED,
            f"{action}失败：{type(exc).__name__}: {exc}",
            value=value,
        )

    meta: dict[str, JsonValue] = {
        **value,
        "provider": spec.provider,
        "model": spec.model,
    }
    try:
        folded = fold_chunks([chunk async for chunk in adapter.stream(request, cancel=ctx.cancel)])
    except LlmError as exc:
        return None, _error(exc.code, f"{action}失败：{exc.message}", value=meta)
    except Exception as exc:
        return None, _error(
            ErrorCode.TOOL_FAILED,
            f"{action}失败：{type(exc).__name__}: {exc}",
            value=meta,
        )

    if folded.error is not None:
        raw_code = folded.error.code
        try:
            code = ErrorCode(raw_code)
        except ValueError:
            code = ErrorCode.LLM_BAD_RESPONSE
        return None, _error(
            code,
            f"{action}失败：模型返回错误（{folded.error.code}）：{folded.error.message}",
            value=meta,
        )

    text = "".join(
        block.text for block in folded.message.content if isinstance(block, TextBlock)
    ).strip()
    if not text:
        reasoning = "".join(
            block.text for block in folded.message.content if isinstance(block, ReasoningBlock)
        )
        if folded.finish is FinishReason.MAX_TOKENS:
            message = (
                f"{action}失败：模型输出被 max_tokens 截断（正文为空，"
                f"思维链 {len(reasoning)} 字），请调大输出上限或缩短输入。"
            )
        else:
            message = f"{action}失败：模型没有返回任何正文内容。"
        return None, _error(ErrorCode.LLM_BAD_RESPONSE, message, value=meta)
    return text, None


async def translate_text(ctx: ToolContext, args: TranslateTextArgs) -> ToolOutcome:
    source = args.source.strip()
    target = args.target.strip()
    lines: list[str] = []
    if source:
        lines.append(f"源语言：{source}")
    lines.append(f"目标语言：{target}")
    lines.extend(["", "待翻译文本：", args.text])
    text, failed = await _ask_model(
        ctx,
        action="翻译",
        system=_TRANSLATE_SYSTEM,
        content=[TextBlock(text="\n".join(lines))],
        value={"target": target, "source": source, "chars": len(args.text)},
    )
    if failed is not None:
        return failed
    assert text is not None
    return ToolOutcome(
        content=f"翻译结果（→ {target}）：\n{text}",
        value={
            "translation": text,
            "target": target,
            "source": source,
            "chars": len(text),
        },
    )


def _probe_image(target: Path) -> tuple[int, bytes]:
    if target.is_dir():
        # 显式判目录：Windows 上 open(目录) 抛 PermissionError，会落到通用 OSError 分支。
        raise IsADirectoryError(str(target))
    stat = target.stat()
    with target.open("rb") as fh:
        head = fh.read(PROBE_BYTES)
    return stat.st_size, head


async def ocr(ctx: ToolContext, args: OcrArgs) -> ToolOutcome:
    denied = _no_image_input(ctx.capability)
    if denied is not None:
        return denied
    execution = ctx.optional("execution", LocalExecution)
    if execution is None:
        return _error(ErrorCode.CONFIG_INVALID, "执行环境不可用，无法读取图片。")
    target = execution.workspace.resolve(args.path)
    display = execution.workspace.display(target)
    try:
        size, head = await asyncio.to_thread(_probe_image, target)
    except FileNotFoundError:
        return _error(
            ErrorCode.EXEC_FAILED,
            f"图片不存在：{display}",
            value={"path": display},
        )
    except IsADirectoryError:
        return _error(
            ErrorCode.EXEC_FAILED,
            f"{display} 是目录，不是图片文件。",
            value={"path": display},
        )
    except OSError as exc:
        return _error(
            ErrorCode.EXEC_FAILED,
            f"读取图片失败：{type(exc).__name__}: {exc}",
            value={"path": display},
        )

    if size <= 0:
        return _error(
            ErrorCode.MEDIA_UNSUPPORTED,
            f"{display} 是空文件，不是可识别的图片。",
            value={"path": display, "bytes": size},
        )
    if size > DEFAULT_MAX_IMAGE_BYTES:
        return _error(
            ErrorCode.MEDIA_UNSUPPORTED,
            f"{display} 有 {size} 字节，超过 ocr 上限 {DEFAULT_MAX_IMAGE_BYTES} 字节；"
            "请先缩小或压缩图片后再重试。",
            value={"path": display, "bytes": size, "max_bytes": DEFAULT_MAX_IMAGE_BYTES},
        )
    media_type = _image_media_type(head)
    if media_type is None:
        if _looks_like_svg(target.suffix, head):
            return _error(
                ErrorCode.MEDIA_UNSUPPORTED,
                f"{display} 是 SVG 矢量图，ocr 不支持直接识别；请先栅格化成 PNG 再试。",
                value={"path": display},
            )
        return _error(
            ErrorCode.MEDIA_UNSUPPORTED,
            f"{display} 不是支持的图片格式（仅支持 png/jpg/jpeg/webp/gif/bmp，按文件头识别）。",
            value={"path": display},
        )

    try:
        raw = await asyncio.to_thread(target.read_bytes)
    except OSError as exc:
        return _error(
            ErrorCode.EXEC_FAILED,
            f"读取图片失败：{type(exc).__name__}: {exc}",
            value={"path": display},
        )

    extra = args.prompt.strip()
    instruction = (
        "请识别这张图片中的全部文字。"
        if not extra
        else f"请识别这张图片中的文字。额外要求：{extra}"
    )
    blocks: list[TextBlock | ImageBlock] = [
        ImageBlock(media_type=media_type, data_base64=base64.b64encode(raw).decode("ascii")),
        TextBlock(text=instruction),
    ]
    text, failed = await _ask_model(
        ctx,
        action="图片文字识别",
        system=_OCR_SYSTEM,
        content=blocks,
        value={"path": display, "bytes": size},
    )
    if failed is not None:
        return failed
    assert text is not None
    return ToolOutcome(
        content=f"识别结果（{display}）：\n{text}",
        value={
            "path": display,
            "text": text,
            "chars": len(text),
            "media_type": media_type,
        },
    )


def build_llm_media_tools() -> list[ToolDefinition]:
    """翻译 / OCR 工具；模型经 `ctx.services["llm"]` 注入（缺失时明确报不可用）。"""
    return [
        ToolDefinition(
            name="translate_text",
            description=(
                "用当前会话模型翻译文本，只返回译文。支持指定目标语言与可选源语言；"
                "长文本请分段，单次上限 20000 字。"
            ),
            args_model=TranslateTextArgs,
            handler=translate_text,
            danger=DangerLevel.READ,
            concurrency_safe=True,
            category="media",
            timeout_s=120.0,
        ),
        ToolDefinition(
            name="ocr",
            description=(
                "识别工作区内图片中的文字（复用当前会话模型）。仅当模型启用图片输入"
                "（模型档案「图片输入」/ UA_LLM_IMAGES=1）时可用，否则返回 "
                f"LLM_NO_IMAGE_INPUT。支持 png/jpg/jpeg/webp/gif/bmp（按文件头），"
                f"单张不超过 {DEFAULT_MAX_IMAGE_BYTES // (1024 * 1024)} MB。"
            ),
            args_model=OcrArgs,
            handler=ocr,
            danger=DangerLevel.READ,
            concurrency_safe=True,
            category="media",
            timeout_s=120.0,
        ),
    ]


__all__ = [
    "MAX_OCR_PROMPT_CHARS",
    "MAX_TRANSLATE_CHARS",
    "OcrArgs",
    "TranslateTextArgs",
    "build_llm_media_tools",
    "ocr",
    "translate_text",
]
