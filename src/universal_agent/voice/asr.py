"""sherpa-onnx 流式中文识别适配（zipformer transducer）。

模块导入不依赖 sherpa_onnx / numpy：两者都在真正需要时于函数内 import，
这样 `/voice/status` 与单元测试可以在没装引擎的机器上照常运行。

一次识别会话 = `AsrStream`：

- `feed_pcm16(bytes)`：任意分片的 16kHz 单声道 s16le，内部按 /32768 归一化到
  float32，奇数字节尾巴留到下一帧拼齐（分片可能切断单个采样）；
- `partial()`：当前中间结果；
- `finalize()`：补 0.5s 静音再解码取最终文本，随后 reset 识别器，可继续下一轮；
- `reset()`：丢弃当前中间状态；`close()`：释放流引用。

所有引擎调用都在共享 `lock` 内执行（由 `VoiceService` 注入），避免并发 decode
把同一个 recognizer 跑成竞争状态。
"""

from __future__ import annotations

import importlib
import threading
from dataclasses import dataclass, field
from typing import Any

from universal_agent.voice.errors import VoiceBadAudioError, VoiceUnavailableError
from universal_agent.voice.models import ASR_SAMPLE_RATE, VoiceModels

SILENCE_TAIL_SECONDS = 0.5


def pcm16_to_float32(pcm: bytes) -> Any:
    """16-bit 小端有符号 PCM → [-1, 1) 的 float32（整数除以 32768）。"""
    import numpy as np

    usable = len(pcm) - (len(pcm) % 2)
    if usable <= 0:
        return np.zeros(0, dtype=np.float32)
    data = np.frombuffer(bytes(pcm[:usable]), dtype="<i2").astype(np.float32)
    return data / 32768.0


class AsrStream:
    """一条流式识别会话（非线程安全；内部以传入的 lock 串行化引擎调用）。"""

    def __init__(
        self,
        recognizer: Any,
        stream: Any,
        *,
        lock: threading.Lock | None = None,
        sample_rate: int = ASR_SAMPLE_RATE,
    ) -> None:
        self._recognizer = recognizer
        self._stream = stream
        self._lock = lock or threading.Lock()
        self._sample_rate = sample_rate
        self._carry = b""
        self._closed = False

    @property
    def closed(self) -> bool:
        return self._closed

    def _result_text(self) -> str:
        result = self._recognizer.get_result(self._stream)
        # 新版 sherpa-onnx 可能返回带 .text 的结果对象，旧版直接返回 str。
        text = getattr(result, "text", result)
        return str(text or "").strip()

    def _decode_pending(self) -> None:
        while self._recognizer.is_ready(self._stream):
            self._recognizer.decode_stream(self._stream)

    def feed_pcm16(self, pcm: bytes) -> None:
        """喂入任意长度的 s16le 音频字节；关闭后静默忽略。"""
        if not isinstance(pcm, (bytes, bytearray, memoryview)):
            raise VoiceBadAudioError("音频帧必须是二进制 PCM 数据")
        if self._closed:
            return
        chunk = bytes(pcm)
        if self._carry:
            chunk = self._carry + chunk
            self._carry = b""
        if len(chunk) % 2:
            # 分片可能切断 16-bit 采样：把最后一个孤立字节留到下一帧。
            self._carry = chunk[-1:]
            chunk = chunk[:-1]
        if not chunk:
            return
        samples = pcm16_to_float32(chunk)
        with self._lock:
            if self._closed or self._stream is None:
                return
            self._stream.accept_waveform(self._sample_rate, samples)
            self._decode_pending()

    def partial(self) -> str:
        """当前识别中间结果；未关闭且流有效时随时可取。"""
        if self._closed:
            return ""
        with self._lock:
            if self._closed or self._stream is None:
                return ""
            return self._result_text()

    def finalize(self) -> str:
        """补 0.5s 静音解码出 final 文本，并 reset 识别器以便复用同一条流。"""
        if self._closed:
            return ""
        import numpy as np

        with self._lock:
            if self._closed or self._stream is None:
                return ""
            self._carry = b""
            silence = np.zeros(int(self._sample_rate * SILENCE_TAIL_SECONDS), dtype=np.float32)
            self._stream.accept_waveform(self._sample_rate, silence)
            self._decode_pending()
            text = self._result_text()
            self._recognizer.reset(self._stream)
            return text

    def reset(self) -> None:
        if self._closed:
            return
        with self._lock:
            if self._closed or self._stream is None:
                return
            self._carry = b""
            self._recognizer.reset(self._stream)

    def close(self) -> None:
        """释放流引用；之后所有调用变为无操作。"""
        with self._lock:
            self._closed = True
            self._stream = None
            self._carry = b""


@dataclass
class StreamingAsr:
    """sherpa-onnx 流式识别引擎适配：`load()` 只加载一次，`open()` 可开多条流。"""

    models: VoiceModels
    num_threads: int = 2
    lock: threading.Lock = field(default_factory=threading.Lock)
    _recognizer: Any = field(default=None, init=False, repr=False)

    @property
    def loaded(self) -> bool:
        return self._recognizer is not None

    def load(self) -> Any:
        """构建 OnlineRecognizer（已加载则复用）；缺模型时抛 VoiceUnavailableError。"""
        if self._recognizer is not None:
            return self._recognizer
        if not self.models.asr_ready:
            raise VoiceUnavailableError("语音识别模型文件缺失：" + "；".join(self.models.missing))
        sherpa = importlib.import_module("sherpa_onnx")
        self._recognizer = sherpa.OnlineRecognizer.from_transducer(
            tokens=str(self.models.asr_tokens),
            encoder=str(self.models.encoder),
            decoder=str(self.models.decoder),
            joiner=str(self.models.joiner),
            num_threads=self.num_threads,
            sample_rate=ASR_SAMPLE_RATE,
            feature_dim=80,
            enable_endpoint_detection=True,
            rule1_min_trailing_silence=2.4,
            rule2_min_trailing_silence=1.2,
            rule3_min_utterance_length=20,
        )
        return self._recognizer

    def open(self) -> AsrStream:
        recognizer = self.load()
        stream = recognizer.create_stream()
        return AsrStream(recognizer, stream, lock=self.lock)


__all__ = [
    "SILENCE_TAIL_SECONDS",
    "AsrStream",
    "StreamingAsr",
    "pcm16_to_float32",
]
