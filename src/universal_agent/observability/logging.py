"""结构化日志。

为什么默认输出 JSON 而不是人读格式：Agent 的失败几乎都不是"某一行报错"，
而是"三条日志按时间拼起来才看得出问题"（工具报错 → 模型重试 → 上下文被裁）。
要按字段过滤（session_id / turn / tool）就必须是结构化行。人读格式留给 CLI 的 `--log human`。
"""

from __future__ import annotations

import json
import logging
import sys
from datetime import UTC, datetime
from typing import Any, TextIO


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "ts": datetime.fromtimestamp(record.created, UTC).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        for key in ("session_id", "turn", "step", "tool", "job_id"):
            value = getattr(record, key, None)
            if value is not None:
                payload[key] = value
        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)
        extra = getattr(record, "extra_fields", None)
        if isinstance(extra, dict):
            payload.update(extra)
        return json.dumps(payload, ensure_ascii=False)


class HumanFormatter(logging.Formatter):
    def __init__(self) -> None:
        super().__init__("%(asctime)s %(levelname)-7s %(name)s | %(message)s", "%H:%M:%S")


def setup_logging(
    level: str = "INFO",
    *,
    json_output: bool = True,
    stream: TextIO | None = None,
) -> None:
    """配置根 logger。重复调用是幂等的（替换 handler，不叠加）。"""
    handler = logging.StreamHandler(stream or sys.stderr)
    handler.setFormatter(JsonFormatter() if json_output else HumanFormatter())
    root = logging.getLogger()
    for existing in list(root.handlers):
        root.removeHandler(existing)
    root.addHandler(handler)
    root.setLevel(level.upper())
    # httpx 每次请求都打一条 INFO，会淹掉 Agent 自己的日志。降噪但不静默（WARNING 仍可见）。
    logging.getLogger("httpx").setLevel(logging.WARNING)
