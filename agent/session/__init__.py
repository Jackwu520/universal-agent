"""账本层：append-only 事件日志 + 编解码 + JSONL 持久化 + 崩溃修复。

公开导出（供包门面与外部消费）：
    Session, SessionEvent, ReplaceOp, EventSink

子模块划分：
    events.py      日志本体（追加/投影/折叠/记忆事件）
    codec.py       事件 <-> JSON dict 的唯一翻译官
    persistence.py JSONL 存储与崩溃恢复
    repair.py      中断日志的补全（补全，不抹除）

注意：包内 import 一律指向具体模块（如 .events），不指向包根，
避免通过 __init__ 拉起整条依赖链造成循环。
"""

from .events import EventSink, ReplaceOp, Session, SessionEvent

__all__ = ["EventSink", "ReplaceOp", "Session", "SessionEvent"]
