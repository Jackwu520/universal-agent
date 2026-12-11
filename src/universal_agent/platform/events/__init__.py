"""事件子系统的归属地：预留（当前进程内事件总线在 agent/kernel/events）。

刻意**不做 re-export**：同一套总线若有两个 import 路径，调用方会分裂成两派，
`TypedEventBus` 的订阅关系就变成"看你从哪儿 import"的谜题。等插件系统真的
需要跨进程事件时，这里才会有自己的实现（对外发事件、对内桥接 kernel 总线）。
"""

from __future__ import annotations
