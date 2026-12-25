"""P2-3 模型辅助工具：translate_text 与 ocr（复用当前会话模型）。

覆盖：参数与返回契约、会话绑定模型优先于默认模型、未装配/未配置的明确报错、
ocr 的图片输入能力门禁（fail-closed）、图片文件校验（格式/大小/SVG/越界）、
模型错误与流内错误码映射、输出截断或为空时的 LLM_BAD_RESPONSE。
"""

from __future__ import annotations

import base64
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from fakes.fake_llm import FakeLlm, text_stream
from universal_agent.kernel.errors import ErrorCode, LlmError
from universal_agent.model.registry import (
    LlmRegistry,
    ModelCapability,
    ModelSelection,
)
from universal_agent.model.types import (
    BlockEnd,
    BlockStart,
    FinishChunk,
    FinishReason,
    ImageBlock,
    LlmErrorInfo,
    ReasoningDelta,
    SystemMessage,
    TextBlock,
    UserMessage,
)
from universal_agent.security.permission import DangerLevel
from universal_agent.tool.definitions import llm_media as llm_media_module
from universal_agent.tool.definitions.llm_media import (
    MAX_TRANSLATE_CHARS,
    OcrArgs,
    TranslateTextArgs,
    build_llm_media_tools,
)
from universal_agent.tool.execution.local import ExecError, LocalExecution, Workspace
from universal_agent.tool.types import ToolContext

PNG_HEAD = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
JPEG_HEAD = b"\xff\xd8\xff\xe0" + b"\x00" * 32


def _registry(
    script: list[Any],
    *,
    image_input: bool | None = True,
    model: str = "text-model",
) -> tuple[LlmRegistry, FakeLlm]:
    fake = FakeLlm(script)
    registry = LlmRegistry()
    registry.register(
        fake,
        name="fake",
        make_default=ModelSelection(
            provider="fake",
            model=model,
            capability=ModelCapability(image_input=image_input),
        ),
    )
    return registry, fake


def _workspace(tmp_path: Path) -> tuple[Path, LocalExecution]:
    root = tmp_path / "ws"
    root.mkdir()
    return root, LocalExecution(Workspace(root))


def _tools() -> dict[str, Any]:
    return {tool.name: tool for tool in build_llm_media_tools()}


def _ctx(
    *,
    registry: LlmRegistry | None = None,
    execution: LocalExecution | None = None,
    capability: ModelCapability | None = None,
    selection: ModelSelection | None = None,
) -> ToolContext:
    services: dict[str, object] = {}
    if registry is not None:
        services["llm"] = registry
    if execution is not None:
        services["execution"] = execution
    if selection is not None:
        services["llm_selection"] = selection
    return ToolContext(
        session_id="s_llm_media",
        turn=0,
        step=0,
        services=services,
        capability=capability,
    )


# ---------------------------------------------------------------- 元数据


def test_llm_media_tool_metadata() -> None:
    tools = _tools()
    assert set(tools) == {"translate_text", "ocr"}
    for name in ("translate_text", "ocr"):
        assert tools[name].danger is DangerLevel.READ
        assert tools[name].concurrency_safe is True
        assert tools[name].category == "media"
    assert "LLM_NO_IMAGE_INPUT" in tools["ocr"].description
    assert "20000" in tools["translate_text"].description


def test_llm_media_arg_limits() -> None:
    with pytest.raises(ValidationError):
        TranslateTextArgs(text="x" * (MAX_TRANSLATE_CHARS + 1), target="英文")
    with pytest.raises(ValidationError):
        TranslateTextArgs(text="", target="英文")
    with pytest.raises(ValidationError):
        TranslateTextArgs(text="hi", target="")
    with pytest.raises(ValidationError):
        OcrArgs(path="a.png", prompt="x" * 501)


# ---------------------------------------------------------------- translate_text


@pytest.mark.asyncio
async def test_translate_text_round_trip_reaches_model() -> None:
    registry, fake = _registry([text_stream("Hello, world")])
    tool = _tools()["translate_text"]
    outcome = await tool.handler(
        _ctx(registry=registry),
        tool.args_model(text="你好，世界", target="英文", source="中文"),
    )

    assert outcome.is_error is not True
    assert outcome.code is None
    assert outcome.value == {
        "translation": "Hello, world",
        "target": "英文",
        "source": "中文",
        "chars": 12,
    }
    assert "翻译结果（→ 英文）" in outcome.content
    assert "Hello, world" in outcome.content

    request = fake.requests[0]
    assert request.model == "text-model"
    system, user = request.messages
    assert isinstance(system, SystemMessage)
    assert "专业翻译" in system.text
    assert isinstance(user, UserMessage)
    user_text = user.text
    assert "源语言：中文" in user_text
    assert "目标语言：英文" in user_text
    assert "待翻译文本：\n你好，世界" in user_text


@pytest.mark.asyncio
async def test_translate_text_prefers_session_bound_selection() -> None:
    registry, fake = _registry([text_stream("Bonjour")], model="default-model")
    bound = ModelSelection(provider="fake", model="session-model", params={"temperature": 0.2})
    tool = _tools()["translate_text"]
    outcome = await tool.handler(
        _ctx(registry=registry, selection=bound),
        tool.args_model(text="你好", target="法文"),
    )

    assert outcome.is_error is not True
    assert fake.requests[0].model == "session-model"
    assert fake.requests[0].temperature == 0.2
    # 未指定源语言时不出现"源语言："行
    user = fake.requests[0].messages[1]
    assert isinstance(user, UserMessage)
    assert "源语言：" not in user.text


@pytest.mark.asyncio
async def test_translate_text_missing_llm_or_default_model() -> None:
    tool = _tools()["translate_text"]
    missing = await tool.handler(_ctx(), tool.args_model(text="你好", target="英文"))
    assert missing.is_error is True
    assert missing.code == str(ErrorCode.CONFIG_INVALID)
    assert "未装配模型服务" in missing.content

    no_default = LlmRegistry()
    unconfigured = await tool.handler(
        _ctx(registry=no_default), tool.args_model(text="你好", target="英文")
    )
    assert unconfigured.is_error is True
    assert unconfigured.code == str(ErrorCode.CONFIG_INVALID)
    assert "不可用" in unconfigured.content


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("script", "expected", "needle"),
    [
        (
            [LlmError("网关 500", code=ErrorCode.LLM_HTTP_ERROR)],
            ErrorCode.LLM_HTTP_ERROR,
            "网关 500",
        ),
        (
            [RuntimeError("boom")],
            ErrorCode.TOOL_FAILED,
            "boom",
        ),
        (
            [
                [
                    FinishChunk(
                        reason=FinishReason.ERROR,
                        error=LlmErrorInfo(code="LLM_RATE_LIMITED", message="限流"),
                    )
                ]
            ],
            ErrorCode.LLM_RATE_LIMITED,
            "限流",
        ),
        (
            [
                [
                    FinishChunk(
                        reason=FinishReason.ERROR,
                        error=LlmErrorInfo(code="weird_code", message="未知错误"),
                    )
                ]
            ],
            ErrorCode.LLM_BAD_RESPONSE,
            "未知错误",
        ),
        (
            [text_stream("   ")],
            ErrorCode.LLM_BAD_RESPONSE,
            "没有返回任何正文",
        ),
        (
            [
                [
                    BlockStart(index=0, kind="reasoning"),
                    ReasoningDelta(index=0, text="只有思维链"),
                    BlockEnd(index=0),
                    FinishChunk(reason=FinishReason.MAX_TOKENS),
                ]
            ],
            ErrorCode.LLM_BAD_RESPONSE,
            "max_tokens",
        ),
    ],
    ids=[
        "llm-error",
        "runtime",
        "stream-error-known",
        "stream-error-unknown",
        "empty",
        "truncated",
    ],
)
async def test_translate_text_maps_model_errors(
    script: list[Any], expected: ErrorCode, needle: str
) -> None:
    registry, _fake = _registry(script)
    tool = _tools()["translate_text"]
    outcome = await tool.handler(
        _ctx(registry=registry), tool.args_model(text="你好", target="英文")
    )
    assert outcome.is_error is True
    assert outcome.code == str(expected)
    assert "翻译失败" in outcome.content
    assert needle in outcome.content
    assert outcome.value is not None
    assert outcome.value["model"] == "text-model"
    assert outcome.value["provider"] == "fake"


# ---------------------------------------------------------------- ocr


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "capability",
    [None, ModelCapability(), ModelCapability(image_input=False)],
    ids=["unknown-context", "undeclared", "disabled"],
)
async def test_ocr_requires_image_input_capability(
    tmp_path: Path, capability: ModelCapability | None
) -> None:
    root, execution = _workspace(tmp_path)
    (root / "pic.png").write_bytes(PNG_HEAD)
    registry, fake = _registry([text_stream("不应被调用")], image_input=True)
    tool = _tools()["ocr"]
    outcome = await tool.handler(
        _ctx(registry=registry, execution=execution, capability=capability),
        tool.args_model(path="pic.png"),
    )
    assert outcome.is_error is True
    assert outcome.code == str(ErrorCode.LLM_NO_IMAGE_INPUT)
    assert "图片输入" in outcome.content
    assert fake.requests == []


@pytest.mark.asyncio
async def test_ocr_sends_image_block_and_returns_text(tmp_path: Path) -> None:
    root, execution = _workspace(tmp_path)
    (root / "pic.png").write_bytes(PNG_HEAD)
    registry, fake = _registry([text_stream("图片上的文字")])
    tool = _tools()["ocr"]
    outcome = await tool.handler(
        _ctx(
            registry=registry,
            execution=execution,
            capability=ModelCapability(image_input=True),
        ),
        tool.args_model(path="pic.png", prompt="只提取表格"),
    )

    assert outcome.is_error is not True
    assert outcome.code is None
    assert outcome.value == {
        "path": "pic.png",
        "text": "图片上的文字",
        "chars": 6,
        "media_type": "image/png",
    }
    assert "识别结果（pic.png）" in outcome.content
    assert "图片上的文字" in outcome.content

    request = fake.requests[0]
    system, user = request.messages
    assert isinstance(system, SystemMessage)
    assert "OCR" in system.text
    assert isinstance(user, UserMessage)
    image_block, text_block = user.content
    assert isinstance(image_block, ImageBlock)
    assert image_block.media_type == "image/png"
    assert image_block.data_base64 is not None
    assert base64.b64decode(image_block.data_base64) == PNG_HEAD
    assert isinstance(text_block, TextBlock)
    assert "额外要求：只提取表格" in text_block.text


@pytest.mark.asyncio
async def test_ocr_recognizes_jpeg_and_default_instruction(tmp_path: Path) -> None:
    root, execution = _workspace(tmp_path)
    (root / "photo.jpg").write_bytes(JPEG_HEAD)
    registry, fake = _registry([text_stream("JPEG 文字")])
    tool = _tools()["ocr"]
    outcome = await tool.handler(
        _ctx(
            registry=registry,
            execution=execution,
            capability=ModelCapability(image_input=True),
        ),
        tool.args_model(path="photo.jpg"),
    )
    assert outcome.is_error is not True
    assert outcome.value["media_type"] == "image/jpeg"
    user = fake.requests[0].messages[1]
    assert isinstance(user, UserMessage)
    assert isinstance(user.content[0], ImageBlock)
    assert user.content[0].media_type == "image/jpeg"
    instruction = user.content[1]
    assert isinstance(instruction, TextBlock)
    assert instruction.text == "请识别这张图片中的全部文字。"


@pytest.mark.asyncio
async def test_ocr_missing_services_and_files(tmp_path: Path) -> None:
    root, execution = _workspace(tmp_path)
    tool = _tools()["ocr"]
    capable = ModelCapability(image_input=True)

    no_exec = await tool.handler(
        _ctx(registry=_registry([], image_input=True)[0], capability=capable),
        tool.args_model(path="pic.png"),
    )
    assert no_exec.is_error is True
    assert no_exec.code == str(ErrorCode.CONFIG_INVALID)
    assert "执行环境不可用" in no_exec.content

    missing = await tool.handler(
        _ctx(execution=execution, capability=capable),
        tool.args_model(path="nope.png"),
    )
    assert missing.is_error is True
    assert missing.code == str(ErrorCode.EXEC_FAILED)
    assert "图片不存在" in missing.content

    directory = await tool.handler(
        _ctx(execution=execution, capability=capable),
        tool.args_model(path="."),
    )
    assert directory.is_error is True
    assert directory.code == str(ErrorCode.EXEC_FAILED)
    assert "目录" in directory.content

    (root / "pic.png").write_bytes(PNG_HEAD)
    registry, fake = _registry([text_stream("不应被调用")], image_input=True)
    no_llm = await tool.handler(
        _ctx(execution=execution, capability=capable),
        tool.args_model(path="pic.png"),
    )
    assert no_llm.is_error is True
    assert no_llm.code == str(ErrorCode.CONFIG_INVALID)
    assert "未装配模型服务" in no_llm.content

    with pytest.raises(ExecError) as excinfo:
        await tool.handler(
            _ctx(registry=registry, execution=execution, capability=capable),
            tool.args_model(path="../outside.png"),
        )
    assert excinfo.value.code is ErrorCode.EXEC_PATH_ESCAPE
    assert fake.requests == []


@pytest.mark.asyncio
async def test_ocr_rejects_bad_image_formats(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, execution = _workspace(tmp_path)
    registry, fake = _registry([text_stream("不应被调用")], image_input=True)
    tool = _tools()["ocr"]
    ctx = _ctx(registry=registry, execution=execution, capability=ModelCapability(image_input=True))

    (root / "empty.png").write_bytes(b"")
    empty = await tool.handler(ctx, tool.args_model(path="empty.png"))
    assert empty.is_error is True
    assert empty.code == str(ErrorCode.MEDIA_UNSUPPORTED)
    assert "空文件" in empty.content

    (root / "note.txt").write_bytes(b"hello world")
    text = await tool.handler(ctx, tool.args_model(path="note.txt"))
    assert text.is_error is True
    assert text.code == str(ErrorCode.MEDIA_UNSUPPORTED)
    assert "不是支持的图片格式" in text.content

    (root / "drawing.svg").write_text(
        "<svg xmlns='http://www.w3.org/2000/svg'></svg>", encoding="utf-8"
    )
    svg = await tool.handler(ctx, tool.args_model(path="drawing.svg"))
    assert svg.is_error is True
    assert svg.code == str(ErrorCode.MEDIA_UNSUPPORTED)
    assert "SVG" in svg.content

    (root / "big.png").write_bytes(PNG_HEAD)
    monkeypatch.setattr(llm_media_module, "DEFAULT_MAX_IMAGE_BYTES", 10)
    big = await tool.handler(ctx, tool.args_model(path="big.png"))
    assert big.is_error is True
    assert big.code == str(ErrorCode.MEDIA_UNSUPPORTED)
    assert "超过 ocr 上限" in big.content
    assert fake.requests == []


@pytest.mark.asyncio
async def test_ocr_maps_model_errors(tmp_path: Path) -> None:
    root, execution = _workspace(tmp_path)
    (root / "pic.png").write_bytes(PNG_HEAD)
    registry, _fake = _registry([LlmError("额度不足", code=ErrorCode.LLM_AUTH)], image_input=True)
    tool = _tools()["ocr"]
    outcome = await tool.handler(
        _ctx(
            registry=registry,
            execution=execution,
            capability=ModelCapability(image_input=True),
        ),
        tool.args_model(path="pic.png"),
    )
    assert outcome.is_error is True
    assert outcome.code == str(ErrorCode.LLM_AUTH)
    assert "图片文字识别失败" in outcome.content
    assert "额度不足" in outcome.content
    assert outcome.value["path"] == "pic.png"
    assert outcome.value["model"] == "text-model"
