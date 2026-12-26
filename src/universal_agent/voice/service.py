"""语音交互服务：引擎懒加载、状态探测与串行化调度。

约定（接口契约）：

- `status()` **不加载模型**：只做 Settings 开关、sherpa_onnx 可导入性与模型文件探测；
- 引擎在首次 WS 连接（`open_asr_stream`）或首次合成（`synthesize`）时才加载；
- 加载失败把原因缓存进 status 的 `reason`（`available=false`），但下一次请求会
  重新尝试加载（保留重试机会，不永久毒化）；
- 识别 decode 与合成 generate 共用一把 `threading.Lock`：本地模型在 CPU 上并行
  只会互相抢核，串行化也更可预测。
"""

from __future__ import annotations

import contextlib
import importlib.util
import threading
from typing import Any

from universal_agent.config.settings import Settings
from universal_agent.voice.asr import AsrStream, StreamingAsr
from universal_agent.voice.errors import VoiceEngineError, VoiceUnavailableError
from universal_agent.voice.models import ASR_SAMPLE_RATE, VoiceModels, resolve_models
from universal_agent.voice.tts import LocalTts, to_wav_bytes

VOICE_DISABLED_REASON = "语音未开启（UA_VOICE_ENABLED=0）"
SHERPA_MISSING_REASON = "未安装 sherpa_onnx（pip install sherpa-onnx）"
VOICE_READY_REASON = "语音引擎可用"
VOICE_CLOSED_REASON = "语音服务已关闭"
MAX_TTS_CHARS = 1000


def _sherpa_available() -> bool:
    """sherpa_onnx 是否可 import（只查 spec，不触发任何引擎加载）。"""
    return importlib.util.find_spec("sherpa_onnx") is not None


class VoiceService:
    """语音能力的统一入口；一个应用实例只建一个（挂在 AppState.voice 上）。"""

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        # 串行化引擎加载、流式 decode 与 TTS generate。
        self._lock = threading.Lock()
        self._asr: StreamingAsr | None = None
        self._tts: LocalTts | None = None
        self._asr_error: str | None = None
        self._tts_error: str | None = None
        self._tts_sample_rate: int | None = None
        self._closed = False

    @property
    def settings(self) -> Settings:
        return self._settings

    @property
    def closed(self) -> bool:
        return self._closed

    # ------------------------------------------------------------ 生命周期

    def close(self) -> None:
        """释放已加载的识别/合成引擎引用（幂等；关闭后不再接受新请求）。

        与 decode / generate 共用同一把锁，保证不会在引擎调用中途释放；引擎的
        `close()` 在锁外调用，避免引擎回调反向等同一把锁时死锁，单个引擎关闭
        失败也不阻断其余引擎释放。
        """
        with self._lock:
            if self._closed:
                return
            self._closed = True
            engines = (self._asr, self._tts)
            self._asr = None
            self._tts = None
        for engine in engines:
            if engine is None:
                continue
            closer = getattr(engine, "close", None)
            if callable(closer):
                with contextlib.suppress(Exception):
                    closer()

    # ------------------------------------------------------------ 状态探测

    def status(self) -> dict[str, Any]:
        """返回 /voice/status 的响应体；只做开关与文件探测，不加载模型。"""
        payload: dict[str, Any] = {
            "enabled": False,
            "available": False,
            "reason": VOICE_DISABLED_REASON,
            "asr": None,
            "tts": None,
            "sample_rate": ASR_SAMPLE_RATE,
            "tts_sample_rate": None,
            "speakers": None,
            "missing": [],
        }
        if self._closed:
            # 已关闭的服务不再可用：不探测模型、不宣称就绪。
            payload["enabled"] = bool(self._settings.voice_enabled)
            payload["reason"] = VOICE_CLOSED_REASON
            return payload
        if not self._settings.voice_enabled:
            return payload

        models = resolve_models(self._settings)
        payload["enabled"] = True
        payload["missing"] = list(models.missing)
        payload["asr"] = models.asr_dir.name if models.asr_ready and models.asr_dir else None
        payload["tts"] = models.tts_dir.name if models.tts_ready and models.tts_dir else None
        payload["speakers"] = models.speaker_count if models.tts_ready else None
        payload["tts_sample_rate"] = self._tts_sample_rate

        if not _sherpa_available():
            suffix = f"；且 {len(models.missing)} 个模型文件缺失" if models.missing else ""
            payload["reason"] = SHERPA_MISSING_REASON + suffix
            return payload
        if models.missing:
            shown = "、".join(models.missing[:3])
            more = f" 等 {len(models.missing)} 项" if len(models.missing) > 3 else ""
            payload["reason"] = f"语音模型缺失：{shown}{more}"
            return payload
        errors = [error for error in (self._asr_error, self._tts_error) if error]
        if errors:
            payload["reason"] = "；".join(errors)
            return payload
        payload["available"] = True
        payload["reason"] = VOICE_READY_REASON
        return payload

    # ------------------------------------------------------------ 能力入口

    def open_asr_stream(self) -> AsrStream:
        """为一条 WS 连接打开识别流；首次调用加载识别引擎。"""
        models = self._require_ready()
        with self._lock:
            if self._closed:
                raise VoiceUnavailableError(VOICE_CLOSED_REASON)
            engine = self._asr
            if engine is None or engine.models != models:
                engine = StreamingAsr(models, lock=self._lock)
                try:
                    engine.load()
                except Exception as exc:
                    self._asr_error = f"语音识别引擎加载失败：{exc}"
                    raise VoiceUnavailableError(self._asr_error) from exc
                self._asr = engine
                self._asr_error = None
            return engine.open()

    def synthesize(self, text: str) -> bytes:
        """合成一段中文语音，返回 8k/16k 等引擎实际采样率的单声道 16-bit WAV 字节。"""
        if not text.strip():
            raise ValueError("合成文本不能为空")
        if len(text) > MAX_TTS_CHARS:
            raise ValueError(f"合成文本不能超过 {MAX_TTS_CHARS} 字")
        models = self._require_ready()
        with self._lock:
            if self._closed:
                raise VoiceUnavailableError(VOICE_CLOSED_REASON)
            engine = self._tts
            if engine is None or engine.models != models:
                engine = LocalTts(models)
                try:
                    engine.load()
                except Exception as exc:
                    self._tts_error = f"语音合成引擎加载失败：{exc}"
                    raise VoiceUnavailableError(self._tts_error) from exc
                self._tts = engine
                self._tts_error = None
            try:
                samples, sample_rate = engine.synthesize(
                    text,
                    speaker_id=self._settings.voice_tts_speaker_id,
                    speed=self._settings.voice_tts_speed,
                )
            except VoiceUnavailableError:
                raise
            except Exception as exc:
                raise VoiceEngineError(f"语音合成失败：{exc}") from exc
            size = int(getattr(samples, "size", len(samples)))
            if sample_rate <= 0 or size == 0:
                raise VoiceEngineError("语音合成结果为空")
            self._tts_sample_rate = sample_rate
            return to_wav_bytes(samples, sample_rate)

    # ------------------------------------------------------------ 内部

    def _require_ready(self) -> VoiceModels:
        if self._closed:
            raise VoiceUnavailableError(VOICE_CLOSED_REASON)
        if not self._settings.voice_enabled:
            raise VoiceUnavailableError(VOICE_DISABLED_REASON)
        if not _sherpa_available():
            raise VoiceUnavailableError(SHERPA_MISSING_REASON)
        models = resolve_models(self._settings)
        if models.missing:
            raise VoiceUnavailableError("语音模型缺失：" + "、".join(models.missing))
        return models


__all__ = [
    "MAX_TTS_CHARS",
    "SHERPA_MISSING_REASON",
    "VOICE_CLOSED_REASON",
    "VOICE_DISABLED_REASON",
    "VOICE_READY_REASON",
    "VoiceService",
]
