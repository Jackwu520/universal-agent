"""语音会话纯状态机（不依赖 sherpa / 网络 / 音频设备）。

状态集合：``idle`` → ``listening`` → ``processing`` → ``speaking`` → ``idle``。

- `begin()`：进入（或重新进入）``listening``，用于开始下一轮；
- `feed(pcm, asr)`：**只有** ``listening`` 才把音频喂给引擎并返回当前 partial；
  其它状态一律忽略并返回 ``None``；
- `commit(asr)`：只在 ``listening`` 合法，置 ``processing`` 并返回 final 文本；
- `mark_speaking()`：非 ``idle`` 进入 ``speaking``（模型回复正在播放）；
- `interrupt()`：任何状态都回到 ``idle``（打断 / 取消）；
- `close()`：释放时归位到 ``idle``（流资源由调用方关闭）。

ASR 通过 `AsrProtocol` 注入，测试用假对象即可，不需要真实引擎。
"""

from __future__ import annotations

from enum import StrEnum
from typing import Protocol

from universal_agent.voice.errors import VoiceStateError


class AsrProtocol(Protocol):
    """会话状态机对 ASR 流的最小要求（`voice.asr.AsrStream` 结构性满足）。"""

    def feed_pcm16(self, pcm: bytes) -> None: ...

    def partial(self) -> str: ...

    def finalize(self) -> str: ...

    def reset(self) -> None: ...

    def close(self) -> None: ...


class VoiceState(StrEnum):
    IDLE = "idle"
    LISTENING = "listening"
    PROCESSING = "processing"
    SPEAKING = "speaking"


class VoiceSession:
    """单轮语音交互状态机；只记录状态，不持有引擎或连接。"""

    def __init__(self) -> None:
        self._state = VoiceState.IDLE

    @property
    def state(self) -> VoiceState:
        return self._state

    def begin(self) -> None:
        """进入聆听状态（已在聆听时幂等，其它状态表示开始新一轮）。"""
        self._state = VoiceState.LISTENING

    def feed(self, pcm: bytes, asr: AsrProtocol) -> str | None:
        """只有 listening 才接收音频；返回当前 partial 文本，其它状态返回 None。"""
        if self._state is not VoiceState.LISTENING:
            return None
        asr.feed_pcm16(pcm)
        return asr.partial()

    def commit(self, asr: AsrProtocol) -> str:
        """结束本轮聆听：切到 processing 并取回 final 文本。"""
        if self._state is not VoiceState.LISTENING:
            raise VoiceStateError(f"只有 listening 状态可以 commit（当前 {self._state.value}）")
        self._state = VoiceState.PROCESSING
        return asr.finalize()

    def mark_speaking(self) -> None:
        """回复开始播放：进入 speaking（空闲状态没有可播内容，直接拒绝）。"""
        if self._state is VoiceState.IDLE:
            raise VoiceStateError("空闲状态不能进入 speaking")
        self._state = VoiceState.SPEAKING

    def interrupt(self) -> None:
        """打断 / 取消：任何状态都回到 idle。"""
        self._state = VoiceState.IDLE

    def close(self) -> None:
        """连接结束时归位（幂等）。"""
        self._state = VoiceState.IDLE


__all__ = [
    "AsrProtocol",
    "VoiceSession",
    "VoiceState",
]
