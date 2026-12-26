"""语音工具：`text_to_speech`（本地 TTS 落盘）与 `transcribe_audio`（本地 ASR 转文字）。

与 API 的 `/voice/*` 路由共用同一个 `VoiceService`（Runtime 持有，经
`ctx.services["voice"]` 注入）：开关、模型缺失与引擎懒加载规则只有一份。

- `text_to_speech`：合成 WAV 落到工作区 `.ua/audio/` 并返回路径；不把音频字节塞进上下文。
- `transcribe_audio`：原生支持 16-bit PCM WAV（stdlib `wave`，必要时重采样到 16kHz
  单声道）；其它格式先看本机有没有 `ffmpeg`，没有就明确报错（不静默失败）。
"""

from __future__ import annotations

import asyncio
import io
import shutil
import time
import uuid
import wave
from pathlib import Path

from pydantic import BaseModel, Field, field_validator

from universal_agent.kernel.errors import ErrorCode
from universal_agent.kernel.fs import atomic_write_bytes
from universal_agent.model.types import JsonValue
from universal_agent.security.permission import DangerLevel
from universal_agent.tool.execution.local import LocalExecution
from universal_agent.tool.execution.process import spawn_argv, terminate
from universal_agent.tool.types import (
    ActionResult,
    ActionStatus,
    ToolContext,
    ToolDefinition,
    ToolOutcome,
)
from universal_agent.voice.errors import (
    VoiceBadAudioError,
    VoiceUnavailableError,
)
from universal_agent.voice.models import ASR_SAMPLE_RATE
from universal_agent.voice.service import MAX_TTS_CHARS, VoiceService

AUDIO_DIR_REL = ".ua/audio"
# 单条待识别音频上限：整读进内存后还要转 float32（约 2 倍），50 MiB 已约 27 分钟 16k 单声道。
MAX_AUDIO_BYTES = 50 * 1024 * 1024
# 分片喂给识别流，避免一次构造超大的 numpy 数组。
_PCM_CHUNK_BYTES = 64_000
_FFMPEG_TIMEOUT_S = 120.0


class TextToSpeechArgs(BaseModel):
    text: str = Field(
        min_length=1, max_length=MAX_TTS_CHARS, description="要合成语音的文本（中文）"
    )
    filename: str = Field(
        default="", max_length=80, description="可选文件名（仅文件名，不含路径；默认自动生成 .wav）"
    )

    @field_validator("filename")
    @classmethod
    def _clean_filename(cls, value: str) -> str:
        name = value.strip()
        if not name:
            return ""
        if name in {".", ".."} or any(ch in name for ch in "/\\:"):
            raise ValueError("filename 只能是文件名，不能包含路径分隔符")
        if not name.lower().endswith(".wav"):
            name = f"{name}.wav"
        return name


class TranscribeAudioArgs(BaseModel):
    path: str = Field(
        min_length=1,
        description="工作区内的音频文件路径（原生支持 16-bit PCM WAV；其它格式需本机 ffmpeg）",
    )


def _wav_to_pcm16(data: bytes) -> tuple[bytes, float]:
    """WAV → 16kHz 单声道 s16le PCM；返回 (pcm, 原始时长秒)。失败抛 ValueError。"""
    try:
        with wave.open(io.BytesIO(data), "rb") as wav:
            channels = wav.getnchannels()
            width = wav.getsampwidth()
            rate = wav.getframerate()
            frames = wav.getnframes()
            raw = wav.readframes(frames)
    except (wave.Error, EOFError) as exc:
        raise ValueError(f"无法解析 WAV：{exc}") from exc
    if width != 2:
        raise ValueError(f"仅支持 16-bit PCM WAV（当前位深 {width * 8} bit），请先转换格式")
    if channels < 1 or rate <= 0 or not raw:
        raise ValueError("WAV 为空或采样率无效")
    try:
        import numpy as np
    except ImportError as exc:  # pragma: no cover - 语音识别引擎本身依赖 numpy
        raise ValueError("语音识别需要 numpy（pip install numpy）") from exc

    samples = np.frombuffer(raw, dtype="<i2").astype(np.float32)
    if channels > 1:
        usable = len(samples) - (len(samples) % channels)
        samples = samples[:usable].reshape(-1, channels).mean(axis=1)
    duration = float(len(samples)) / float(rate)
    if len(samples) == 0:
        raise ValueError("WAV 没有可用的音频采样")
    if rate != ASR_SAMPLE_RATE:
        target = max(1, round(len(samples) * ASR_SAMPLE_RATE / rate))
        old_x = np.linspace(0.0, 1.0, num=len(samples), endpoint=False)
        new_x = np.linspace(0.0, 1.0, num=target, endpoint=False)
        samples = np.interp(new_x, old_x, samples).astype(np.float32)
    pcm = np.clip(np.rint(samples), -32768, 32767).astype("<i2").tobytes()
    return pcm, duration


async def _ffmpeg_to_pcm16(ffmpeg: str, source: Path) -> bytes:
    """用 ffmpeg 把任意音频解码为 16kHz 单声道 s16le（走 stdout 管道）。"""
    argv = [
        ffmpeg,
        "-hide_banner",
        "-loglevel",
        "error",
        "-nostdin",
        "-i",
        str(source),
        "-ac",
        "1",
        "-ar",
        str(ASR_SAMPLE_RATE),
        "-f",
        "s16le",
        "pipe:1",
    ]
    try:
        proc = await spawn_argv(argv, source.parent)
    except OSError as exc:
        raise ValueError(f"无法启动 ffmpeg：{exc}") from exc
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout=_FFMPEG_TIMEOUT_S)
    except TimeoutError:
        await terminate(proc)
        raise ValueError(f"ffmpeg 转码超时（{_FFMPEG_TIMEOUT_S:g}s）") from None
    except BaseException:  # 取消或其它异常：收尸后原样抛出，不留孤儿进程
        await terminate(proc)
        raise
    if proc.returncode != 0:
        detail = " ".join(err.decode("utf-8", "replace").split())[:300]
        raise ValueError(f"ffmpeg 转码失败（exit {proc.returncode}）：{detail or '未知错误'}")
    return out


async def text_to_speech(ctx: ToolContext, args: TextToSpeechArgs) -> ToolOutcome:
    voice = ctx.optional("voice", VoiceService)
    if voice is None:
        return ToolOutcome(
            content="语音服务不可用（当前运行时未装配语音能力）。",
            is_error=True,
            code=str(ErrorCode.CONFIG_INVALID),
        )
    execution = ctx.optional("execution", LocalExecution)
    if execution is None:
        return ToolOutcome(
            content="执行环境不可用，无法保存合成的语音文件。",
            is_error=True,
            code=str(ErrorCode.CONFIG_INVALID),
        )
    try:
        wav = await asyncio.to_thread(voice.synthesize, args.text)
    except ValueError as exc:
        return ToolOutcome(
            content=f"语音合成参数无效：{exc}",
            is_error=True,
            code=str(ErrorCode.TOOL_INVALID_ARGUMENTS),
        )
    except VoiceUnavailableError as exc:
        return ToolOutcome(
            content=f"语音合成不可用：{exc}",
            is_error=True,
            code=str(ErrorCode.CONFIG_INVALID),
        )
    except Exception as exc:
        return ToolOutcome(
            content=f"语音合成失败：{type(exc).__name__}: {exc}",
            is_error=True,
            code=str(ErrorCode.TOOL_FAILED),
        )

    name = args.filename or (f"tts-{time.strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}.wav")
    rel = f"{AUDIO_DIR_REL}/{name}"
    target = execution.workspace.resolve(rel)

    def _write() -> None:
        target.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_bytes(target, wav)

    try:
        await asyncio.to_thread(_write)
    except OSError as exc:
        return ToolOutcome(
            content=f"写入语音文件失败：{exc}",
            is_error=True,
            code=str(ErrorCode.EXEC_FAILED),
        )
    display = execution.workspace.display(target)
    value: dict[str, JsonValue] = {
        "path": display,
        "bytes": len(wav),
        "chars": len(args.text),
    }
    return ToolOutcome(
        content=(
            f"已合成语音并保存到 {display}（{len(args.text)} 字，{len(wav)} 字节）。"
            "WAV 文件位于工作区内，可直接播放或交给用户。"
        ),
        value=value,
        action=ActionResult(
            status=ActionStatus.SUCCEEDED,
            target=display,
            observed={"bytes": len(wav)},
        ),
    )


async def transcribe_audio(ctx: ToolContext, args: TranscribeAudioArgs) -> ToolOutcome:
    voice = ctx.optional("voice", VoiceService)
    if voice is None:
        return ToolOutcome(
            content="语音服务不可用（当前运行时未装配语音能力）。",
            is_error=True,
            code=str(ErrorCode.CONFIG_INVALID),
        )
    execution = ctx.optional("execution", LocalExecution)
    if execution is None:
        return ToolOutcome(
            content="执行环境不可用，无法读取音频文件。",
            is_error=True,
            code=str(ErrorCode.CONFIG_INVALID),
        )
    target = execution.workspace.resolve(args.path)
    display = execution.workspace.display(target)
    if not target.is_file():
        return ToolOutcome(
            content=f"音频文件不存在：{display}",
            is_error=True,
            code=str(ErrorCode.EXEC_FAILED),
            value={"path": display},
        )
    try:
        size = await asyncio.to_thread(lambda: target.stat().st_size)
        if size <= 0:
            return ToolOutcome(
                content=f"{display} 是空文件，无法识别语音。",
                is_error=True,
                code=str(ErrorCode.MEDIA_UNSUPPORTED),
                value={"path": display, "bytes": size},
            )
        if size > MAX_AUDIO_BYTES:
            return ToolOutcome(
                content=(
                    f"{display} 有 {size} 字节，超过 transcribe_audio 上限 "
                    f"{MAX_AUDIO_BYTES} 字节；请先裁剪或压缩音频。"
                ),
                is_error=True,
                code=str(ErrorCode.MEDIA_UNSUPPORTED),
                value={"path": display, "bytes": size, "max_bytes": MAX_AUDIO_BYTES},
            )
        data = await asyncio.to_thread(target.read_bytes)
    except OSError as exc:
        return ToolOutcome(
            content=f"读取音频文件失败：{type(exc).__name__}: {exc}",
            is_error=True,
            code=str(ErrorCode.EXEC_FAILED),
            value={"path": display},
        )

    is_wav = len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WAVE"
    try:
        if is_wav:
            pcm, duration = await asyncio.to_thread(_wav_to_pcm16, data)
        else:
            ffmpeg = shutil.which("ffmpeg")
            if ffmpeg is None:
                return ToolOutcome(
                    content=(
                        f"{display} 不是 WAV。transcribe_audio 仅原生支持 16-bit PCM WAV，"
                        "其它格式需要本机 ffmpeg 转码；未找到 ffmpeg。"
                        "请安装 ffmpeg（并加入 PATH）后重试，或先把音频转成 16kHz 单声道 WAV。"
                    ),
                    is_error=True,
                    code=str(ErrorCode.MEDIA_UNSUPPORTED),
                    value={"path": display},
                )
            pcm = await _ffmpeg_to_pcm16(ffmpeg, target)
            duration = len(pcm) / float(2 * ASR_SAMPLE_RATE)
    except ValueError as exc:
        return ToolOutcome(
            content=f"无法识别 {display}：{exc}",
            is_error=True,
            code=str(ErrorCode.MEDIA_UNSUPPORTED),
            value={"path": display},
        )
    if not pcm:
        return ToolOutcome(
            content=f"{display} 没有可识别的音频数据。",
            is_error=True,
            code=str(ErrorCode.MEDIA_UNSUPPORTED),
            value={"path": display},
        )

    def _run() -> str:
        stream = voice.open_asr_stream()
        try:
            for start in range(0, len(pcm), _PCM_CHUNK_BYTES):
                stream.feed_pcm16(pcm[start : start + _PCM_CHUNK_BYTES])
            return stream.finalize()
        finally:
            stream.close()

    try:
        text = await asyncio.to_thread(_run)
    except VoiceUnavailableError as exc:
        return ToolOutcome(
            content=f"语音识别不可用：{exc}",
            is_error=True,
            code=str(ErrorCode.CONFIG_INVALID),
            value={"path": display},
        )
    except VoiceBadAudioError as exc:
        return ToolOutcome(
            content=f"音频格式不合法：{exc}",
            is_error=True,
            code=str(ErrorCode.MEDIA_UNSUPPORTED),
            value={"path": display},
        )
    except Exception as exc:
        return ToolOutcome(
            content=f"语音识别失败：{type(exc).__name__}: {exc}",
            is_error=True,
            code=str(ErrorCode.TOOL_FAILED),
            value={"path": display},
        )

    text = (text or "").strip()
    value: dict[str, JsonValue] = {
        "path": display,
        "text": text,
        "chars": len(text),
        "seconds": round(duration, 2),
    }
    if not text:
        return ToolOutcome(
            content=f"未识别到语音内容（{display}，{duration:.1f}s）：可能没有语音或音量过低。",
            value=value,
            action=ActionResult(
                status=ActionStatus.MISMATCH,
                target=display,
                detail="识别结果为空",
            ),
        )
    return ToolOutcome(
        content=f"语音识别结果（{display}，{duration:.1f}s）：\n{text}",
        value=value,
        action=ActionResult(
            status=ActionStatus.SUCCEEDED,
            target=display,
            observed={"chars": len(text)},
        ),
    )


def build_voice_tools() -> list[ToolDefinition]:
    """语音工具；服务经 `ctx.services["voice"]` 注入（缺失时明确报不可用）。"""
    return [
        ToolDefinition(
            name="text_to_speech",
            description=(
                "把文本合成为中文语音（本地 TTS）并保存为工作区内的 WAV 文件，返回文件路径。"
                "需要启用语音并装好 TTS 模型，否则明确报错。"
            ),
            args_model=TextToSpeechArgs,
            handler=text_to_speech,
            danger=DangerLevel.WRITE,
            concurrency_safe=False,
            category="media",
            timeout_s=120.0,
        ),
        ToolDefinition(
            name="transcribe_audio",
            description=(
                "把工作区内的音频转成文字（本地 ASR）。原生支持 16-bit PCM WAV"
                "（自动转 16kHz 单声道），其它格式需要本机 ffmpeg；需要启用语音并装好 ASR 模型。"
            ),
            args_model=TranscribeAudioArgs,
            handler=transcribe_audio,
            danger=DangerLevel.READ,
            concurrency_safe=False,
            category="media",
            timeout_s=180.0,
        ),
    ]


__all__ = [
    "AUDIO_DIR_REL",
    "MAX_AUDIO_BYTES",
    "TextToSpeechArgs",
    "TranscribeAudioArgs",
    "build_voice_tools",
    "text_to_speech",
    "transcribe_audio",
]
