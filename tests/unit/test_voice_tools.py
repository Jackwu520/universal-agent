"""P2-3 语音工具：text_to_speech（本地 TTS 落盘）与 transcribe_audio（本地 ASR）。

用 `VoiceService` 的子类替身：真实引擎需要 sherpa_onnx 与模型文件，测试只验证
工具层的参数校验、格式识别（WAV 重采样 / 非 WAV 需要 ffmpeg）、落盘布局与
错误码映射，不触碰真实引擎。
"""

from __future__ import annotations

import io
import os
import wave
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from universal_agent.config.settings import Settings
from universal_agent.kernel.errors import ErrorCode
from universal_agent.security.permission import DangerLevel, PermissionMode
from universal_agent.tool.execution.local import ExecError, LocalExecution, Workspace
from universal_agent.tool.types import ActionStatus, ToolContext
from universal_agent.voice.errors import VoiceBadAudioError, VoiceUnavailableError
from universal_agent.voice.service import MAX_TTS_CHARS, VoiceService
from universal_agent.voice.tools import (
    AUDIO_DIR_REL,
    TextToSpeechArgs,
    build_voice_tools,
)

WAV_BYTES = b"RIFF\x24\x00\x00\x00WAVEfmt " + b"\x00" * 32


class _FakeStream:
    def __init__(self, text: str, *, feed_error: Exception | None = None) -> None:
        self._text = text
        self._feed_error = feed_error
        self.feeds: list[bytes] = []
        self.closed = False
        self.finalized = False

    def feed_pcm16(self, pcm: bytes) -> None:
        if self._feed_error is not None:
            raise self._feed_error
        self.feeds.append(bytes(pcm))

    def finalize(self) -> str:
        self.finalized = True
        return self._text

    def close(self) -> None:
        self.closed = True


class _FakeVoice(VoiceService):
    def __init__(
        self,
        settings: Settings,
        *,
        wav: bytes = WAV_BYTES,
        text: str = "",
        synth_error: Exception | None = None,
        stream_error: Exception | None = None,
        feed_error: Exception | None = None,
    ) -> None:
        super().__init__(settings)
        self._wav = wav
        self._text = text
        self._synth_error = synth_error
        self._stream_error = stream_error
        self._feed_error = feed_error
        self.synth_texts: list[str] = []
        self.streams: list[_FakeStream] = []

    def synthesize(self, text: str) -> bytes:
        self.synth_texts.append(text)
        if self._synth_error is not None:
            raise self._synth_error
        return self._wav

    def open_asr_stream(self) -> Any:
        if self._stream_error is not None:
            raise self._stream_error
        stream = _FakeStream(self._text, feed_error=self._feed_error)
        self.streams.append(stream)
        return stream


def _settings(workspace: Path) -> Settings:
    data = workspace / ".ua"
    return Settings(
        workspace=workspace,
        env_file=workspace / ".env",
        data_dir=data,
        skills_dir=data / "skills",
        memory_file=data / "memory.jsonl",
        permission=PermissionMode.ALLOW,
    )


def _env(
    tmp_path: Path, **voice_kwargs: Any
) -> tuple[Path, ToolContext, _FakeVoice, dict[str, Any]]:
    root = tmp_path / "ws"
    root.mkdir()
    execution = LocalExecution(Workspace(root))
    voice = _FakeVoice(_settings(root), **voice_kwargs)
    tools = {tool.name: tool for tool in build_voice_tools()}
    ctx = ToolContext(
        session_id="s_voice",
        turn=0,
        step=0,
        services={"voice": voice, "execution": execution},
    )
    return root, ctx, voice, tools


def _wav_bytes(
    *,
    rate: int = 16_000,
    channels: int = 1,
    width: int = 2,
    frames: int = 1600,
) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wav:
        wav.setnchannels(channels)
        wav.setsampwidth(width)
        wav.setframerate(rate)
        wav.writeframes(b"\x00" * (frames * channels * width))
    return buf.getvalue()


# ---------------------------------------------------------------- 元数据


def test_voice_tool_metadata() -> None:
    tools = {tool.name: tool for tool in build_voice_tools()}
    assert set(tools) == {"text_to_speech", "transcribe_audio"}
    assert tools["text_to_speech"].danger is DangerLevel.WRITE
    assert tools["transcribe_audio"].danger is DangerLevel.READ
    assert tools["text_to_speech"].category == "media"
    assert tools["transcribe_audio"].category == "media"
    assert tools["text_to_speech"].concurrency_safe is False
    assert tools["transcribe_audio"].concurrency_safe is False


# ---------------------------------------------------------------- text_to_speech


@pytest.mark.asyncio
async def test_text_to_speech_saves_wav_and_reports_path(tmp_path: Path) -> None:
    root, ctx, voice, tools = _env(tmp_path)
    tool = tools["text_to_speech"]
    outcome = await tool.handler(ctx, tool.args_model(text="你好世界", filename="greeting"))

    assert outcome.is_error is not True
    assert outcome.code is None
    assert outcome.value["path"] == f"{AUDIO_DIR_REL}/greeting.wav"
    assert outcome.value["bytes"] == len(WAV_BYTES)
    assert outcome.value["chars"] == 4
    assert (root / AUDIO_DIR_REL / "greeting.wav").read_bytes() == WAV_BYTES
    assert voice.synth_texts == ["你好世界"]
    assert outcome.action is not None
    assert outcome.action.status is ActionStatus.SUCCEEDED
    assert outcome.action.target == f"{AUDIO_DIR_REL}/greeting.wav"
    assert "greeting.wav" in outcome.content


@pytest.mark.asyncio
async def test_text_to_speech_auto_filename(tmp_path: Path) -> None:
    root, ctx, _voice, tools = _env(tmp_path)
    tool = tools["text_to_speech"]
    outcome = await tool.handler(ctx, tool.args_model(text="早上好"))

    assert outcome.is_error is not True
    rel = str(outcome.value["path"])
    assert rel.startswith(f"{AUDIO_DIR_REL}/tts-")
    assert rel.endswith(".wav")
    assert (root / rel).read_bytes() == WAV_BYTES


@pytest.mark.asyncio
async def test_text_to_speech_write_failure_leaves_no_partial_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """落盘走原子写：替换中断时原有 WAV 保持完整，不留半截文件与临时文件。"""
    root, ctx, _voice, tools = _env(tmp_path)
    audio_dir = root / AUDIO_DIR_REL
    audio_dir.mkdir(parents=True, exist_ok=True)
    old = b"old-wav-bytes"
    (audio_dir / "greeting.wav").write_bytes(old)

    real_replace = os.replace

    def fail_replace(src: object, dst: object) -> None:
        if ".tmp." in Path(str(src)).name:
            raise PermissionError("simulated replace contention")
        real_replace(src, dst)  # type: ignore[arg-type]

    monkeypatch.setattr(os, "replace", fail_replace)
    tool = tools["text_to_speech"]
    outcome = await tool.handler(ctx, tool.args_model(text="你好世界", filename="greeting"))

    assert outcome.is_error is True
    assert outcome.code == str(ErrorCode.EXEC_FAILED)
    assert "写入语音文件失败" in outcome.content
    assert (audio_dir / "greeting.wav").read_bytes() == old
    assert [p.name for p in audio_dir.iterdir() if ".tmp." in p.name] == []


@pytest.mark.asyncio
async def test_text_to_speech_missing_services(tmp_path: Path) -> None:
    root, ctx, voice, tools = _env(tmp_path)
    tool = tools["text_to_speech"]

    no_voice = ToolContext(
        session_id="s",
        turn=0,
        step=0,
        services={"execution": ctx.services["execution"]},
    )
    missing_voice = await tool.handler(no_voice, tool.args_model(text="你好"))
    assert missing_voice.is_error is True
    assert missing_voice.code == str(ErrorCode.CONFIG_INVALID)
    assert "语音服务不可用" in missing_voice.content

    no_exec = ToolContext(session_id="s", turn=0, step=0, services={"voice": voice})
    missing_exec = await tool.handler(no_exec, tool.args_model(text="你好"))
    assert missing_exec.is_error is True
    assert missing_exec.code == str(ErrorCode.CONFIG_INVALID)
    assert "执行环境不可用" in missing_exec.content
    # 未装配执行环境时不调用引擎、不写文件
    assert voice.synth_texts == []
    assert not (root / AUDIO_DIR_REL).exists()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (ValueError("合成文本不能为空"), ErrorCode.TOOL_INVALID_ARGUMENTS),
        (VoiceUnavailableError("未安装引擎"), ErrorCode.CONFIG_INVALID),
        (RuntimeError("boom"), ErrorCode.TOOL_FAILED),
    ],
    ids=["value-error", "unavailable", "runtime"],
)
async def test_text_to_speech_maps_synthesis_errors(
    tmp_path: Path, error: Exception, expected: ErrorCode
) -> None:
    _root, ctx, _voice, tools = _env(tmp_path, synth_error=error)
    tool = tools["text_to_speech"]
    outcome = await tool.handler(ctx, tool.args_model(text="你好"))
    assert outcome.is_error is True
    assert outcome.code == str(expected)
    assert str(error) in outcome.content


@pytest.mark.parametrize("bad", [".", "..", "a/b", "a\\b", "c:name", "..\\evil"])
def test_filename_validator_rejects_paths(bad: str) -> None:
    with pytest.raises(ValidationError):
        TextToSpeechArgs(text="你好", filename=bad)


def test_filename_validator_normalizes_suffix() -> None:
    assert TextToSpeechArgs(text="你好", filename="  note  ").filename == "note.wav"
    assert TextToSpeechArgs(text="你好", filename="Note.WAV").filename == "Note.WAV"
    assert TextToSpeechArgs(text="你好", filename="   ").filename == ""


def test_text_to_speech_text_length_limit() -> None:
    with pytest.raises(ValidationError):
        TextToSpeechArgs(text="字" * (MAX_TTS_CHARS + 1))


# ---------------------------------------------------------------- transcribe_audio


@pytest.mark.asyncio
async def test_transcribe_audio_wav_resamples_and_returns_text(tmp_path: Path) -> None:
    root, ctx, voice, tools = _env(tmp_path, text=" 你好，世界 ")
    (root / "voice.wav").write_bytes(_wav_bytes(rate=8000, channels=1, frames=800))
    tool = tools["transcribe_audio"]
    outcome = await tool.handler(ctx, tool.args_model(path="voice.wav"))

    assert outcome.is_error is not True
    assert outcome.code is None
    assert outcome.value["path"] == "voice.wav"
    assert outcome.value["text"] == "你好，世界"
    assert outcome.value["chars"] == 5
    assert outcome.value["seconds"] == 0.1
    assert "语音识别结果" in outcome.content
    assert outcome.action is not None and outcome.action.status is ActionStatus.SUCCEEDED

    assert len(voice.streams) == 1
    stream = voice.streams[0]
    # 8k 单声道 800 帧 → 重采样到 16k 1600 采样 → 3200 字节 s16le
    assert sum(len(chunk) for chunk in stream.feeds) == 3200
    assert stream.finalized is True
    assert stream.closed is True


@pytest.mark.asyncio
async def test_transcribe_audio_downmixes_stereo(tmp_path: Path) -> None:
    root, ctx, voice, tools = _env(tmp_path, text="立体声")
    (root / "stereo.wav").write_bytes(_wav_bytes(rate=16000, channels=2, frames=1600))
    tool = tools["transcribe_audio"]
    outcome = await tool.handler(ctx, tool.args_model(path="stereo.wav"))

    assert outcome.is_error is not True
    assert outcome.value["seconds"] == 0.1
    assert sum(len(chunk) for chunk in voice.streams[0].feeds) == 3200


@pytest.mark.asyncio
async def test_transcribe_audio_empty_text_is_mismatch_not_error(tmp_path: Path) -> None:
    root, ctx, _voice, tools = _env(tmp_path, text="   ")
    (root / "silence.wav").write_bytes(_wav_bytes())
    tool = tools["transcribe_audio"]
    outcome = await tool.handler(ctx, tool.args_model(path="silence.wav"))

    assert outcome.is_error is not True
    assert outcome.value["text"] == ""
    assert outcome.action is not None
    assert outcome.action.status is ActionStatus.MISMATCH
    assert "未识别到语音内容" in outcome.content


@pytest.mark.asyncio
async def test_transcribe_audio_missing_and_empty_file(tmp_path: Path) -> None:
    root, ctx, _voice, tools = _env(tmp_path, text="x")
    tool = tools["transcribe_audio"]

    missing = await tool.handler(ctx, tool.args_model(path="nope.wav"))
    assert missing.is_error is True
    assert missing.code == str(ErrorCode.EXEC_FAILED)
    assert "音频文件不存在" in missing.content

    (root / "empty.wav").write_bytes(b"")
    empty = await tool.handler(ctx, tool.args_model(path="empty.wav"))
    assert empty.is_error is True
    assert empty.code == str(ErrorCode.MEDIA_UNSUPPORTED)
    assert "空文件" in empty.content


@pytest.mark.asyncio
async def test_transcribe_audio_non_wav_without_ffmpeg(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, ctx, voice, tools = _env(tmp_path, text="x")
    (root / "note.mp3").write_bytes(b"ID3" + b"\x00" * 64)
    monkeypatch.setattr("universal_agent.voice.tools.shutil.which", lambda _name: None)
    tool = tools["transcribe_audio"]
    outcome = await tool.handler(ctx, tool.args_model(path="note.mp3"))

    assert outcome.is_error is True
    assert outcome.code == str(ErrorCode.MEDIA_UNSUPPORTED)
    assert "ffmpeg" in outcome.content
    assert voice.streams == []


@pytest.mark.asyncio
async def test_transcribe_audio_non_wav_uses_ffmpeg(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, ctx, voice, tools = _env(tmp_path, text="转码成功")
    (root / "note.mp3").write_bytes(b"ID3" + b"\x00" * 64)
    seen: list[tuple[str, Path]] = []

    async def fake_ffmpeg(ffmpeg: str, source: Path) -> bytes:
        seen.append((ffmpeg, source))
        return b"\x00\x00" * 16_000

    monkeypatch.setattr("universal_agent.voice.tools.shutil.which", lambda _name: "fake-ffmpeg")
    monkeypatch.setattr("universal_agent.voice.tools._ffmpeg_to_pcm16", fake_ffmpeg)
    tool = tools["transcribe_audio"]
    outcome = await tool.handler(ctx, tool.args_model(path="note.mp3"))

    assert outcome.is_error is not True
    assert outcome.value["text"] == "转码成功"
    assert outcome.value["seconds"] == 1.0
    assert seen == [("fake-ffmpeg", (root / "note.mp3").resolve())]
    assert sum(len(chunk) for chunk in voice.streams[0].feeds) == 32_000


@pytest.mark.asyncio
async def test_transcribe_audio_rejects_non_16bit_wav(tmp_path: Path) -> None:
    root, ctx, _voice, tools = _env(tmp_path, text="x")
    (root / "8bit.wav").write_bytes(_wav_bytes(width=1, frames=1600))
    tool = tools["transcribe_audio"]
    outcome = await tool.handler(ctx, tool.args_model(path="8bit.wav"))

    assert outcome.is_error is True
    assert outcome.code == str(ErrorCode.MEDIA_UNSUPPORTED)
    assert "16-bit" in outcome.content


@pytest.mark.asyncio
async def test_transcribe_audio_rejects_path_escape(tmp_path: Path) -> None:
    _root, ctx, _voice, tools = _env(tmp_path, text="x")
    tool = tools["transcribe_audio"]
    with pytest.raises(ExecError) as excinfo:
        await tool.handler(ctx, tool.args_model(path="../outside.wav"))
    assert excinfo.value.code is ErrorCode.EXEC_PATH_ESCAPE


@pytest.mark.asyncio
async def test_transcribe_audio_missing_services(tmp_path: Path) -> None:
    _root, ctx, voice, tools = _env(tmp_path, text="x")
    tool = tools["transcribe_audio"]
    no_voice = ToolContext(
        session_id="s",
        turn=0,
        step=0,
        services={"execution": ctx.services["execution"]},
    )
    result = await tool.handler(no_voice, tool.args_model(path="a.wav"))
    assert result.is_error is True
    assert result.code == str(ErrorCode.CONFIG_INVALID)

    no_exec = ToolContext(session_id="s", turn=0, step=0, services={"voice": voice})
    result = await tool.handler(no_exec, tool.args_model(path="a.wav"))
    assert result.is_error is True
    assert result.code == str(ErrorCode.CONFIG_INVALID)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("kwargs", "expected", "needle"),
    [
        ({"stream_error": VoiceUnavailableError("引擎缺失")}, ErrorCode.CONFIG_INVALID, "引擎缺失"),
        ({"stream_error": VoiceBadAudioError("坏音频")}, ErrorCode.MEDIA_UNSUPPORTED, "坏音频"),
        ({"feed_error": VoiceBadAudioError("喂入失败")}, ErrorCode.MEDIA_UNSUPPORTED, "喂入失败"),
        ({"feed_error": RuntimeError("boom")}, ErrorCode.TOOL_FAILED, "boom"),
    ],
    ids=["unavailable", "bad-audio-open", "bad-audio-feed", "runtime"],
)
async def test_transcribe_audio_maps_asr_errors(
    tmp_path: Path,
    kwargs: dict[str, Any],
    expected: ErrorCode,
    needle: str,
) -> None:
    root, ctx, _voice, tools = _env(tmp_path, text="x", **kwargs)
    (root / "a.wav").write_bytes(_wav_bytes())
    tool = tools["transcribe_audio"]
    outcome = await tool.handler(ctx, tool.args_model(path="a.wav"))
    assert outcome.is_error is True
    assert outcome.code == str(expected)
    assert needle in outcome.content
