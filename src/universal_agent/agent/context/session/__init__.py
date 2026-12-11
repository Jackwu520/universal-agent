"""会话事实层。

依赖：只有 `kernel` 与 `agent/intelligence/contracts/types.py`（消息契约）。
**不得** import `runtime` / `capabilities` / `security`——事实层不知道 Agent 怎么跑、
不知道工具怎么执行，这正是它能当唯一事实来源的原因。

    events.py      事件信封 + 闭集类型（未知类型 fail-closed）
    log.py         SessionLog：事件流的唯一写入入口
    surface.py     事件流 → 模型实际看到的消息序列
    store.py       JSONL 是唯一事实，SQLite 索引可重建
    projection.py  读侧投影
    repair.py      崩溃后的日志修复
    commands.py    斜杠命令
    goal.py        目标服务层
"""

from __future__ import annotations

__all__ = ["commands", "events", "goal", "log", "projection", "repair", "store", "surface"]
