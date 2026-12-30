"""外部智能体单聊执行器（Agent Hub M1）。

一次外部轮次的完整生命周期：

1. 在会话日志里落 `user/message`、`turn/start`、`step/start`，并广播对应帧；
2. 按适配器白名单启动外部 CLI（隐藏控制台窗口、cwd 指向会话工作区）；
3. 逐行解析 CLI 的 JSONL 输出：文本/思考增量广播 `agent/chunk`，工具调用与结果
   落盘 `tool/call`、`tool/start`、`tool/result` 并广播 `agent/tool-start/finish`，
   助手消息落盘 `assistant/message` 并广播 `agent/assistant`；
4. 轮次结束（正常/失败/取消/超时）统一收尾：`step/end`、`turn/end`、广播
   `agent/turn-end`，返回与内置 Agent 同形的 `TurnResult`。

取消：`ExternalRunHandle.cancel()` 与会话 `state.runners` 约定一致，供 `/cancel` 调用，
直接终止子进程；本模块不依赖 HTTP 层。
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import re
import subprocess
from collections.abc import Awaitable, Callable, Mapping
from pathlib import Path
from typing import Any

from universal_agent.agent.loop_support import TurnResult
from universal_agent.agent.runtime_events import (
    EVENT_ASSISTANT,
    EVENT_CHUNK,
    EVENT_NOTICE,
    EVENT_STEP_START,
    EVENT_TOOL_FINISH,
    EVENT_TOOL_START,
    EVENT_TURN_END,
    EVENT_TURN_START,
    AssistantEmitted,
    ChunkEmitted,
    NoticeRaised,
    StepStarted,
    ToolFinished,
    ToolStarted,
    TurnFinished,
    TurnStarted,
)
from universal_agent.agenthub import adapters, appserver
from universal_agent.agenthub.adapters import (
    CliEvent,
    CliFinished,
    CliMessageDone,
    CliNotice,
    CliReasoning,
    CliText,
    CliThread,
    CliToolEnd,
    CliToolStart,
    CliUsage,
)
from universal_agent.kernel.cancel import CancelCause
from universal_agent.model.types import (
    AssistantMessage,
    ReasoningBlock,
    ReasoningDelta,
    TextBlock,
    TextDelta,
    ToolCallBlock,
    ToolResultMessage,
    Usage,
)
from universal_agent.security.permission import Decision, DecisionKind
from universal_agent.session.events import TurnEndReason
from universal_agent.session.log import SessionLog
from universal_agent.tool.types import ToolOutcome

_LOGGER = logging.getLogger(__name__)

# 单轮外部执行上限：到点强制终止，避免 CLI 卡死时永久占用会话锁。
MAX_TURN_SECONDS = 1800.0
# stdout 单行 JSON 的上限（工具结果内嵌大文件时可能远超 64KiB 默认值）。
_READ_LIMIT = 8 * 1024 * 1024
_MAX_TOOL_OUTPUT_CHARS = 200_000
_STDERR_LIMIT = 4000
# 取消后等 app-server 收尾（turn/interrupt → turn/completed）的宽限秒数。
_CANCEL_GRACE_SECONDS = 5.0
# 轮询取消标志的间隔：/cancel 不必等下一个通知才生效。
_CANCEL_POLL_SECONDS = 0.5


def appserver_enabled() -> bool:
    """Codex 是否优先走常驻 app-server；`UA_CODEX_APPSERVER=0/false/off` 可关掉回退 exec。"""
    raw = os.environ.get("UA_CODEX_APPSERVER", "1").strip().lower()
    return raw not in ("0", "false", "off", "no")


def codex_sandbox_policy(workdir: Path | None, *, write: bool) -> dict[str, Any]:
    """只读沙箱；写任务只在已授予的 worktree 内可写（与 codex exec 的档位一一对应）。"""
    if not write:
        return {"type": "readOnly"}
    return {
        "type": "workspaceWrite",
        "writableRoots": [str(workdir)] if workdir is not None else [],
        "networkAccess": False,
        "excludeTmpdirEnvVar": False,
        "excludeSlashTmp": False,
    }


_SECRET_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"sk-[A-Za-z0-9_-]{8,}"), "***"),
    (re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._-]{8,}"), r"\1***"),
    (re.compile(r"(?i)((?:api[_-]?key|access[_-]?token|secret|password)\s*[=:]\s*)\S+"), r"\1***"),
)

Emit = Callable[[str, Any], Awaitable[None]]


def _redact(text: str) -> str:
    """错误消息/提示脱敏：屏蔽常见令牌形态，避免把 CLI 输出里的密钥带进日志。"""
    cleaned = text
    for pattern, replacement in _SECRET_PATTERNS:
        cleaned = pattern.sub(replacement, cleaned)
    return cleaned


class ExternalRunHandle:
    """一次外部轮次的取消句柄，登记进 `state.runners` 供 `/cancel` 调用。"""

    def __init__(self, agent_id: str) -> None:
        self.agent_id = agent_id
        self.cancelled = False
        self.cancel_cause: str | None = None
        self.cancel_reason: str | None = None
        self._process: asyncio.subprocess.Process | None = None

    @property
    def process_id(self) -> int | None:
        """Only an exclusive CLI subprocess, never a shared app-server."""
        proc = self._process
        return proc.pid if proc is not None and proc.returncode is None else None

    def attach(self, process: asyncio.subprocess.Process) -> None:
        self._process = process
        if self.cancelled:
            self._terminate()

    def _terminate(self) -> None:
        process = self._process
        if process is None or process.returncode is not None:
            return
        with contextlib.suppress(ProcessLookupError, OSError):
            process.kill()

    def cancel(self, cause: Any = CancelCause.USER, *, reason: str | None = None) -> None:
        """与内置 `Agent.cancel(cause, reason=...)` 同签名，方便 `/cancel` 统一调用。"""
        self.cancelled = True
        if self.cancel_cause is None:
            self.cancel_cause = str(getattr(cause, "value", cause) or CancelCause.USER.value)
        self.cancel_reason = reason
        self._terminate()


async def _drain_stderr(stream: asyncio.StreamReader, buffer: list[str]) -> None:
    total = 0
    while True:
        chunk = await stream.read(4096)
        if not chunk:
            break
        if total >= _STDERR_LIMIT:
            continue
        text = chunk.decode("utf-8", errors="replace")
        buffer.append(text)
        total += len(text)


async def _pump(
    stream: asyncio.StreamReader,
    parser: Any,
    apply: Callable[[list[CliEvent]], Awaitable[None]],
    *,
    timeout_s: float,
) -> None:
    async def read_lines() -> None:
        while True:
            raw = await stream.readline()
            if not raw:
                return
            line = raw.decode("utf-8", errors="replace").strip()
            if not line:
                continue
            events = parser.feed(line)
            if events:
                await apply(events)

    await asyncio.wait_for(read_lines(), timeout=timeout_s)


async def run_external_turn(
    *,
    runtime: Any,
    log: SessionLog,
    agent_id: str,
    executable: str,
    prompt: str,
    emit: Emit,
    handle: ExternalRunHandle,
    workdir: Path | None = None,
    write: bool = False,
    model: str | None = None,
    timeout_s: float = MAX_TURN_SECONDS,
    extra_env: Mapping[str, str] | None = None,
    approval_handler: appserver.ServerRequestHandler | None = None,
) -> TurnResult:
    """执行一次外部智能体单聊轮次（调用方需持有会话 turn 锁）。

    `extra_env` 追加到外部智能体子进程环境（如编排通道用的 `UA_DATA_DIR`）。
    `approval_handler` 非空时，Codex app-server 的审批请求交给它决定（由调用方接到
    统一审批服务并等待用户决议）；为空时保持默认策略：不代用户批准，直接拒绝。
    """
    adapter = adapters.resolve_adapter(agent_id)
    if adapter is None:
        raise ValueError(f"unsupported external agent: {agent_id}")
    if not executable:
        raise ValueError("external agent executable is missing")

    turn = log.last_turn() + 1
    step = 1
    usage = Usage()
    tool_names: dict[str, str] = {}
    finished: CliFinished | None = None
    timed_out = False
    spawn_error: str | None = None
    returncode: int | None = None

    segment_text: list[str] = []
    segment_reasoning: list[str] = []
    final_text: list[str] = []
    # 写任务（M3）在独立 worktree 里用全新调用与写沙箱执行，不复用只读轮的线程参数，
    # 也不覆盖只读轮的线程 id（避免只读上下文与写沙箱状态混用）。
    thread_id = None if write else log.meta.agent_thread

    # —— 轮次开始：落盘 + 广播（与内置 Agent 的帧形一致） ——
    log.user_message(prompt)
    log.turn_start(turn, permission=None, trigger="user")
    log.step_start(turn, step)
    await log.flush(durable=True)
    await emit(EVENT_TURN_START, TurnStarted(turn=turn, permission=None))
    await emit(EVENT_STEP_START, StepStarted(turn=turn, step=step))

    async def flush_segment() -> None:
        if not segment_text and not segment_reasoning:
            return
        blocks: list[TextBlock | ReasoningBlock | ToolCallBlock] = []
        if segment_reasoning:
            blocks.append(ReasoningBlock(text="".join(segment_reasoning)))
        if segment_text:
            text = "".join(segment_text)
            blocks.append(TextBlock(text=text))
            final_text.append(text)
        message = AssistantMessage(content=blocks)
        log.assistant_message(message)
        await log.flush()
        await emit(
            EVENT_ASSISTANT,
            AssistantEmitted(turn=turn, step=step, message=message),
        )
        segment_text.clear()
        segment_reasoning.clear()

    async def persist_thread(value: str) -> None:
        nonlocal thread_id
        if write or not value or value == thread_id:
            return
        thread_id = value
        try:
            meta = log.meta.model_copy(update={"agent_thread": value})
            await runtime.store.update_meta(meta)
            # 同步内存中的 log.meta：同一进程内的下一轮（或 /messages 复用）要看到新线程 id。
            log.set_meta(meta)
        except Exception:  # pragma: no cover - 线程 id 写失败不阻断本轮对话
            _LOGGER.exception("failed to persist external agent thread id")

    async def apply(events: list[CliEvent]) -> None:
        nonlocal finished, usage
        for event in events:
            if isinstance(event, CliThread):
                await persist_thread(event.thread_id)
            elif isinstance(event, CliText):
                segment_text.append(event.text)
                await emit(
                    EVENT_CHUNK,
                    ChunkEmitted(
                        turn=turn,
                        step=step,
                        chunk=TextDelta(index=0, text=event.text),
                    ),
                )
            elif isinstance(event, CliReasoning):
                segment_reasoning.append(event.text)
                await emit(
                    EVENT_CHUNK,
                    ChunkEmitted(
                        turn=turn,
                        step=step,
                        chunk=ReasoningDelta(index=0, text=event.text),
                    ),
                )
            elif isinstance(event, CliMessageDone):
                await flush_segment()
            elif isinstance(event, CliToolStart):
                if event.call_id in tool_names:
                    continue
                await flush_segment()
                tool_names[event.call_id] = event.name
                arguments = dict(event.arguments or {})
                log.tool_call(event.call_id, event.name, arguments, turn=turn, step=step)
                log.tool_start(event.call_id, turn=turn, step=step)
                await log.flush()
                await emit(
                    EVENT_TOOL_START,
                    ToolStarted(
                        turn=turn,
                        step=step,
                        tool_call_id=event.call_id,
                        name=event.name,
                        arguments=arguments,
                    ),
                )
            elif isinstance(event, CliToolEnd):
                if event.call_id not in tool_names:
                    # 只有结果没有开始：补一条调用，保证日志与界面配对。
                    name = "tool"
                    tool_names[event.call_id] = name
                    log.tool_call(event.call_id, name, {}, turn=turn, step=step)
                    log.tool_start(event.call_id, turn=turn, step=step)
                    await emit(
                        EVENT_TOOL_START,
                        ToolStarted(
                            turn=turn,
                            step=step,
                            tool_call_id=event.call_id,
                            name=name,
                            arguments={},
                        ),
                    )
                name = tool_names[event.call_id]
                output = _redact(event.output or "")
                if len(output) > _MAX_TOOL_OUTPUT_CHARS:
                    output = output[:_MAX_TOOL_OUTPUT_CHARS] + "\n…（输出过长已截断）"
                code = None if event.ok else "TOOL_FAILED"
                log.tool_result(
                    ToolResultMessage(
                        tool_call_id=event.call_id,
                        content=[TextBlock(text=output)],
                        is_error=not event.ok,
                    ),
                    code=code,
                )
                await log.flush()
                await emit(
                    EVENT_TOOL_FINISH,
                    ToolFinished(
                        turn=turn,
                        step=step,
                        tool_call_id=event.call_id,
                        name=name,
                        outcome=ToolOutcome(content=output, is_error=not event.ok, code=code),
                        decision=Decision(
                            kind=DecisionKind.ALLOW,
                            reason="外部智能体自行执行（权限由该 CLI 自行管理）",
                            rule=agent_id,
                            remember=False,
                        ),
                        duration_ms=0,
                    ),
                )
            elif isinstance(event, CliUsage):
                usage = Usage(
                    input_tokens=event.input_tokens,
                    output_tokens=event.output_tokens,
                    cache_read_tokens=event.cache_read_tokens,
                    cache_write_tokens=event.cache_write_tokens,
                )
            elif isinstance(event, CliNotice):
                await emit(
                    EVENT_NOTICE,
                    NoticeRaised(text=_redact(event.text)[:1000], source=agent_id),
                )
            elif isinstance(event, CliFinished):
                finished = event

    # —— 执行路径一：Codex 常驻 app-server（线程复用；失败且尚未起回合时回退 exec）——
    stderr_parts: list[str] = []
    stderr_task: asyncio.Task[None] | None = None
    process: asyncio.subprocess.Process | None = None
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
    appserver_handled = False

    def is_cancelled() -> bool:
        # 独立函数读取取消标志：避免 mypy 把 `handle.cancelled` 当成检查后恒为 False
        # （取消由 /cancel、群聊暂停在别的任务里改）。
        return handle.cancelled

    async def drive_appserver() -> bool:
        """用常驻 app-server 跑完本轮；返回 False 表示尚未产生任何回合结果、可回退 exec。"""
        nonlocal finished, usage, timed_out
        pool = appserver.get_codex_pool()
        target_cwd = str(workdir) if workdir is not None else None
        server_env = appserver.codex_subprocess_env()
        if extra_env:
            server_env.update(extra_env)
        try:
            client = await pool.acquire(executable, cwd=target_cwd, env=server_env)
        except Exception as exc:
            _LOGGER.warning("codex app-server 不可用，回退 codex exec：%s", exc)
            return False
        sandbox = codex_sandbox_policy(workdir, write=write)
        # 有审批处理器（群聊/单聊接入统一审批服务）时改为按需询问；否则保持 never。
        approval_policy = "on-request" if approval_handler is not None else "never"
        thread: str | None = None
        try:
            if thread_id:
                try:
                    thread = await client.thread_resume(
                        thread_id,
                        cwd=target_cwd,
                        sandbox=sandbox,
                        approval_policy=approval_policy,
                    )
                except appserver.CodexAppServerError as exc:
                    if not client.alive():
                        raise
                    # 线程不可恢复（归档/被删/换了工作区等）：新建线程继续，不让整轮失败。
                    _LOGGER.warning("codex 线程恢复失败，改建新线程：%s", exc)
                    thread = None
            if thread is None:
                thread = await client.thread_start(
                    cwd=target_cwd, sandbox=sandbox, approval_policy=approval_policy
                )
                if not write:
                    await apply([CliThread(thread)])
        except Exception as exc:
            if not client.alive():
                finished = CliFinished(ok=False, error=f"Codex app-server 不可用：{exc}")
                return True
            _LOGGER.warning("codex app-server 线程准备失败，回退 codex exec：%s", exc)
            return False
        if is_cancelled():
            return True

        queue = client.register_thread(thread, on_server_request=approval_handler)
        try:
            try:
                turn_id = await client.turn_start(
                    thread,
                    prompt,
                    sandbox=sandbox,
                    approval_policy=approval_policy,
                    model=model,
                )
            except Exception as exc:
                finished = CliFinished(ok=False, error=f"Codex 启动回合失败：{exc}")
                return True
            translator = adapters.CodexAppServerTranslator(turn_id=turn_id, thread_id=thread)
            loop = asyncio.get_running_loop()
            deadline = loop.time() + timeout_s
            interrupt_sent = False
            cancel_deadline: float | None = None
            while True:
                now = loop.time()
                if handle.cancelled:
                    if not interrupt_sent:
                        interrupt_sent = True
                        await client.interrupt(thread, turn_id)
                        cancel_deadline = now + _CANCEL_GRACE_SECONDS
                    if cancel_deadline is not None and now >= cancel_deadline:
                        break
                if now >= deadline:
                    timed_out = True
                    await client.interrupt(thread, turn_id)
                    break
                wait_until = deadline if cancel_deadline is None else min(deadline, cancel_deadline)
                wait_s = min(_CANCEL_POLL_SECONDS, max(0.01, wait_until - now))
                try:
                    message = await asyncio.wait_for(queue.get(), timeout=wait_s)
                except TimeoutError:
                    continue
                if message is None:
                    detail = client.stderr_tail()
                    suffix = f"：{detail}" if detail else ""
                    finished = CliFinished(ok=False, error=f"Codex app-server 意外退出{suffix}")
                    break
                events = translator.handle(message)
                if events:
                    await apply(events)
                if translator.terminal:
                    finished = translator.finished
                    break
            return True
        finally:
            client.unregister_thread(thread, queue)

    if not handle.cancelled and agent_id == "codex" and appserver_enabled():
        try:
            appserver_handled = await drive_appserver()
        except Exception as exc:  # pragma: no cover - 驱动层异常按本轮失败收尾
            _LOGGER.exception("codex app-server 回合异常")
            finished = CliFinished(ok=False, error=f"Codex app-server 异常：{exc}")
            appserver_handled = True

    # —— 执行路径二：一次性外部 CLI 进程（claude-code，以及 codex app-server 不可用时的兜底）——
    if not appserver_handled and not handle.cancelled:
        argv, stdin_text = adapter.build_command(
            executable, prompt, thread_id=thread_id, write=write, model=model
        )
        parser = adapter.new_parser()
        proc_env: dict[str, str] | None = None
        if agent_id == "codex" or extra_env:
            proc_env = appserver.codex_subprocess_env()
            if extra_env:
                proc_env.update(extra_env)
        try:
            process = await asyncio.create_subprocess_exec(
                *argv,
                cwd=str(workdir) if workdir is not None else None,
                stdin=(
                    asyncio.subprocess.PIPE
                    if stdin_text is not None
                    else asyncio.subprocess.DEVNULL
                ),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=proc_env,
                creationflags=creationflags,
                limit=_READ_LIMIT,
            )
        except (OSError, ValueError) as exc:
            spawn_error = str(exc)
        if process is not None:
            handle.attach(process)

    if process is not None:
        assert process.stdout is not None and process.stderr is not None
        stderr_task = asyncio.create_task(_drain_stderr(process.stderr, stderr_parts))
        try:
            if stdin_text is not None and process.stdin is not None:
                with contextlib.suppress(OSError, ConnectionError):
                    process.stdin.write(stdin_text.encode("utf-8"))
                    await process.stdin.drain()
                with contextlib.suppress(OSError, ConnectionError):
                    process.stdin.close()
            await _pump(process.stdout, parser, apply, timeout_s=timeout_s)
            returncode = await process.wait()
        except TimeoutError:
            timed_out = True
            with contextlib.suppress(Exception):
                process.kill()
            with contextlib.suppress(Exception):
                returncode = await process.wait()
        finally:
            if process.returncode is None:
                with contextlib.suppress(Exception):
                    process.kill()
                with contextlib.suppress(Exception):
                    await process.wait()
            if stderr_task is not None:
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(stderr_task, timeout=1.0)

    # 进程收尾：把最后一段未定稿的助手文本落盘/广播。
    await flush_segment()
    stderr_text = _redact("".join(stderr_parts).strip())[-_STDERR_LIMIT:]
    cancelled = handle.cancelled
    error_payload: dict[str, Any] | None = None
    cancel_cause: str | None = None

    if cancelled:
        reason = TurnEndReason.ABORTED
        cancel_cause = handle.cancel_cause or CancelCause.USER.value
    elif timed_out:
        reason = TurnEndReason.ERROR
        error_payload = {
            "code": "EXTERNAL_AGENT_TIMEOUT",
            "message": f"外部智能体执行超过 {int(timeout_s)} 秒，已终止",
        }
    elif spawn_error is not None:
        reason = TurnEndReason.ERROR
        error_payload = {
            "code": "EXTERNAL_AGENT_SPAWN_FAILED",
            "message": f"启动外部智能体失败：{spawn_error[:500]}",
        }
    elif finished is not None and not finished.ok:
        reason = TurnEndReason.ERROR
        error_payload = {
            "code": "EXTERNAL_AGENT_FAILED",
            "message": (finished.error or stderr_text or "外部智能体执行失败")[:1000],
        }
    elif returncode not in (0, None):
        reason = TurnEndReason.ERROR
        error_payload = {
            "code": "EXTERNAL_AGENT_FAILED",
            "message": (stderr_text or f"外部智能体异常退出（退出码 {returncode}）")[:1000],
        }
    else:
        reason = TurnEndReason.COMPLETED

    text = "".join(final_text)
    partial = bool(text) and reason is not TurnEndReason.COMPLETED
    if error_payload is not None:
        message = str(error_payload.get("message") or "外部智能体执行失败")
        await emit(EVENT_NOTICE, NoticeRaised(text=message, source=agent_id))

    usage_payload = usage if usage.total() > 0 else None
    log.step_end(turn, step, finish=str(reason))
    log.turn_end(
        turn,
        reason,
        error=error_payload,
        cancel_cause=cancel_cause,
        usage=usage_payload,
    )
    await log.flush(durable=True)
    await emit(
        EVENT_TURN_END,
        TurnFinished(
            turn=turn,
            reason=reason,
            steps=step,
            text=text,
            usage=usage,
            error=error_payload,
            cancel_cause=cancel_cause,
            interrupted=cancelled,
            partial=partial,
        ),
    )
    return TurnResult(
        turn=turn,
        reason=reason,
        steps=step,
        text=text,
        usage=usage,
        error=error_payload,
        cancel_cause=cancel_cause,
        interrupted=cancelled,
        partial=partial,
    )


__all__ = [
    "MAX_TURN_SECONDS",
    "ExternalRunHandle",
    "run_external_turn",
]
