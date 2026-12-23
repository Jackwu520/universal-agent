"""语音交互入口适配层（FastAPI 薄路由）。

只做协议翻译：HTTP/WebSocket 帧 ↔ `voice` 域的服务与会话状态机；引擎、模型探测与
状态机都在 `universal_agent.voice` 里，本包不放业务逻辑。
"""

from __future__ import annotations
