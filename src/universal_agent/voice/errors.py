"""语音功能域的异常类型（纯 Python，不依赖任何引擎或框架）。"""

from __future__ import annotations


class VoiceUnavailableError(RuntimeError):
    """语音能力当前不可用：未启用、缺依赖、缺模型或引擎加载失败。"""


class VoiceEngineError(RuntimeError):
    """引擎已加载，但本次识别/合成执行失败。"""


class VoiceStateError(RuntimeError):
    """当前会话状态不允许该操作（例如 idle 时 commit）。"""


class VoiceBadAudioError(ValueError):
    """音频输入不合法（非 bytes 或超出协议上限）。"""


__all__ = [
    "VoiceBadAudioError",
    "VoiceEngineError",
    "VoiceStateError",
    "VoiceUnavailableError",
]
