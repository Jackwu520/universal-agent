"""最终 LLM 请求追踪：只记录实际发给 Provider 的快照，不产生模型请求。

定位：这是 Provider 适配器层的旁路记录器，不是第二套 Agent Loop，也不是日志模板。
`begin()` 接收的是适配器已经序列化好的 payload，因此 messages/tools/参数 Schema 与
真正 HTTP body 同源；追踪失败一律吞掉，不能让模型调用失败。

存储：本地 JSONL + 有界裁剪，无数据库/Redis 依赖。完整内容只允许经管理面读取。
"""

from __future__ import annotations

import hashlib
import json
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from universal_agent.kernel.fs import atomic_write_text
from universal_agent.model.meter import chars_to_tokens
from universal_agent.model.types import (
    FinishChunk,
    LlmRequest,
    LlmTraceContext,
    ReasoningDelta,
    StreamChunk,
    TextDelta,
    ToolCallDelta,
    UsageChunk,
    new_llm_request_id,
)

# 用户要求的分类集合。缺失类别仍返回 0，便于前端稳定展示。
CATEGORIES: tuple[str, ...] = (
    "system_rules",
    "history_summary",
    "current_task",
    "long_term_memory",
    "agents_md",
    "experience",
    "skill",
    "tool_definitions",
    "tool_results",
    "tool_arguments",
    "strategy_hint",
    "user_input",
    "attachments",
)

_CATEGORY_LABELS: dict[str, str] = {
    "system_rules": "System Rules",
    "history_summary": "历史对话及摘要",
    "current_task": "当前任务与规划",
    "long_term_memory": "长期记忆",
    # 项目约定（AGENTS.md/CLAUDE.md）与长期记忆来源不同：前者是仓库随代码提交的规则，
    # 后者是运行时沉淀的经验。分开统计才能回答"这 6K 到底是记忆还是项目规范"。
    "agents_md": "项目约定 AGENTS.md",
    "experience": "经验记录",
    "skill": "Skill",
    "tool_definitions": "工具定义",
    "tool_results": "工具执行结果",
    # D01：assistant 消息里的 tool_calls.arguments（长文件写入参数可达数千字符），
    # 与"工具返回结果"分开统计，避免只看 role=tool 漏掉历史输入大头。
    "tool_arguments": "工具调用参数",
    "strategy_hint": "动态策略提示",
    "user_input": "用户当前输入",
    "attachments": "附件",
}

_PART_CATEGORY: dict[str, str] = {
    "identity": "system_rules",
    "rules": "system_rules",
    "extra_rules": "system_rules",
    "env": "system_rules",
    "goal": "current_task",
    "plan": "current_task",
    "task_state": "current_task",
    "task_dynamic": "current_task",
    "memory": "long_term_memory",
    "agents_md": "agents_md",
    "profile": "long_term_memory",
    "skills": "skill",
    "experience": "experience",
    "experience_hint": "experience",
    "strategy": "strategy_hint",
}

_SENSITIVE_KEYS = {
    "authorization",
    "api_key",
    "apikey",
    "cookie",
    "set_cookie",
    "token",
    "access_token",
    "refresh_token",
    "secret",
    "password",
    "x-ua-control-token",
}
_STRATEGY_MARK = "执行策略提示（程序生成）"
_SUMMARY_MARK = "【上下文已压缩】"


@dataclass(frozen=True, slots=True)
class LlmTraceConfig:
    enabled: bool
    root: Path
    max_records: int = 500
    max_bytes: int = 50_000_000
    retention_days: int = 14
    max_chars_per_field: int = 100_000

    @classmethod
    def from_settings(cls, settings: Any) -> LlmTraceConfig:
        root = getattr(settings, "llm_trace_dir", None) or (Path(settings.data_dir) / "llm-trace")
        return cls(
            enabled=bool(getattr(settings, "llm_trace_enabled", False)),
            root=Path(root),
            max_records=max(1, int(getattr(settings, "llm_trace_max_records", 500))),
            max_bytes=max(100_000, int(getattr(settings, "llm_trace_max_bytes", 50_000_000))),
            retention_days=max(1, int(getattr(settings, "llm_trace_retention_days", 14))),
            max_chars_per_field=max(
                2_000, int(getattr(settings, "llm_trace_max_chars_per_field", 100_000))
            ),
        )


def _utc_now() -> str:
    return datetime.now(UTC).isoformat()


def _stringify(value: Any) -> str:
    if isinstance(value, str):
        return value
    if value is None:
        return ""
    try:
        return json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)
    except (TypeError, ValueError):
        return str(value)


def _message_text(message: Any) -> str:
    if not isinstance(message, Mapping):
        return ""
    content = message.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, Sequence) and not isinstance(content, (str, bytes)):
        parts: list[str] = []
        for item in content:
            if isinstance(item, Mapping) and item.get("type") == "text":
                parts.append(str(item.get("text") or ""))
        return "\n".join(parts)
    return ""


def _sanitize(value: Any, cfg: LlmTraceConfig, *, key: str = "", depth: int = 0) -> Any:
    """脱敏 + 有界裁剪。只改诊断副本，绝不改真正发送的 payload。"""
    if depth > 24:
        return "[trimmed: depth]"
    if isinstance(key, str) and key.lower() in _SENSITIVE_KEYS:
        return "[REDACTED]"
    if isinstance(value, str):
        if value.startswith("data:"):
            head = value.split(",", 1)[0]
            raw_len = len(value)
            digest = hashlib.sha256(value.encode("utf-8", errors="replace")).hexdigest()[:16]
            return {
                "kind": "image_data_ref",
                "media": head,
                "bytes": raw_len,
                "sha256_16": digest,
            }
        if len(value) > cfg.max_chars_per_field:
            return {
                "kind": "truncated_text",
                "chars": len(value),
                "preview": value[: cfg.max_chars_per_field],
            }
        return value
    if isinstance(value, Mapping):
        result: dict[str, Any] = {}
        for sub_key, sub_value in value.items():
            result[str(sub_key)] = _sanitize(sub_value, cfg, key=str(sub_key), depth=depth + 1)
        return result
    if isinstance(value, (list, tuple)):
        return [_sanitize(item, cfg, key=key, depth=depth + 1) for item in value]
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return str(value)


def _category_for_part(key: str, text: str) -> str:
    if _STRATEGY_MARK in text:
        return "strategy_hint"
    if "经验" in key.lower() or "experience" in key.lower():
        return "experience"
    return _PART_CATEGORY.get(key, "system_rules")


def _split_strategy(text: str) -> tuple[str, str]:
    """任务状态块里策略提示是明确的一行，按标记拆出来单独归类是安全的。"""
    if _STRATEGY_MARK not in text:
        return text, ""
    before, _, after = text.partition(_STRATEGY_MARK)
    return before, (_STRATEGY_MARK + after)


def classify_context(
    payload: Mapping[str, Any],
    sections: Sequence[Any],
) -> list[dict[str, Any]]:
    """对**最终 payload** 做来源分类与字符/token 估算。

    估算口径复用 `chars_to_tokens`，明确标记为估算；Provider 实际 token 另记在 usage 中。
    """
    buckets: dict[str, dict[str, Any]] = {
        key: {"category": key, "label": label, "chars": 0, "tokens_estimate": 0, "sources": []}
        for key, label in _CATEGORY_LABELS.items()
    }

    def add(key: str, text: str, source: str) -> None:
        if not text:
            return
        bucket = buckets.setdefault(
            key, {"category": key, "label": key, "chars": 0, "tokens_estimate": 0, "sources": []}
        )
        bucket["chars"] += len(text)
        bucket["tokens_estimate"] += chars_to_tokens(text)
        if source not in bucket["sources"] and len(bucket["sources"]) < 8:
            bucket["sources"].append(source)

    used_system_sections = False
    if sections:
        for section in sections:
            key = str(getattr(section, "key", "") or "")
            title = str(getattr(section, "title", "") or "")
            text = str(getattr(section, "body", "") or getattr(section, "text", "") or "")
            body, strategy = _split_strategy(text)
            category = _category_for_part(key, text)
            add(category, body, f"prompt:{key}" if not title else f"prompt:{key}:{title}")
            if strategy:
                add("strategy_hint", strategy, f"prompt:{key}:strategy")
            used_system_sections = True

    messages = payload.get("messages")
    if not isinstance(messages, Sequence) or isinstance(messages, (str, bytes)):
        messages = []
    last_user_index = -1
    for index, message in enumerate(messages):
        if isinstance(message, Mapping) and message.get("role") == "user":
            if not _message_text(message).strip().startswith(_SUMMARY_MARK):
                last_user_index = index
    for index, message in enumerate(messages):
        if not isinstance(message, Mapping):
            continue
        role = str(message.get("role") or "")
        text = _message_text(message)
        if role == "system":
            # 有 BuiltPrompt 分节时已逐节统计；否则回退到整条 system，避免漏账。
            if not used_system_sections:
                add("system_rules", text, "message:system")
            continue
        if role == "tool":
            add("tool_results", text, "message:tool")
            continue
        if role == "assistant":
            add("history_summary", text, "message:assistant")
            # D01：真实 wire format 里 tool_calls 是 assistant 消息的**顶层字段**
            # （openai_compat.to_openai_messages 生成），每项 type="function"、
            # function.arguments 是 JSON 字符串。过去只统计 content 的 text part，
            # 整条参数（长文件可达数千字符）被漏掉。单列一类，与工具结果分开。
            calls = message.get("tool_calls")
            if isinstance(calls, Sequence) and not isinstance(calls, (str, bytes)):
                for call in calls:
                    if not isinstance(call, Mapping):
                        continue
                    function = call.get("function")
                    if isinstance(function, Mapping):
                        add(
                            "tool_arguments",
                            _stringify(function.get("arguments")),
                            "message:tool_call:function",
                        )
            # 兼容 content 数组内嵌 type=tool_call 的内部形态（自定义适配器/旧导出）。
            # 真实 wire 的 content 是 str/None，不会与顶层 tool_calls 重复计数。
            content = message.get("content")
            if isinstance(content, Sequence) and not isinstance(content, (str, bytes)):
                for item in content:
                    if isinstance(item, Mapping) and item.get("type") == "tool_call":
                        add(
                            "tool_arguments",
                            _stringify(item.get("arguments")),
                            "message:content:tool_call",
                        )
            continue
        if role == "user":
            if text.strip().startswith(_SUMMARY_MARK):
                add("history_summary", text, "message:summary")
                continue
            content = message.get("content")
            if isinstance(content, Sequence) and not isinstance(content, (str, bytes)):
                for item in content:
                    if not isinstance(item, Mapping):
                        continue
                    if item.get("type") == "image_url":
                        add("attachments", "image", "message:image_url")
                    elif item.get("type") == "text":
                        add(
                            "user_input" if index == last_user_index else "history_summary",
                            str(item.get("text") or ""),
                            "message:user:text",
                        )
            elif index == last_user_index:
                add("user_input", text, "message:user")
            else:
                add("history_summary", text, "message:user_history")
    tools = payload.get("tools")
    if isinstance(tools, Sequence) and not isinstance(tools, (str, bytes)):
        for tool in tools:
            if isinstance(tool, Mapping):
                add("tool_definitions", _stringify(tool), "payload:tools")

    rows = [buckets[key] for key in CATEGORIES]
    for row in rows:
        row["estimated"] = True
    return rows


@dataclass(slots=True)
class LlmTraceHandle:
    store: LlmTraceStore
    record: dict[str, Any]
    notify: Callable[[dict[str, Any]], None] | None = None
    _started: float = field(default_factory=time.perf_counter)
    _text_parts: list[str] = field(default_factory=list)
    _reasoning_parts: list[str] = field(default_factory=list)
    _tool_calls: dict[int, dict[str, Any]] = field(default_factory=dict)
    _usage: dict[str, int] = field(default_factory=dict)
    _finished: bool = False

    def on_chunk(self, chunk: StreamChunk) -> None:
        try:
            # 用联合类型收窄而不是 getattr：既让 mypy 满意，也避免拼错字段名时静默漏记。
            if isinstance(chunk, (TextDelta, ReasoningDelta)):
                if chunk.text:
                    if self.record["first_token_ms"] is None:
                        self.record["first_token_ms"] = int(
                            (time.perf_counter() - self._started) * 1000
                        )
                    if isinstance(chunk, TextDelta):
                        self._text_parts.append(chunk.text)
                    else:
                        self._reasoning_parts.append(chunk.text)
            elif isinstance(chunk, ToolCallDelta):
                if self.record["first_token_ms"] is None:
                    self.record["first_token_ms"] = int(
                        (time.perf_counter() - self._started) * 1000
                    )
                call = self._tool_calls.setdefault(
                    chunk.index, {"id": None, "name": None, "arguments": ""}
                )
                if chunk.id:
                    call["id"] = chunk.id
                if chunk.name:
                    call["name"] = chunk.name
                call["arguments"] += chunk.arguments_delta
            elif isinstance(chunk, UsageChunk):
                usage = chunk.usage
                self._usage = {
                    "input_tokens": usage.input_tokens,
                    "output_tokens": usage.output_tokens,
                    "cache_read_tokens": usage.cache_read_tokens,
                    "cache_write_tokens": usage.cache_write_tokens,
                    "reasoning_tokens": usage.reasoning_tokens,
                }
            elif isinstance(chunk, FinishChunk):
                self.record["response"]["finish_reason"] = str(chunk.reason)
                if chunk.error is not None:
                    self.record["error"] = {
                        "code": str(chunk.error.code or ""),
                        "message": str(chunk.error.message or ""),
                    }
        except Exception:  # 追踪失败不得影响模型调用
            self.record.setdefault("notes", []).append("trace chunk failed")

    def finish(self, *, error: BaseException | None = None, cancelled: bool = False) -> None:
        if self._finished:
            return
        self._finished = True
        try:
            elapsed = time.perf_counter() - self._started
            self.record["duration_ms"] = int(elapsed * 1000)
            self.record["ended_at"] = _utc_now()
            self.record["response"]["text"] = "".join(self._text_parts)
            self.record["response"]["reasoning"] = "".join(self._reasoning_parts)
            calls: list[dict[str, Any]] = []
            for index in sorted(self._tool_calls):
                call = dict(self._tool_calls[index])
                raw_args = call.pop("arguments", "")
                try:
                    call["arguments"] = json.loads(raw_args) if raw_args else {}
                except json.JSONDecodeError:
                    call["arguments"] = raw_args[: self.store.config.max_chars_per_field]
                calls.append(call)
            self.record["response"]["tool_calls"] = calls
            self.record["tokens"]["provider"] = self._usage
            if cancelled:
                self.record["status"] = "cancelled"
            elif error is not None or self.record.get("error"):
                self.record["status"] = "error"
                if error is not None:
                    self.record["error"] = {
                        "code": str(getattr(error, "code", type(error).__name__)),
                        "message": str(error)[:2000],
                    }
            else:
                self.record["status"] = "ok"
            self.store._append(self.record)
            if self.notify is not None:
                self.notify(self.summary())
        except Exception:
            # 绝不把追踪失败抛回 Provider 调用链。
            return

    def summary(self) -> dict[str, Any]:
        return {
            "request_id": self.record.get("request_id"),
            "session_id": self.record.get("session_id"),
            "turn_id": self.record.get("turn_id"),
            "step_id": self.record.get("step_id"),
            "task_id": self.record.get("task_id"),
            "agent_role": self.record.get("agent_role"),
            "parent_session_id": self.record.get("parent_session_id"),
            "model": self.record.get("model"),
            "provider": self.record.get("provider"),
            "status": self.record.get("status"),
            "attempt": self.record.get("attempt"),
            "retry_group": self.record.get("retry_group"),
            "duration_ms": self.record.get("duration_ms"),
            "first_token_ms": self.record.get("first_token_ms"),
            "tokens": self.record.get("tokens"),
            "tool_calls": len(self.record.get("response", {}).get("tool_calls", [])),
            "error": self.record.get("error"),
            "started_at": self.record.get("started_at"),
        }


def _concurrency_summary(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """从原始时间戳派生并发指标（TASK-06）。

    - ``sum_duration_ms``：各请求耗时之和——并行段会被重复计入。
    - ``wall_span_ms``：最早开始到最晚结束的墙钟跨度——真实耗时下界。
    - ``overlap_ms``：可确认的并发重叠时间 = 耗时之和 − 墙钟跨度（下界估计，
      仅当请求区间连续覆盖时精确；有空档时它仍反映"被重复计入的并行时间"）。
    - ``peak_concurrent``：扫描开始/结束事件得到的并发峰值。
    全部是纯计算，不引入额外模型请求，也不改任何落盘记录。
    """
    intervals: list[tuple[float, float]] = []
    total = 0
    for row in rows:
        start = row.get("started_ts")
        duration = row.get("duration_ms")
        if not isinstance(start, (int, float)) or not isinstance(duration, (int, float)):
            continue
        intervals.append((float(start), float(start) + float(duration) / 1000.0))
        total += int(duration)
    if not intervals:
        return {
            "requests": 0,
            "sum_duration_ms": 0,
            "wall_span_ms": 0,
            "overlap_ms": 0,
            "peak_concurrent": 0,
        }
    earliest = min(item[0] for item in intervals)
    latest = max(item[1] for item in intervals)
    wall_ms = int((latest - earliest) * 1000)
    events: list[tuple[float, int]] = []
    for start, end in intervals:
        events.append((start, 1))
        events.append((end, -1))
    events.sort(key=lambda item: (item[0], item[1]))
    current = 0
    peak = 0
    for _, delta in events:
        current += delta
        peak = max(peak, current)
    return {
        "requests": len(intervals),
        "sum_duration_ms": total,
        "wall_span_ms": wall_ms,
        "overlap_ms": max(0, total - wall_ms),
        "peak_concurrent": peak,
    }


class LlmTraceStore:
    """本地 JSONL 追踪存储。读接口只返回脱敏后的副本。"""

    def __init__(self, config: LlmTraceConfig) -> None:
        self.config = config
        self.path = config.root / "requests.jsonl"
        self._lock = threading.Lock()
        if config.enabled:
            with self._lock:
                config.root.mkdir(parents=True, exist_ok=True)

    @classmethod
    def from_settings(cls, settings: Any) -> LlmTraceStore:
        return cls(LlmTraceConfig.from_settings(settings))

    def begin(self, request: LlmRequest, payload: Mapping[str, Any]) -> LlmTraceHandle | None:
        if not self.config.enabled:
            return None
        try:
            ctx: LlmTraceContext | None = request.trace_context
            request_id = ctx.request_id if ctx is not None else new_llm_request_id()
            safe_payload = _sanitize(payload, self.config)
            context_rows = classify_context(payload, ctx.sections if ctx is not None else ())
            estimated = sum(int(row["tokens_estimate"]) for row in context_rows)
            # request_config 必须同样脱敏：不能因为 payload 顶层出现凭据键就原样落盘。
            request_config = _sanitize(
                {k: v for k, v in payload.items() if k not in {"messages", "tools"}},
                self.config,
            )
            # system 按来源分节的轻量索引：只记 key/title/偏移/字数，不重复存正文
            # （正文已在 request.messages 的 system 里）。前端据此把 system 渲染成
            # 带醒目来源标题的分节，而不是一整块没法分辨变化的文本。
            system_sections: list[dict[str, Any]] = []
            offset = 0
            for section in ctx.sections if ctx is not None else ():
                size = int(section.chars) if section.chars else len(section.body)
                system_sections.append(
                    {
                        "key": section.key,
                        "title": section.title,
                        "offset": offset,
                        "chars": size,
                    }
                )
                offset += size + 2
            record: dict[str, Any] = {
                "request_id": request_id,
                "session_id": ctx.session_id if ctx is not None else request.session_id,
                "turn_id": ctx.turn_id if ctx is not None else None,
                "step_id": ctx.step_id if ctx is not None else None,
                "task_id": ctx.task_id if ctx is not None else None,
                "agent_role": ctx.agent_role if ctx is not None else "primary",
                "parent_session_id": ctx.parent_session_id if ctx is not None else None,
                "source": ctx.source if ctx is not None else "agent_loop",
                "provider": ctx.provider if ctx is not None and ctx.provider else "",
                "model": str(payload.get("model") or request.model),
                "attempt": ctx.attempt if ctx is not None else 1,
                "retry_group": ctx.retry_group if ctx is not None else None,
                # TASK-06：工具发现额外请求次数（累计），供面板区分发现开销。
                "discovery_queries": ctx.discovery_queries if ctx is not None else 0,
                "status": "running",
                "started_at": _utc_now(),
                "started_ts": time.time(),
                "ended_at": None,
                "duration_ms": None,
                "first_token_ms": None,
                "request_config": request_config,
                "request": safe_payload,
                "system_sections": system_sections,
                "context": context_rows,
                "response": {
                    "text": "",
                    "reasoning": "",
                    "tool_calls": [],
                    "finish_reason": None,
                },
                "tokens": {
                    "estimated_input": estimated,
                    "estimated": True,
                    "provider": {},
                },
                "error": None,
                "notes": [],
            }
            notify = getattr(ctx, "notify", None) if ctx is not None else None
            return LlmTraceHandle(self, record, notify if callable(notify) else None)
        except Exception:
            return None

    def _append(self, record: dict[str, Any]) -> None:
        if not self.config.enabled:
            return
        try:
            line = json.dumps(record, ensure_ascii=False, default=str) + "\n"
            with self._lock:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                self.path.open("a", encoding="utf-8").write(line)
                self._trim_locked()
        except Exception:
            return

    def _trim_locked(self) -> None:
        if not self.path.exists():
            return
        try:
            lines = self.path.read_text(encoding="utf-8").splitlines()
            cutoff = time.time() - self.config.retention_days * 86_400
            kept: list[str] = []
            for line in lines:
                try:
                    row = json.loads(line)
                    if float(row.get("started_ts") or 0) < cutoff:
                        continue
                except (TypeError, ValueError, json.JSONDecodeError):
                    continue
                kept.append(line)
            while len(kept) > self.config.max_records:
                kept.pop(0)
            payload = "\n".join(kept) + ("\n" if kept else "")
            if len(payload.encode("utf-8")) > self.config.max_bytes:
                while kept and len(payload.encode("utf-8")) > self.config.max_bytes:
                    kept.pop(0)
                    payload = "\n".join(kept) + ("\n" if kept else "")
            atomic_write_text(self.path, payload)
        except OSError:
            return

    def _records(self) -> list[dict[str, Any]]:
        if not self.path.exists():
            return []
        result: list[dict[str, Any]] = []
        for line in self.path.read_text(encoding="utf-8").splitlines():
            try:
                result.append(json.loads(line))
            except json.JSONDecodeError:
                continue
        return result

    def status(self) -> dict[str, Any]:
        records = self._records()
        return {
            "enabled": self.config.enabled,
            "path": str(self.path),
            "records": len(records),
            "max_records": self.config.max_records,
            "max_bytes": self.config.max_bytes,
            "retention_days": self.config.retention_days,
            "last_request_at": records[-1].get("started_at") if records else None,
            "categories": [{"key": key, "label": label} for key, label in _CATEGORY_LABELS.items()],
        }

    @staticmethod
    def _summary(record: Mapping[str, Any]) -> dict[str, Any]:
        tokens = record.get("tokens") or {}
        provider = tokens.get("provider") or {}
        calls = (record.get("response") or {}).get("tool_calls") or []
        # 列表直接展示本轮实际调用的工具名，省得逐条点开详情看。
        # 名字可能因流式丢失去空，过滤掉空串，只留真实名字。
        tool_names = [str(c.get("name")) for c in calls if isinstance(c, Mapping) and c.get("name")]
        return {
            key: record.get(key)
            for key in (
                "request_id",
                "session_id",
                "turn_id",
                "step_id",
                "task_id",
                "agent_role",
                "parent_session_id",
                "model",
                "provider",
                "status",
                "attempt",
                "retry_group",
                "discovery_queries",
                "duration_ms",
                "first_token_ms",
                "error",
                "started_at",
                # TASK-06：并发派生指标需要原始时间戳（list_requests._concurrency_summary 用）。
                "started_ts",
            )
        } | {
            "estimated_input_tokens": tokens.get("estimated_input", 0),
            "input_tokens": provider.get("input_tokens", 0),
            "output_tokens": provider.get("output_tokens", 0),
            "cache_read_tokens": provider.get("cache_read_tokens", 0),
            "tool_calls": len(calls),
            "tool_names": tool_names,
        }

    def list_requests(
        self,
        *,
        session_id: str | None = None,
        role: str | None = None,
        turn_id: int | None = None,
        step_id: int | None = None,
        task_id: str | None = None,
        retry_group: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> dict[str, Any]:
        rows = self._records()
        filtered = []
        for row in rows:
            if session_id and row.get("session_id") != session_id:
                continue
            if role and row.get("agent_role") != role:
                continue
            if turn_id is not None and row.get("turn_id") != turn_id:
                continue
            if step_id is not None and row.get("step_id") != step_id:
                continue
            if task_id and row.get("task_id") != task_id:
                continue
            if retry_group and row.get("retry_group") != retry_group:
                continue
            filtered.append(self._summary(row))
        filtered.reverse()
        # TASK-06：并发重叠 vs 耗时之和——纯函数按原始时间戳派生，无额外模型调用。
        # 面板可据此区分"墙钟跨度"（含并行重叠）与"各请求耗时累加"（会重复计并行段）。
        concurrency = _concurrency_summary(filtered)
        return {
            "total": len(filtered),
            "items": filtered[offset : offset + limit],
            "concurrency": concurrency,
        }

    def get(self, request_id: str) -> dict[str, Any] | None:
        for row in self._records():
            if row.get("request_id") == request_id:
                return row
        return None

    def raw_json(self, request_id: str) -> str | None:
        row = self.get(request_id)
        if row is None:
            return None
        return json.dumps(row.get("request") or {}, ensure_ascii=False, indent=2)

    def export(self, *, session_id: str | None = None) -> str:
        rows = self._records()
        if session_id:
            rows = [row for row in rows if row.get("session_id") == session_id]
        return json.dumps(rows, ensure_ascii=False, indent=2)

    def diff(self, left_id: str, right_id: str) -> dict[str, Any] | None:
        left = self.get(left_id)
        right = self.get(right_id)
        if left is None or right is None:
            return None
        left_rows = {row["category"]: row for row in left.get("context", [])}
        right_rows = {row["category"]: row for row in right.get("context", [])}
        categories: list[dict[str, Any]] = []
        for key in CATEGORIES:
            before = left_rows.get(key, {})
            after = right_rows.get(key, {})
            categories.append(
                {
                    "category": key,
                    "label": _CATEGORY_LABELS[key],
                    "chars_before": before.get("chars", 0),
                    "chars_after": after.get("chars", 0),
                    "tokens_before": before.get("tokens_estimate", 0),
                    "tokens_after": after.get("tokens_estimate", 0),
                }
            )

        def tool_names(row: dict[str, Any]) -> set[str]:
            names: set[str] = set()
            tools = (row.get("request") or {}).get("tools") or []
            for tool in tools:
                if isinstance(tool, Mapping):
                    func = tool.get("function")
                    if isinstance(func, Mapping) and func.get("name"):
                        names.add(str(func["name"]))
            return names

        before_tools = tool_names(left)
        after_tools = tool_names(right)
        left_messages = len((left.get("request") or {}).get("messages") or [])
        right_messages = len((right.get("request") or {}).get("messages") or [])
        return {
            "before": self._summary(left),
            "after": self._summary(right),
            "categories": categories,
            "messages": {"before": left_messages, "after": right_messages},
            "tools_added": sorted(after_tools - before_tools),
            "tools_removed": sorted(before_tools - after_tools),
            "note": "token 列为估算值；provider 实际用量见每次请求的 tokens.provider",
        }


__all__ = [
    "CATEGORIES",
    "LlmTraceConfig",
    "LlmTraceHandle",
    "LlmTraceStore",
    "classify_context",
]
