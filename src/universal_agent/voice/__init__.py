"""语音交互功能域：本地流式语音识别 / 语音合成引擎适配、模型探测与语音会话编排。

- `models.py`：只做文件系统探测的模型定位（不加载任何推理引擎）；
- `asr.py`：sherpa-onnx 流式中文识别适配（sherpa_onnx 仅在函数内 import）；
- `tts.py`：sherpa-onnx 本地 VITS 中文合成与内存 WAV 打包；
- `session.py`：与引擎无关的语音会话状态机；
- `service.py`：懒加载、加载失败原因缓存与线程锁串行化的统一入口；
- `errors.py`：本域异常类型。

本域不依赖 interfaces / bootstrap，也不访问任何音频设备——录音与播放由浏览器负责。
"""

from __future__ import annotations
