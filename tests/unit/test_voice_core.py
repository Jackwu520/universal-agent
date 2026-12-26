"""语音功能域核心逻辑：配置默认值、模型探测、状态机、ASR 适配、WAV 打包与状态契约。

全部用确定性桩：不加载真实 sherpa-onnx 模型、不访问音频设备、不联网。
"""

from __future__ import annotations

import struct
import sys
import types
import wave
from io import BytesIO
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from universal_agent.config.settings import Settings
from universal_agent.kernel.errors import ConfigError
from universal_agent.voice import service as voice_service_module
from universal_agent.voice.asr import AsrStream, StreamingAsr, pcm16_to_float32
from universal_agent.voice.errors import VoiceStateError, VoiceUnavailableError
from universal_agent.voice.models import (
    ASR_DECODER,
    ASR_ENCODER,
    ASR_JOINER,
    ASR_TOKENS,
    TTS_LEXICON,
    TTS_MODEL,
    TTS_RULE_FSTS,
    TTS_TOKENS,
    VoiceModels,
    resolve_models,
)
from universal_agent.voice.service import VOICE_CLOSED_REASON, VOICE_DISABLED_REASON, VoiceService
from universal_agent.voice.session import VoiceSession, VoiceState
from universal_agent.voice.tts import to_wav_bytes

ASR_DIR_NAME = "sherpa-onnx-streaming-zipformer-zh-14M-2023-02-23"
TTS_DIR_NAME = "vits-icefall-zh-aishell3"


def _settings(tmp_path: Path, **overrides: Any) -> Settings:
    data = tmp_path / ".ua"
    values: dict[str, Any] = {
        "workspace": tmp_path,
        "env_file": tmp_path / ".env",
        "data_dir": data,
        "skills_dir": data / "skills",
        "memory_file": data / "memory.jsonl",
    }
    values.update(overrides)
    return Settings(**values)


def _fake_models(root: Path) -> Path:
    """在 root 下按约定布局造齐模型文件（空文件，仅用于文件探测）。"""
    asr = root / ASR_DIR_NAME
    asr.mkdir(parents=True, exist_ok=True)
    for name in (ASR_ENCODER, ASR_DECODER, ASR_JOINER, ASR_TOKENS):
        (asr / name).write_bytes(b"x")
    tts = root / TTS_DIR_NAME
    tts.mkdir(parents=True, exist_ok=True)
    for name in (TTS_MODEL, TTS_LEXICON, TTS_TOKENS, *TTS_RULE_FSTS):
        (tts / name).write_bytes(b"x")
    (tts / "speakers.txt").write_text("SSB0005\nSSB0009\n", encoding="utf-8")
    return root


# a) 默认关闭 + 环境变量解析


def test_voice_disabled_by_default(tmp_path: Path) -> None:
    direct = _settings(tmp_path)
    assert direct.voice_enabled is False
    assert direct.voice_model_dir == ""
    assert direct.voice_asr_dir == ""
    assert direct.voice_tts_dir == ""
    assert direct.voice_tts_speaker_id == 0
    assert direct.voice_tts_speed == 1.0

    loaded = Settings.load(workspace=tmp_path, env={})
    assert loaded.voice_enabled is False

    enabled = Settings.load(
        workspace=tmp_path,
        env={
            "UA_VOICE_ENABLED": "1",
            "UA_VOICE_MODEL_DIR": str(tmp_path / "models"),
            "UA_VOICE_TTS_SPEAKER_ID": "7",
            "UA_VOICE_TTS_SPEED": "1.5",
        },
    )
    assert enabled.voice_enabled is True
    assert enabled.voice_model_dir == str(tmp_path / "models")
    assert enabled.voice_tts_speaker_id == 7
    assert enabled.voice_tts_speed == 1.5

    with pytest.raises(ConfigError):
        Settings.load(workspace=tmp_path, env={"UA_VOICE_TTS_SPEED": "3.0"})
    with pytest.raises(ConfigError):
        Settings.load(workspace=tmp_path, env={"UA_VOICE_ENABLED": "maybe"})


# b) 缺模型：missing 非空、status 不可用且写清原因


def test_resolve_models_reports_missing_without_raising(tmp_path: Path) -> None:
    missing_dir = tmp_path / "no-such-models"
    settings = _settings(tmp_path, voice_enabled=True, voice_model_dir=str(missing_dir))
    models = resolve_models(settings)
    assert models.asr_ready is False
    assert models.tts_ready is False
    assert models.missing
    assert str(missing_dir) in models.missing[0]

    status = VoiceService(settings).status()
    assert status["enabled"] is True
    assert status["available"] is False
    assert status["missing"]
    assert "缺失" in status["reason"]
    assert status["asr"] is None and status["tts"] is None

    # 自动探测顺序：<data_dir>/models/voice 放齐文件即可探测到（仍不加载引擎）。
    auto = _fake_models(settings.data_dir / "models" / "voice")
    resolved = resolve_models(_settings(tmp_path, voice_enabled=True))
    assert resolved.missing == ()
    assert resolved.model_dir == auto
    assert resolved.asr_ready is True and resolved.tts_ready is True
    assert resolved.speaker_count == 2


# c) 会话状态机


class _FakeAsr:
    def __init__(self) -> None:
        self.fed: list[bytes] = []
        self.final = "你好世界"
        self.reset_calls = 0
        self.closed = False

    def feed_pcm16(self, pcm: bytes) -> None:
        self.fed.append(pcm)

    def partial(self) -> str:
        return "你好"

    def finalize(self) -> str:
        return self.final

    def reset(self) -> None:
        self.reset_calls += 1

    def close(self) -> None:
        self.closed = True


def test_voice_session_state_machine() -> None:
    session = VoiceSession()
    asr = _FakeAsr()
    assert session.state is VoiceState.IDLE
    # idle 时音频被忽略，不喂给引擎；也不能 commit / speaking。
    assert session.feed(b"\x00\x00", asr) is None
    assert asr.fed == []
    with pytest.raises(VoiceStateError):
        session.commit(asr)
    with pytest.raises(VoiceStateError):
        session.mark_speaking()

    session.begin()
    assert session.state == "listening"
    assert session.feed(b"\x01\x00", asr) == "你好"
    assert asr.fed == [b"\x01\x00"]
    assert session.commit(asr) == "你好世界"
    assert session.state is VoiceState.PROCESSING

    # processing 不再接收音频，也不能重复 commit。
    assert session.feed(b"\x02\x00", asr) is None
    with pytest.raises(VoiceStateError):
        session.commit(asr)

    session.mark_speaking()
    assert session.state is VoiceState.SPEAKING
    assert session.feed(b"\x03\x00", asr) is None
    assert asr.fed == [b"\x01\x00"]

    session.interrupt()
    assert session.state is VoiceState.IDLE

    session.begin()
    assert session.state is VoiceState.LISTENING
    session.close()
    assert session.state is VoiceState.IDLE


# d) 流式 ASR 适配：pcm16→float32、partial/final、reset/close（monkeypatch sherpa_onnx）


class _FakeStream:
    def __init__(self) -> None:
        self.decoded = False
        self.text = ""
        self.total_samples = 0
        self.calls: list[tuple[int, int]] = []
        self.samples: list[np.ndarray] = []
        self.reset_calls = 0

    def accept_waveform(self, sample_rate: int, samples: Any) -> None:
        arr = np.asarray(samples, dtype=np.float32)
        self.calls.append((int(sample_rate), int(arr.size)))
        self.samples.append(arr.copy())
        self.total_samples += int(arr.size)
        self.decoded = False


class _FakeRecognizer:
    def __init__(self) -> None:
        self.streams: list[_FakeStream] = []
        self.kwargs: dict[str, Any] = {}

    def create_stream(self) -> _FakeStream:
        stream = _FakeStream()
        self.streams.append(stream)
        return stream

    def is_ready(self, stream: _FakeStream) -> bool:
        return not stream.decoded

    def decode_stream(self, stream: _FakeStream) -> None:
        stream.decoded = True
        # 喂入 0.5s 静音（累计 >= 8000 采样）后给出完整句子。
        stream.text = "你好" if stream.total_samples < 8000 else "你好世界"

    def get_result(self, stream: _FakeStream) -> str:
        return stream.text

    def reset(self, stream: _FakeStream) -> None:
        stream.reset_calls += 1
        stream.text = ""
        stream.decoded = False
        stream.total_samples = 0


def _fake_sherpa(monkeypatch: pytest.MonkeyPatch) -> _FakeRecognizer:
    recognizer = _FakeRecognizer()

    class _OnlineRecognizer:
        @staticmethod
        def from_transducer(**kwargs: Any) -> _FakeRecognizer:
            recognizer.kwargs = kwargs
            return recognizer

    module = types.ModuleType("sherpa_onnx")
    module.OnlineRecognizer = _OnlineRecognizer  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "sherpa_onnx", module)
    return recognizer


def test_streaming_asr_pcm16_conversion_and_partial_final(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # /32768 归一化：int16 的 16384→0.5，-32768→-1.0，0→0.0。
    converted = pcm16_to_float32(struct.pack("<3h", 16384, -32768, 0))
    assert converted.dtype == np.float32
    assert converted.tolist() == [0.5, -1.0, 0.0]

    models: VoiceModels = resolve_models(
        _settings(
            tmp_path,
            voice_enabled=True,
            voice_model_dir=str(_fake_models(tmp_path / "m")),
        )
    )
    assert models.asr_ready is True
    recognizer = _fake_sherpa(monkeypatch)

    engine = StreamingAsr(models)
    stream = engine.open()
    assert isinstance(stream, AsrStream)
    assert len(recognizer.streams) == 1
    assert recognizer.kwargs["sample_rate"] == 16000
    assert recognizer.kwargs["feature_dim"] == 80
    assert recognizer.kwargs["enable_endpoint_detection"] is True
    fake_stream = recognizer.streams[0]

    # 任意分片：1 字节 + 7 字节 = 8 字节（4 个采样），孤立的半个采样留到下一帧拼齐。
    pcm = struct.pack("<4h", 16384, -16384, 8192, 0)
    stream.feed_pcm16(pcm[:1])
    assert fake_stream.calls == []
    stream.feed_pcm16(pcm[1:])
    assert fake_stream.calls[0] == (16000, 4)
    assert float(fake_stream.samples[0][0]) == pytest.approx(0.5)
    assert float(fake_stream.samples[0][1]) == pytest.approx(-0.5)
    assert float(fake_stream.samples[0][2]) == pytest.approx(0.25)
    assert stream.partial() == "你好"

    # finalize：追加 0.5s 静音（16000×0.5 = 8000 个零采样）再解码，取 final 后 reset。
    final = stream.finalize()
    assert final == "你好世界"
    assert fake_stream.calls[-1] == (16000, 8000)
    assert float(np.abs(fake_stream.samples[-1]).max()) == 0.0
    assert fake_stream.reset_calls == 1

    stream.reset()
    assert fake_stream.reset_calls == 2
    stream.close()
    assert stream.closed is True
    assert stream.partial() == ""
    stream.feed_pcm16(pcm)  # 关闭后静默忽略
    assert len(fake_stream.calls) == 2


# e) WAV 打包：合法 RIFF/WAVE 头 + 16-bit 单声道数据


def test_to_wav_bytes_is_valid_16bit_mono_wav() -> None:
    samples = np.array([0.0, 0.5, -0.5, 1.0, -1.0], dtype=np.float32)
    payload = to_wav_bytes(samples, 8000)
    assert payload[:4] == b"RIFF"
    assert payload[8:12] == b"WAVE"
    with wave.open(BytesIO(payload), "rb") as reader:
        assert reader.getnchannels() == 1
        assert reader.getsampwidth() == 2
        assert reader.getframerate() == 8000
        assert reader.getnframes() == 5
        frames = reader.readframes(5)
    assert len(frames) == 10
    assert struct.unpack("<5h", frames) == (0, 16383, -16383, 32767, -32767)


# f) /voice/status 三种输入契约：未启用 / 缺依赖 / 就绪（都不加载模型）


def test_voice_service_status_contracts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    expected_keys = {
        "enabled",
        "available",
        "reason",
        "asr",
        "tts",
        "sample_rate",
        "tts_sample_rate",
        "speakers",
        "missing",
    }

    # 1) 未启用：固定文案 + 全部不可用字段。
    disabled = VoiceService(_settings(tmp_path)).status()
    assert set(disabled) == expected_keys
    assert disabled["enabled"] is False and disabled["available"] is False
    assert disabled["reason"] == VOICE_DISABLED_REASON
    assert disabled["sample_rate"] == 16000
    assert disabled["missing"] == []
    assert disabled["asr"] is None and disabled["tts"] is None
    assert disabled["tts_sample_rate"] is None and disabled["speakers"] is None

    # 2) 缺 sherpa_onnx：available=False，reason 明确写缺什么。
    ready_settings = _settings(
        tmp_path,
        voice_enabled=True,
        voice_model_dir=str(_fake_models(tmp_path / "models")),
    )
    monkeypatch.setattr(voice_service_module, "_sherpa_available", lambda: False)
    no_engine = VoiceService(ready_settings).status()
    assert no_engine["enabled"] is True and no_engine["available"] is False
    assert "sherpa_onnx" in no_engine["reason"]
    assert no_engine["missing"] == []

    # 3) 依赖齐备：只做文件探测即报可用，不触发引擎加载。
    monkeypatch.setattr(voice_service_module, "_sherpa_available", lambda: True)
    service = VoiceService(ready_settings)
    ready = service.status()
    assert set(ready) == expected_keys
    assert ready["enabled"] is True and ready["available"] is True
    assert ready["asr"] == ASR_DIR_NAME
    assert ready["tts"] == TTS_DIR_NAME
    assert ready["speakers"] == 2
    assert ready["tts_sample_rate"] is None
    assert ready["missing"] == []
    assert service._asr is None and service._tts is None


# g) close 生命周期：释放已加载引擎（单引擎失败不阻断其余）、幂等、关闭后拒收新请求


def test_voice_service_close_releases_engines_and_rejects_new_requests(tmp_path: Path) -> None:
    class _Engine:
        def __init__(self, *, fail: bool = False) -> None:
            self.fail = fail
            self.closed = 0

        def close(self) -> None:
            self.closed += 1
            if self.fail:
                raise RuntimeError("engine close failed")

    settings = _settings(tmp_path, voice_enabled=True)
    service = VoiceService(settings)
    asr_engine = _Engine()
    tts_engine = _Engine(fail=True)
    service._asr = asr_engine  # type: ignore[assignment]
    service._tts = tts_engine  # type: ignore[assignment]

    service.close()

    assert service.closed is True
    assert service._asr is None and service._tts is None
    assert asr_engine.closed == 1 and tts_engine.closed == 1

    # 幂等：重复 close 不再触碰已释放的引擎。
    service.close()
    assert asr_engine.closed == 1 and tts_engine.closed == 1

    status = service.status()
    assert status["available"] is False
    assert status["reason"] == VOICE_CLOSED_REASON
    with pytest.raises(VoiceUnavailableError) as asr_error:
        service.open_asr_stream()
    assert str(asr_error.value) == VOICE_CLOSED_REASON
    with pytest.raises(VoiceUnavailableError) as tts_error:
        service.synthesize("你好")
    assert str(tts_error.value) == VOICE_CLOSED_REASON

    # 没有 close 方法的引擎（当前 StreamingAsr/LocalTts）也不报错。
    bare = VoiceService(settings)
    bare._asr = object()  # type: ignore[assignment]
    bare.close()
    assert bare.closed is True and bare._asr is None
