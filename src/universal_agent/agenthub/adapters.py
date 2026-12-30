"""外部编码智能体单聊适配器（Agent Hub M1）。

职责边界：

- 只负责把"用户的一句话"拼成白名单内的非交互启动命令，并把 CLI 输出的 JSONL
  解析成统一的 `CliEvent` 流；进程管理、落盘、SSE 帧广播在 `runner.py`。
- 只内置 `claude-code`（`stream-json`）与 `codex`（`exec --json`）两个首批适配器；
  其余发现到的 CLI 仍只在发现页展示，未适配前不允许绑定到会话。
- 不读取、不注入任何凭据；不追加跳过权限/沙箱类危险参数（Codex 显式只读沙箱，
  Claude Code 沿用其自身权限策略，由该 CLI 管理）。
- 解析器对未知事件、坏 JSON、版本差异一律宽容跳过，绝不因为多出一种事件类型
  就让整轮对话失败。
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Protocol

from universal_agent.agenthub.appserver import SERVER_REQUEST_DECISION, SERVER_REQUEST_DENIED

# —— 归一化事件 ——


@dataclass(frozen=True, slots=True)
class CliThread:
    """CLI 自己的会话/线程 id（续聊用）。"""

    thread_id: str


@dataclass(frozen=True, slots=True)
class CliText:
    """助手正文增量（或整段，取决于 CLI 是否支持增量流）。"""

    text: str


@dataclass(frozen=True, slots=True)
class CliReasoning:
    """思考/推理增量。"""

    text: str


@dataclass(frozen=True, slots=True)
class CliToolStart:
    call_id: str
    name: str
    arguments: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class CliToolEnd:
    call_id: str
    ok: bool
    output: str = ""


@dataclass(frozen=True, slots=True)
class CliMessageDone:
    """一条助手消息的边界：runner 据此把累计文本落盘为 `assistant/message`。"""


@dataclass(frozen=True, slots=True)
class CliUsage:
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0


@dataclass(frozen=True, slots=True)
class CliNotice:
    """非致命提示（例如 CLI 自己上报的警告）。"""

    text: str


@dataclass(frozen=True, slots=True)
class CliFinished:
    """CLI 明确给出的本轮终局（结果事件 / turn.failed / error）。"""

    ok: bool
    error: str | None = None


type CliEvent = (
    CliThread
    | CliText
    | CliReasoning
    | CliToolStart
    | CliToolEnd
    | CliMessageDone
    | CliUsage
    | CliNotice
    | CliFinished
)


class CliParser(Protocol):
    def feed(self, line: str) -> list[CliEvent]: ...


class CliAdapter(Protocol):
    agent_id: str

    def build_command(
        self,
        executable: str,
        prompt: str,
        *,
        thread_id: str | None = None,
        write: bool = False,
        model: str | None = None,
    ) -> tuple[list[str], str | None]: ...

    def new_parser(self) -> CliParser: ...


# 超过这个长度就不把 prompt 放进 argv（Windows 整条命令行上限 32k），改走 stdin。
_PROMPT_ARGV_LIMIT = 6000


def _prompt_via_stdin(prompt: str) -> bool:
    """提示词是否改走 stdin：过长，或含换行（Windows `.cmd` 垫片经 cmd.exe 解析时
    引号内的换行会被截断/注入命令，多行群聊上下文必须走 stdin 才可靠）。
    """
    return len(prompt) > _PROMPT_ARGV_LIMIT or "\n" in prompt or "\r" in prompt


# —— 公共解析助手 ——


def _as_dict(value: Any) -> dict[str, Any] | None:
    return dict(value) if isinstance(value, Mapping) else None


def _as_int(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        return 0
    return value if value > 0 else 0


def _load_object(line: str) -> dict[str, Any] | None:
    """宽容解析一行 JSON：忽略空行、日志前缀与非 JSON 噪声。"""
    text = line.strip()
    if not text:
        return None
    if not text.startswith("{"):
        start = text.find("{")
        if start < 0:
            return None
        text = text[start:]
    try:
        parsed = json.loads(text)
    except ValueError:
        return None
    return parsed if isinstance(parsed, dict) else None


def _flatten_content(raw: Any) -> str:
    """把各家的 `content`（字符串 / block 列表 / 嵌套对象）压成可读文本。"""
    if raw is None:
        return ""
    if isinstance(raw, str):
        return raw
    if isinstance(raw, list):
        parts: list[str] = []
        for block in raw:
            if isinstance(block, str):
                parts.append(block)
            elif isinstance(block, Mapping):
                if isinstance(block.get("text"), str):
                    parts.append(block["text"])
                elif block.get("content") is not None:
                    parts.append(_flatten_content(block.get("content")))
            elif block is not None:
                parts.append(str(block))
        return "\n".join(part for part in parts if part)
    if isinstance(raw, Mapping):
        for key in ("text", "content", "output", "message"):
            value = raw.get(key)
            if value is not None:
                return _flatten_content(value)
        return json.dumps(dict(raw), ensure_ascii=False)
    return str(raw)


def _parse_usage(raw: Any) -> CliUsage | None:
    if not isinstance(raw, Mapping):
        return None
    input_tokens = _as_int(raw.get("input_tokens"))
    output_tokens = _as_int(raw.get("output_tokens"))
    cache_read = _as_int(raw.get("cache_read_input_tokens")) or _as_int(
        raw.get("cached_input_tokens")
    )
    cache_read = cache_read or _as_int(raw.get("cache_read_tokens"))
    cache_write = _as_int(raw.get("cache_creation_input_tokens")) or _as_int(
        raw.get("cache_write_tokens")
    )
    if not any((input_tokens, output_tokens, cache_read, cache_write)):
        return None
    return CliUsage(
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        cache_read_tokens=cache_read,
        cache_write_tokens=cache_write,
    )


# —— Claude Code（-p --output-format stream-json --verbose） ——


class ClaudeStreamParser:
    """解析 `claude -p ... --output-format stream-json --verbose` 的 JSONL 输出。

    兼容两种模式：
    - 带 `--include-partial-messages`：正文/思考通过 `stream_event` 增量下发，
      随后的 `assistant` 完整消息只用于补工具调用与消息边界（不重复发文本）；
    - 老版本/不支持增量：只收到 `assistant` 完整消息时整段作为一次 `CliText` 下发。
    """

    def __init__(self) -> None:
        self._streamed_text = False
        self._streamed_thinking = False
        self._tool_ids: set[str] = set()
        self._seen_messages: set[str] = set()

    def feed(self, line: str) -> list[CliEvent]:
        obj = _load_object(line)
        if obj is None:
            return []
        return self._handle(obj)

    def _handle(self, obj: dict[str, Any]) -> list[CliEvent]:
        events: list[CliEvent] = []
        session_id = obj.get("session_id")
        if isinstance(session_id, str) and session_id:
            events.append(CliThread(session_id))

        kind = obj.get("type")
        if kind == "stream_event":
            events.extend(self._stream_event(obj.get("event")))
            return events
        if kind == "assistant":
            events.extend(self._assistant_event(obj))
            return events
        if kind == "user":
            events.extend(self._user_event(obj))
            return events
        if kind == "result":
            usage = _parse_usage(obj.get("usage"))
            if usage is not None:
                events.append(usage)
            is_error = bool(obj.get("is_error"))
            subtype = obj.get("subtype")
            error: str | None = None
            if is_error or (isinstance(subtype, str) and subtype.startswith("error")):
                raw_error = obj.get("result") or obj.get("error") or subtype
                error = _flatten_content(raw_error) or "Claude Code 执行失败"
                is_error = True
            events.append(CliFinished(ok=not is_error, error=error))
            return events
        # system/init、status、control_response 等：线程 id 已取，其余忽略。
        return events

    def _assistant_event(self, obj: dict[str, Any]) -> list[CliEvent]:
        events: list[CliEvent] = []
        message = obj.get("message")
        if not isinstance(message, Mapping):
            return events
        message_id = message.get("id")
        if isinstance(message_id, str) and message_id:
            if message_id in self._seen_messages:
                # 同一条消息重复上报（流式聚合 / 版本差异）：不重复发文本与工具。
                return events
            self._seen_messages.add(message_id)
        content = message.get("content")
        if isinstance(content, list):
            for block in content:
                if not isinstance(block, Mapping):
                    continue
                btype = block.get("type")
                if btype == "text":
                    text = block.get("text")
                    if isinstance(text, str) and text and not self._streamed_text:
                        events.append(CliText(text))
                elif btype in ("thinking", "reasoning"):
                    text = block.get("thinking") or block.get("text")
                    if isinstance(text, str) and text and not self._streamed_thinking:
                        events.append(CliReasoning(text))
                elif btype == "tool_use":
                    call_id = block.get("id")
                    name = block.get("name")
                    if (
                        isinstance(call_id, str)
                        and call_id
                        and isinstance(name, str)
                        and name
                        and call_id not in self._tool_ids
                    ):
                        self._tool_ids.add(call_id)
                        arguments = _as_dict(block.get("input")) or {}
                        events.append(CliToolStart(call_id=call_id, name=name, arguments=arguments))
        events.append(CliMessageDone())
        self._streamed_text = False
        self._streamed_thinking = False
        return events

    def _user_event(self, obj: dict[str, Any]) -> list[CliEvent]:
        events: list[CliEvent] = []
        message = obj.get("message")
        content = message.get("content") if isinstance(message, Mapping) else obj.get("content")
        if not isinstance(content, list):
            return events
        for block in content:
            if not isinstance(block, Mapping) or block.get("type") != "tool_result":
                continue
            call_id = block.get("tool_use_id")
            if not isinstance(call_id, str) or not call_id:
                continue
            events.append(
                CliToolEnd(
                    call_id=call_id,
                    ok=not bool(block.get("is_error")),
                    output=_flatten_content(block.get("content")),
                )
            )
        return events

    def _stream_event(self, event: Any) -> list[CliEvent]:
        if not isinstance(event, Mapping):
            return []
        if event.get("type") != "content_block_delta":
            return []
        delta = event.get("delta")
        if not isinstance(delta, Mapping):
            return []
        dtype = delta.get("type")
        if dtype == "text_delta":
            text = delta.get("text")
            if isinstance(text, str) and text:
                self._streamed_text = True
                return [CliText(text)]
        elif dtype == "thinking_delta":
            text = delta.get("thinking")
            if isinstance(text, str) and text:
                self._streamed_thinking = True
                return [CliReasoning(text)]
        return []


class ClaudeAdapter:
    agent_id = "claude-code"

    def build_command(
        self,
        executable: str,
        prompt: str,
        *,
        thread_id: str | None = None,
        write: bool = False,
        model: str | None = None,
    ) -> tuple[list[str], str | None]:
        flags = ["--output-format", "stream-json", "--verbose", "--include-partial-messages"]
        if write:
            # 写任务（M3）：只在用户已授予写令牌、且工作目录是独立 worktree 时启用。
            # 只放行文件编辑（acceptEdits），不跳过权限询问，也不授予任意命令执行。
            flags.extend(["--permission-mode", "acceptEdits"])
        if model:
            flags.extend(["--model", model])
        if thread_id:
            flags.extend(["--resume", thread_id])
        if _prompt_via_stdin(prompt):
            # `-p` 不带提示词时从 stdin 读取；避免超长/多行命令行在 Windows 上被截断。
            return [executable, "-p", *flags], prompt
        return [executable, "-p", prompt, *flags], None

    def new_parser(self) -> ClaudeStreamParser:
        return ClaudeStreamParser()


# —— Codex（codex exec --json，只读沙箱） ——


def _codex_tool_spec(kind: Any, item: Mapping[str, Any]) -> tuple[str, dict[str, Any]] | None:
    if kind == "command_execution":
        command = item.get("command")
        return "shell", {
            "command": command if isinstance(command, str) else _flatten_content(command)
        }
    if kind == "mcp_tool_call":
        server = item.get("server")
        tool = item.get("tool")
        if isinstance(server, str) and server and isinstance(tool, str) and tool:
            name = f"{server}.{tool}"
        else:
            name = str(tool or server or "mcp_tool")
        arguments = _as_dict(item.get("arguments")) or {}
        return name, arguments
    if kind == "file_change":
        changes = item.get("changes")
        return "apply_patch", {"changes": changes if isinstance(changes, list) else []}
    if kind == "web_search":
        query = item.get("query")
        return "web_search", {"query": query if isinstance(query, str) else ""}
    return None


class CodexExecParser:
    """解析 `codex exec --json` 的事件流（thread/item/turn 三层）。"""

    def __init__(self) -> None:
        self._started: set[str] = set()
        self._completed: set[str] = set()
        self._seq = 0

    def feed(self, line: str) -> list[CliEvent]:
        obj = _load_object(line)
        if obj is None:
            return []
        return self._handle(obj)

    def _item_id(self, item: Mapping[str, Any]) -> str:
        raw = item.get("id")
        if isinstance(raw, str) and raw:
            return raw
        self._seq += 1
        return f"codex-item-{self._seq}"

    def _handle(self, obj: dict[str, Any]) -> list[CliEvent]:
        kind = obj.get("type")
        if kind == "thread.started":
            thread_id = obj.get("thread_id")
            return [CliThread(thread_id)] if isinstance(thread_id, str) and thread_id else []
        if kind == "item.started":
            item = obj.get("item")
            return self._start_item(item) if isinstance(item, Mapping) else []
        if kind == "item.completed":
            item = obj.get("item")
            return self._complete_item(item) if isinstance(item, Mapping) else []
        if kind == "turn.completed":
            events: list[CliEvent] = []
            usage = _parse_usage(obj.get("usage"))
            if usage is not None:
                events.append(usage)
            events.append(CliFinished(ok=True))
            return events
        if kind == "turn.failed":
            error = obj.get("error")
            message = _flatten_content(error) if error is not None else ""
            return [CliFinished(ok=False, error=message or "Codex 执行失败")]
        if kind == "error":
            message = _flatten_content(obj.get("message") or obj.get("error"))
            return [CliFinished(ok=False, error=message or "Codex 执行出错")]
        # turn.started、item.updated 等：忽略。
        return []

    def _start_item(self, item: Mapping[str, Any]) -> list[CliEvent]:
        item_id = self._item_id(item)
        if item_id in self._started:
            return []
        spec = _codex_tool_spec(item.get("type"), item)
        if spec is None:
            return []
        name, arguments = spec
        self._started.add(item_id)
        return [CliToolStart(call_id=item_id, name=name, arguments=arguments)]

    def _complete_item(self, item: Mapping[str, Any]) -> list[CliEvent]:
        item_id = self._item_id(item)
        if item_id in self._completed:
            return []
        kind = item.get("type")
        events: list[CliEvent] = []
        if kind == "agent_message":
            text = item.get("text")
            if isinstance(text, str) and text:
                events.append(CliText(text))
            events.append(CliMessageDone())
            self._completed.add(item_id)
            return events
        if kind == "reasoning":
            text = item.get("text") or item.get("summary")
            if isinstance(text, str) and text:
                events.append(CliReasoning(text))
            self._completed.add(item_id)
            return events
        if item_id not in self._started:
            spec = _codex_tool_spec(kind, item)
            if spec is not None:
                self._started.add(item_id)
                events.append(CliToolStart(call_id=item_id, name=spec[0], arguments=spec[1]))
        if kind == "command_execution":
            exit_code = item.get("exit_code")
            status = item.get("status")
            ok = exit_code in (0, None) and status in ("completed", None)
            output = _flatten_content(item.get("aggregated_output"))
            events.append(CliToolEnd(call_id=item_id, ok=bool(ok), output=output))
        elif kind == "file_change":
            status = item.get("status")
            changes = item.get("changes")
            lines: list[str] = []
            if isinstance(changes, list):
                for change in changes:
                    if isinstance(change, Mapping):
                        action = change.get("kind") or change.get("type") or "update"
                        path = change.get("path") or change.get("file") or ""
                        lines.append(f"{action} {path}".strip())
            events.append(
                CliToolEnd(
                    call_id=item_id,
                    ok=status in ("completed", None),
                    output="\n".join(lines),
                )
            )
        elif kind == "mcp_tool_call":
            error = item.get("error")
            ok = not error
            output = _flatten_content(item.get("result") if ok else error)
            events.append(CliToolEnd(call_id=item_id, ok=ok, output=output))
        elif kind == "web_search":
            output = _flatten_content(item.get("query") or item.get("results") or "")
            events.append(CliToolEnd(call_id=item_id, ok=True, output=output))
        elif kind == "error":
            message = _flatten_content(item.get("message")) or "Codex 执行出错"
            events.append(CliNotice(message))
        self._completed.add(item_id)
        return events


class CodexAdapter:
    agent_id = "codex"

    def build_command(
        self,
        executable: str,
        prompt: str,
        *,
        thread_id: str | None = None,
        write: bool = False,
        model: str | None = None,
    ) -> tuple[list[str], str | None]:
        model_args = ["--model", model] if model else []
        long_prompt = _prompt_via_stdin(prompt)
        # 写任务（M3）只在已授予写令牌、工作目录是独立 worktree 时使用 workspace-write；
        # 其余情况一律只读沙箱。不传 dangerously-bypass 一类参数。
        sandbox = "workspace-write" if write else "read-only"
        if thread_id:
            # 续聊：`codex exec resume <SESSION_ID> <PROMPT>`（`-` 表示从 stdin 读）。
            argv = [executable, "exec", "resume", "--json", *model_args, thread_id]
            if long_prompt:
                return [*argv, "-"], prompt
            return [*argv, prompt], None
        # 首轮：JSON 事件 + 沙箱档位；权限仍由 Codex 自身配置管理。
        argv = [executable, "exec", "--json", "--sandbox", sandbox, *model_args]
        if long_prompt:
            return [*argv, "-"], prompt
        return [*argv, prompt], None

    def new_parser(self) -> CodexExecParser:
        return CodexExecParser()


# —— Codex app-server（常驻 JSON-RPC）：通知 → CliEvent ——

_APPSERVER_TOOL_KINDS = frozenset({"commandExecution", "fileChange", "mcpToolCall", "webSearch"})


def _appserver_tool_spec(item: Mapping[str, Any]) -> tuple[str, dict[str, Any]] | None:
    kind = item.get("type")
    if kind == "commandExecution":
        command = item.get("command")
        return "shell", {
            "command": command if isinstance(command, str) else _flatten_content(command)
        }
    if kind == "mcpToolCall":
        server = item.get("server")
        tool = item.get("tool")
        if isinstance(server, str) and server and isinstance(tool, str) and tool:
            name = f"{server}.{tool}"
        else:
            name = str(tool or server or "mcp_tool")
        return name, _as_dict(item.get("arguments")) or {}
    if kind == "fileChange":
        changes = item.get("changes")
        return "apply_patch", {"changes": changes if isinstance(changes, list) else []}
    if kind == "webSearch":
        query = item.get("query")
        return "web_search", {"query": query if isinstance(query, str) else ""}
    return None


def _appserver_tool_outcome(item: Mapping[str, Any]) -> tuple[bool, str]:
    kind = item.get("type")
    status = item.get("status")
    ok = status in ("completed", None)
    if kind == "commandExecution":
        exit_code = item.get("exitCode")
        if isinstance(exit_code, int) and not isinstance(exit_code, bool):
            ok = ok and exit_code == 0
        return ok, _flatten_content(item.get("aggregatedOutput"))
    if kind == "fileChange":
        lines: list[str] = []
        changes = item.get("changes")
        if isinstance(changes, list):
            for change in changes:
                if isinstance(change, Mapping):
                    action = change.get("kind") or change.get("type") or "update"
                    path = change.get("path") or change.get("file") or ""
                    lines.append(f"{action} {path}".strip())
        return ok, "\n".join(lines)
    if kind == "mcpToolCall":
        error = item.get("error")
        if error is not None:
            return False, _flatten_content(error)
        return ok, _flatten_content(item.get("result"))
    if kind == "webSearch":
        return ok, _flatten_content(item.get("query") or item.get("results") or "")
    return ok, ""


def _appserver_usage(raw: Any) -> CliUsage | None:
    if not isinstance(raw, Mapping):
        return None

    def _pick(*keys: str) -> int:
        for key in keys:
            if key in raw:
                return _as_int(raw.get(key))
        return 0

    input_tokens = _pick("inputTokens", "input_tokens")
    output_tokens = _pick("outputTokens", "output_tokens")
    cache_read = _pick("cachedInputTokens", "cache_read_input_tokens", "cache_read_tokens")
    cache_write = _pick("cache_write_input_tokens", "cache_write_tokens")
    if not any((input_tokens, output_tokens, cache_read, cache_write)):
        return None
    return CliUsage(
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        cache_read_tokens=cache_read,
        cache_write_tokens=cache_write,
    )


def _dig_mapping(obj: Any, *keys: str) -> Any:
    current: Any = obj
    for key in keys:
        if not isinstance(current, Mapping):
            return None
        current = current.get(key)
    return current


def _appserver_usage_from_params(params: Mapping[str, Any]) -> CliUsage | None:
    token_usage = params.get("tokenUsage")
    if isinstance(token_usage, Mapping):
        # `last` 是本回合用量，`total` 是累计；优先 `last`。
        for key in ("last", "total"):
            usage = _appserver_usage(token_usage.get(key))
            if usage is not None:
                return usage
    for raw in (params.get("usage"), _dig_mapping(params, "turn", "usage")):
        usage = _appserver_usage(raw)
        if usage is not None:
            return usage
    return None


class CodexAppServerTranslator:
    """把一个 app-server 回合的通知序列翻译成 `CliEvent` 流。

    - 文本/思考只取增量通知；`item/completed` 仅在没有任何增量时回退整段文本；
    - `phase == "commentary"` 的中间播报（“正在执行…”）丢弃：群聊只该拿到最终答复；
    - `turn/completed` 是终局：`completed` → `CliFinished(ok=True)`，`failed` /
      `interrupted` → `CliFinished(ok=False, error=...)`；重复/越界回合的通知忽略。
    """

    def __init__(self, *, turn_id: str, thread_id: str | None = None) -> None:
        self.turn_id = turn_id
        self.thread_id = thread_id
        self.finished: CliFinished | None = None
        self._done = False
        self._seq = 0
        self._commentary: set[str] = set()
        self._delta_items: set[str] = set()
        self._started_tools: set[str] = set()
        self._completed_items: set[str] = set()

    @property
    def terminal(self) -> bool:
        return self.finished is not None

    def handle(self, msg: Mapping[str, Any]) -> list[CliEvent]:
        method = msg.get("method")
        params = msg.get("params")
        if not isinstance(method, str) or not isinstance(params, Mapping):
            return []
        if not self._belongs(params):
            return []
        if method == "item/started":
            return self._item_started(params)
        if method == "item/completed":
            return self._item_completed(params)
        if method == "item/agentMessage/delta":
            return self._agent_delta(params)
        if method in ("item/reasoning/textDelta", "item/reasoning/summaryTextDelta"):
            return self._reasoning_delta(params)
        if method == "thread/tokenUsage/updated":
            usage = _appserver_usage_from_params(params)
            return [usage] if usage is not None else []
        if method == "turn/completed":
            return self._turn_completed(params)
        if method == "turn/failed":
            return self._turn_failed(params)
        if method == SERVER_REQUEST_DENIED:
            request = params.get("request")
            label = request if isinstance(request, str) else "交互请求"
            return [
                CliNotice(
                    f"外部智能体发起的 {label} 需要审批或输入，Universal Agent 不代为批准，已拒绝"
                )
            ]
        if method == SERVER_REQUEST_DECISION:
            request = params.get("request")
            label = request if isinstance(request, str) else "交互请求"
            approved = bool(params.get("approved"))
            verdict = "已获用户批准" if approved else "已被用户拒绝"
            return [CliNotice(f"外部智能体发起的 {label} 审批{verdict}")]
        if method == "error":
            message = _flatten_content(params.get("error") or params.get("message"))
            return [CliNotice(message)] if message else []
        return []

    def _belongs(self, params: Mapping[str, Any]) -> bool:
        if self._done:
            return False
        turn_id = params.get("turnId")
        if not isinstance(turn_id, str):
            turn = params.get("turn")
            if isinstance(turn, Mapping):
                maybe = turn.get("id")
                turn_id = maybe if isinstance(maybe, str) else None
        if isinstance(turn_id, str) and turn_id and turn_id != self.turn_id:
            return False
        thread_id = params.get("threadId")
        if (
            self.thread_id
            and isinstance(thread_id, str)
            and thread_id
            and thread_id != self.thread_id
        ):
            return False
        return True

    def _item_id(self, item: Mapping[str, Any]) -> str:
        raw = item.get("id")
        if isinstance(raw, str) and raw:
            return raw
        self._seq += 1
        return f"appserver-item-{self._seq}"

    def _tool_start(self, item: Mapping[str, Any], item_id: str) -> list[CliEvent]:
        if item_id in self._started_tools:
            return []
        spec = _appserver_tool_spec(item)
        if spec is None:
            return []
        self._started_tools.add(item_id)
        name, arguments = spec
        return [CliToolStart(call_id=item_id, name=name, arguments=arguments)]

    def _item_started(self, params: Mapping[str, Any]) -> list[CliEvent]:
        item = params.get("item")
        if not isinstance(item, Mapping):
            return []
        kind = item.get("type")
        item_id = self._item_id(item)
        if kind == "agentMessage":
            if item.get("phase") == "commentary":
                self._commentary.add(item_id)
            return []
        if kind in _APPSERVER_TOOL_KINDS:
            return self._tool_start(item, item_id)
        return []

    def _item_completed(self, params: Mapping[str, Any]) -> list[CliEvent]:
        item = params.get("item")
        if not isinstance(item, Mapping):
            return []
        kind = item.get("type")
        item_id = self._item_id(item)
        if item_id in self._completed_items:
            return []
        events: list[CliEvent] = []
        if kind == "agentMessage":
            if item.get("phase") == "commentary" or item_id in self._commentary:
                self._completed_items.add(item_id)
                return []
            if item_id not in self._delta_items:
                text = item.get("text")
                if isinstance(text, str) and text:
                    events.append(CliText(text))
            events.append(CliMessageDone())
            self._completed_items.add(item_id)
            return events
        if kind == "reasoning":
            if item_id not in self._delta_items:
                text = item.get("text")
                if not isinstance(text, str) or not text:
                    text = _flatten_content(item.get("summary"))
                if text:
                    events.append(CliReasoning(text))
            self._completed_items.add(item_id)
            return events
        if kind in _APPSERVER_TOOL_KINDS:
            events.extend(self._tool_start(item, item_id))
            ok, output = _appserver_tool_outcome(item)
            events.append(CliToolEnd(call_id=item_id, ok=ok, output=output))
            self._completed_items.add(item_id)
            return events
        return []

    def _agent_delta(self, params: Mapping[str, Any]) -> list[CliEvent]:
        delta = params.get("delta")
        if not isinstance(delta, str) or not delta:
            return []
        item_id = params.get("itemId")
        key = item_id if isinstance(item_id, str) and item_id else ""
        if key in self._commentary:
            return []
        if key:
            self._delta_items.add(key)
        return [CliText(delta)]

    def _reasoning_delta(self, params: Mapping[str, Any]) -> list[CliEvent]:
        delta = params.get("delta")
        if not isinstance(delta, str) or not delta:
            return []
        item_id = params.get("itemId")
        if isinstance(item_id, str) and item_id:
            self._delta_items.add(item_id)
        return [CliReasoning(delta)]

    def _turn_completed(self, params: Mapping[str, Any]) -> list[CliEvent]:
        turn = params.get("turn")
        status = turn.get("status") if isinstance(turn, Mapping) else None
        events: list[CliEvent] = []
        usage = _appserver_usage_from_params(params)
        if usage is not None:
            events.append(usage)
        self._done = True
        if status == "interrupted":
            self.finished = CliFinished(ok=False, error="外部智能体回合被中断")
        elif status == "failed":
            raw_error = turn.get("error") if isinstance(turn, Mapping) else None
            message = _flatten_content(raw_error) if raw_error is not None else ""
            self.finished = CliFinished(ok=False, error=message or "Codex 执行失败")
        elif status in ("completed", None):
            self.finished = CliFinished(ok=True)
        else:
            self.finished = CliFinished(ok=False, error=f"Codex 回合结束状态：{status}")
        events.append(self.finished)
        return events

    def _turn_failed(self, params: Mapping[str, Any]) -> list[CliEvent]:
        raw_error = params.get("error")
        message = _flatten_content(raw_error) if raw_error is not None else ""
        self._done = True
        self.finished = CliFinished(ok=False, error=message or "Codex 执行失败")
        return [self.finished]


_ADAPTERS: dict[str, CliAdapter] = {
    "claude-code": ClaudeAdapter(),
    "codex": CodexAdapter(),
}

# M1 首批支持单聊适配的内置智能体 id；其余发现项在界面上只展示、不提供单聊绑定。
SUPPORTED_CHAT_AGENTS: tuple[str, ...] = ("claude-code", "codex")


def resolve_adapter(agent_id: str) -> CliAdapter | None:
    """按 agenthub 卡片 id 取适配器；未适配返回 None（调用方映射为 400/不可绑定）。"""
    return _ADAPTERS.get(agent_id)


def is_chat_supported(agent_id: str) -> bool:
    return agent_id in _ADAPTERS


__all__ = [
    "SUPPORTED_CHAT_AGENTS",
    "ClaudeAdapter",
    "ClaudeStreamParser",
    "CliAdapter",
    "CliEvent",
    "CliFinished",
    "CliMessageDone",
    "CliNotice",
    "CliParser",
    "CliReasoning",
    "CliText",
    "CliThread",
    "CliToolEnd",
    "CliToolStart",
    "CliUsage",
    "CodexAdapter",
    "CodexAppServerTranslator",
    "CodexExecParser",
    "is_chat_supported",
    "resolve_adapter",
]
