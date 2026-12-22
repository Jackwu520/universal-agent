"""sherpa-onnx 本地 VITS 中文合成适配 + 内存 WAV 打包。

- `LocalTts.synthesize(text, speaker_id, speed)` 返回 `(float32 采样, 采样率)`；
- `to_wav_bytes(samples, sample_rate)` 用标准库 `wave` 在内存里包成 16-bit
  单声道 WAV（不落盘）。

sherpa_onnx / numpy 只在函数内 import，模块本身可在没装引擎的机器上导入。
"""

from __future__ import annotations

import importlib
import io
import wave
from dataclasses import dataclass, field
from typing import Any

from universal_agent.voice.errors import VoiceUnavailableError
from universal_agent.voice.models import VoiceModels


def to_wav_bytes(samples: Any, sample_rate: int) -> bytes:
    """float32 波形 → 16-bit 单声道 PCM WAV 字节（RIFF/WAVE 头，44 字节起）。"""
    import numpy as np

    flat = np.asarray(samples, dtype=np.float32).reshape(-1)
    clipped = np.clip(flat, -1.0, 1.0)
    pcm16 = (clipped * 32767.0).astype("<i2")
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as writer:
        writer.setnchannels(1)
        writer.setsampwidth(2)
        writer.setframerate(int(sample_rate))
        writer.writeframes(pcm16.tobytes())
    return buffer.getvalue()


@dataclass
class LocalTts:
    """sherpa-onnx OfflineTts 适配：模型只加载一次，之后重复合成。"""

    models: VoiceModels
    num_threads: int = 2
    _engine: Any = field(default=None, init=False, repr=False)

    @property
    def loaded(self) -> bool:
        return self._engine is not None

    def load(self) -> Any:
        """构建 OfflineTts（已加载则复用）；缺模型时抛 VoiceUnavailableError。"""
        if self._engine is not None:
            return self._engine
        if not self.models.tts_ready:
            raise VoiceUnavailableError("语音合成模型文件缺失：" + "；".join(self.models.missing))
        sherpa = importlib.import_module("sherpa_onnx")
        config = sherpa.OfflineTtsConfig(
            model=sherpa.OfflineTtsModelConfig(
                vits=sherpa.OfflineTtsVitsModelConfig(
                    model=str(self.models.tts_model),
                    lexicon=str(self.models.tts_lexicon),
                    tokens=str(self.models.tts_tokens),
                ),
                provider="cpu",
                num_threads=self.num_threads,
            ),
            rule_fsts=",".join(str(path) for path in self.models.rule_fsts),
        )
        self._engine = sherpa.OfflineTts(config)
        return self._engine

    def synthesize(self, text: str, speaker_id: int = 0, speed: float = 1.0) -> tuple[Any, int]:
        """合成语音，返回 `(samples, sample_rate)`；samples 为 float32 一维波形。"""
        engine = self.load()
        audio = engine.generate(text, sid=speaker_id, speed=speed)
        samples = getattr(audio, "samples", None)
        if samples is None:
            raise RuntimeError("语音合成引擎返回空音频对象")
        return samples, int(getattr(audio, "sample_rate", 0) or 0)


__all__ = [
    "LocalTts",
    "to_wav_bytes",
]
