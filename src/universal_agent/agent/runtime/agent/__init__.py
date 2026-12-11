"""Agent 的对外脸面：实例、身份、输入通道。

循环本身在 `agent/runtime/agent_loop/`；这里放的是"一个 Agent 是谁"
（`Agent` 的身份与会话绑定）和"人怎么在一轮中间插话"（`inbox.py`）。
分开的理由：输入通道会随入口变化（CLI 打字、API 推流、语音），
循环不该跟着变。
"""

from __future__ import annotations
