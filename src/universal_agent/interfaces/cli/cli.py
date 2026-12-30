"""命令行界面。

它是**产品层**，不是 Runtime 的一部分：这里可以随便 `print`，Runtime 里不行。
唯一值得强调的设计点是：流式输出必须消费运行时事件（`agent/chunk`），
而不是等 turn 结束后打印结果——否则 CLI 就成了"假流式"，而用户对 Agent 的第一印象
恰恰来自这些 token 冒出来的速度。
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import sys
from collections.abc import AsyncIterator, Callable, Iterator
from typing import Annotated, Any

import typer

from universal_agent.agent.runtime_events import (
    EVENT_CHUNK,
    EVENT_NOTICE,
    EVENT_TOOL_FINISH,
    EVENT_TOOL_START,
    ChunkEmitted,
    ToolFinished,
    ToolStarted,
)
from universal_agent.bootstrap.application import Runtime
from universal_agent.bootstrap.mcp_serve import serve_mcp
from universal_agent.config.settings import Settings
from universal_agent.interfaces.api.server import (
    WriterBusyError,
    acquire_writer_lock,
    probe_backend,
    release_writer_lock,
    status_backend,
    stop_backend,
)
from universal_agent.kernel.bus import TypedEventBus
from universal_agent.kernel.cancel import CancelCause
from universal_agent.kernel.text import collapse_ws
from universal_agent.model.types import (
    ReasoningDelta,
    TextDelta,
)
from universal_agent.observability.logging import setup_logging
from universal_agent.observability.metrics import SessionMetrics
from universal_agent.observability.summary import (
    failure_reason,
    tool_summary,
)
from universal_agent.security.permission import (
    ApprovalOutcome,
    ApprovalRequest,
    PermissionMode,
)
from universal_agent.session.events import SessionEventType
from universal_agent.session.export import (
    render_json,
    render_markdown,
)
from universal_agent.skill.skill import SkillRegistry

app = typer.Typer(add_completion=False, help="Universal Agent 命令行")


class ConsoleRenderer:
    """把运行时事件渲染成终端输出。只依赖事件，不碰 Agent 内部状态。"""

    def __init__(self, *, show_reasoning: bool = False) -> None:
        self._show_reasoning = show_reasoning
        self._open_line = False
        self.tool_calls = 0
        self.errors = 0
        # 摘要需要参数（路径、命令、模式），而 tool/finish 不带参数，故在 start 时留存。
        self._pending_args: dict[str, dict[str, Any]] = {}

    def attach(self, bus: Any) -> None:
        bus.on(EVENT_CHUNK, self._on_chunk)
        bus.on(EVENT_TOOL_START, self._on_tool_start)
        bus.on(EVENT_TOOL_FINISH, self._on_tool_finish)

    async def _on_chunk(self, payload: Any) -> None:
        if not isinstance(payload, ChunkEmitted):
            return
        chunk = payload.chunk
        if isinstance(chunk, TextDelta):
            print(chunk.text, end="", flush=True)
            self._open_line = True
        elif isinstance(chunk, ReasoningDelta) and self._show_reasoning:
            print(f"\033[2m{chunk.text}\033[0m", end="", flush=True)
            self._open_line = True

    async def _on_tool_start(self, payload: Any) -> None:
        if not isinstance(payload, ToolStarted):
            return
        self.tool_calls += 1
        self._pending_args[payload.tool_call_id] = dict(payload.arguments)
        self.newline()
        args = json.dumps(payload.arguments, ensure_ascii=False)
        print(f"\n\033[36m▸ {payload.name}\033[0m {args[:160]}", flush=True)

    async def _on_tool_finish(self, payload: Any) -> None:
        if not isinstance(payload, ToolFinished):
            return
        outcome = payload.outcome
        arguments = self._pending_args.pop(payload.tool_call_id, {})
        if outcome.is_error:
            self.errors += 1
            detail = failure_reason(outcome.content)
            print(f"\033[31m✗ {payload.name}\033[0m \033[2m{detail}\033[0m", flush=True)
        else:
            detail = tool_summary(payload.name, arguments, outcome.value, outcome.content)
            print(
                f"\033[32m✓\033[0m {payload.name} \033[2m{detail} · {payload.duration_ms} ms\033[0m",
                flush=True,
            )

    def newline(self) -> None:
        if self._open_line:
            print(flush=True)
            self._open_line = False


class ConsoleApprover:
    """终端确认。默认拒绝：回车即拒绝，必须显式输入 y。

    `always` 只对普通审批生效（用户输入 `a` 后本会话内自动放行）；`must_confirm`
    的请求（重放守卫 / always_confirm / 后台执行守卫）必须逐次确认，既不能被
    `always` 自动批准，输入 `a` 也不能把它计入"全部允许"。
    """

    def __init__(self) -> None:
        self.always = False

    async def approve(self, request: ApprovalRequest) -> ApprovalOutcome:
        if self.always and not request.must_confirm:
            return ApprovalOutcome(approved=True, note="auto-approved in this session")
        print("\n\033[33m⚠ 需要确认\033[0m")
        print(f"  工具：{request.tool}（{request.danger}）")
        print(f"  原因：{request.reason}")
        print(f"  参数：{json.dumps(request.arguments, ensure_ascii=False)[:500]}")
        if request.must_confirm:
            print("  注意：此操作必须逐次确认，不能用 a/全部允许跳过。")
            prompt = "  允许执行？（必须逐次确认）[y/N] "
        else:
            prompt = "  允许执行？[y/N/a=本次会话内全部允许] "
        answer = (await asyncio.to_thread(input, prompt)).strip().lower()
        if request.must_confirm:
            return ApprovalOutcome(approved=answer in {"y", "yes"}, note=answer or "denied")
        if answer in {"a", "all"}:
            self.always = True
            return ApprovalOutcome(approved=True, note="approved for the rest of the session")
        return ApprovalOutcome(approved=answer in {"y", "yes"}, note=answer or "denied")


def _title(prompt: str) -> str:
    """会话标题。截断时补省略号——否则列表里看着像一句说完了的话。

    边界口径与 `clip_inline` 不同：`<=40` 原样、`>40` 取前 40 字符再补省略号
    （`clip_inline` 会把上限让给省略号，结果少 1 字符），故这里只用 `collapse_ws`。
    """
    text = collapse_ws(prompt)
    return text if len(text) <= 40 else text[:40] + "…"


def _settings(permission: str | None) -> Settings:
    settings = Settings.load()
    setup_logging(settings.log_level, json_output=settings.json_logs)
    if permission:
        settings = settings.model_copy(update={"permission": PermissionMode(permission)})
    return settings


def _guard_direct_write(settings: Settings, command: str) -> None:
    """写入口的单写者守卫：同一 data_dir 已有后端（或状态不确定）时拒绝直接写入。

    CLI 的 chat/run 会在本进程创建 Runtime、写会话日志并启动提醒调度；若同一
    数据目录已有独立后端在服务，两者会同时写会话与提醒状态，形成第二个写者。
    这里只允许在后端明确不存在（`stopped`）时继续；残留文件/不可达按"不确定"
    拒绝，避免静默绕过。只读命令、status、stop 不走这里。

    这是 probe 契约（端口/控制/healthz），只负责识别"已有后端/残留态"并保留原有
    拒绝文案；跨进程的所有权由 `_writer_lock_guard` 的 OS 独占锁保证。
    """
    probe = probe_backend(settings.data_dir)
    if probe.state == "running" and probe.url is not None:
        print(
            f"拒绝执行 {command}：同一数据目录已有独立后端在运行（{probe.url}）。\n"
            "CLI 直接执行会与常驻后端同时写会话/提醒状态，形成第二个写者，因此不再继续。\n"
            "请改用该后端的界面或 HTTP 接口，或先执行 `stop` 停止后端后再用 CLI；\n"
            "如需并行使用，请用隔离的数据目录（例如设置 UA_DATA_DIR）。",
            file=sys.stderr,
            flush=True,
        )
        raise typer.Exit(1)
    if probe.state != "stopped":
        print(
            f"拒绝执行 {command}：{probe.detail}。\n"
            f"为避免误判或静默绕过单写者限制，本次不直接写入数据目录 {settings.data_dir}。\n"
            "请先执行 `status` 确认；确无后端运行时，可删除残留的 ui-port/backend.json "
            "后重试，或使用隔离的数据目录（UA_DATA_DIR）。",
            file=sys.stderr,
            flush=True,
        )
        raise typer.Exit(1)


@contextlib.contextmanager
def _writer_lock_guard(settings: Settings, command: str) -> Iterator[None]:
    """CLI 写入口与独立后端共享同一所有权契约：先按 probe 契约拒绝已有后端/残留态，
    再非阻塞抢同一把按 data_dir 的 OS 独占锁；抢不到就拒绝写入而不是抢目录。锁持有
    到命令结束，避免与并发 CLI/后端形成第二个写者。异常退出时 OS 自动释放锁。
    """
    _guard_direct_write(settings, command)
    try:
        lock = acquire_writer_lock(settings.data_dir)
    except WriterBusyError:
        print(
            f"拒绝执行 {command}：同一数据目录已有活跃写者持有独占锁"
            f"（{settings.data_dir}）。另一个 CLI 或后端正在写入；"
            "请等它结束、改用其界面/HTTP 接口，或用隔离数据目录（UA_DATA_DIR）。",
            file=sys.stderr,
            flush=True,
        )
        raise typer.Exit(1) from None
    try:
        yield
    finally:
        release_writer_lock(lock)


@contextlib.asynccontextmanager
async def _runtime(settings: Settings) -> AsyncIterator[Runtime]:
    """创建 Runtime 并在退出时关闭（正常返回与异常路径都保证 close）。"""
    runtime = await Runtime.create(settings)
    try:
        yield runtime
    finally:
        await runtime.close()


async def _open_session_for_write(runtime: Runtime, session_id: str | None, *, title: str) -> Any:
    """打开会话并接管写入权：恢复指定会话，否则新建。

    单轮/交互模式都要接管写入权：上一次可能是被 kill 的，日志里留着半开的 turn。
    不修的话，这一轮的 `turn = last_turn() + 1` 会算在一个没有 turn/end 的
    半轮之后，而模型会看到"上一个工具调用没有结果"却没人解释。
    只读的 `_show` / `_export` 走的仍是 `open_session`。
    """
    if session_id:
        return await runtime.resume_session(session_id)
    return await runtime.new_session(title=title)


def _console_agent(
    runtime: Runtime, log: Any, approver: Any, bus: TypedEventBus
) -> tuple[ConsoleRenderer, Any]:
    """装配终端渲染器（订阅 bus）与会话 Agent，返回 (renderer, agent)。"""
    renderer = ConsoleRenderer()
    renderer.attach(bus)
    agent = runtime.agent(log, approver=approver, bus=bus)
    return renderer, agent


async def _single_turn(
    settings: Settings, prompt: str, *, session_id: str | None, approver: Any
) -> int:
    async with _runtime(settings) as runtime:
        log = await _open_session_for_write(runtime, session_id, title=_title(prompt))
        bus = _new_bus()
        renderer, agent = _console_agent(runtime, log, approver, bus)
        agent.send(prompt)
        result = await agent.run_turn()
        renderer.newline()
        if result is None:
            print("没有执行任何 turn", flush=True)
            return 1
        usage = result.usage
        print(
            f"\n[{result.reason}] steps={result.steps} "
            f"tokens={usage.input_tokens}+{usage.output_tokens} session={log.session_id}",
            flush=True,
        )
        if result.error:
            print(f"\033[31merror: {result.error.get('code')} {result.error.get('message')}\033[0m")
            return 1
        return 0


async def _chat(settings: Settings, *, session_id: str | None) -> None:
    async with _runtime(settings) as runtime:
        approver = ConsoleApprover()
        bus = _new_bus()

        # 主动提醒发在 Runtime 级常驻总线上（会话总线在用户不发消息时不存在）。
        # 到点后即使没有新输入，这里也会把提醒打到终端——这就是"不用再发消息也收到通知"。
        async def _on_notice(payload: Any) -> None:
            # duck typing：提醒发的是 ReminderNotice（platform 层，避免逆流依赖），
            # 命令结果发的是 NoticeRaised（runtime 层）。两者形状相同，都按 text/source 读。
            text = getattr(payload, "text", None)
            source = getattr(payload, "source", "")
            if isinstance(text, str):
                tag = "⏰ 提醒" if source == "reminder" else "通知"
                print(f"\n\033[35m{tag}\033[0m: {text}", flush=True)

        unsub_notice = runtime.notice_bus.on(EVENT_NOTICE, _on_notice)
        # 交互模式走统一生命周期启动常驻组件（提醒调度）。同一数据目录已有健康后端时
        # 命令入口已在 `_guard_direct_write` 拒绝执行，不会走到这里。
        await runtime.lifecycle.start()

        log = await _open_session_for_write(runtime, session_id, title="interactive")
        renderer, agent = _console_agent(runtime, log, approver, bus)
        print(f"Universal Agent ｜ session={log.session_id} ｜ permission={settings.permission}")
        print("输入 /exit 退出，/metrics 看统计，Ctrl+C 中断当前轮\n")
        try:
            while True:
                try:
                    line = (await asyncio.to_thread(input, "\033[1m你 ›\033[0m ")).strip()
                except EOFError:
                    break
                if not line:
                    continue
                if line in {"/exit", "/quit"}:
                    break
                if line == "/metrics":
                    metrics = SessionMetrics.from_events(log.events)
                    print(metrics.model_dump_json(indent=2))
                    continue
                if line == "/tools":
                    print("\n".join(runtime.tools.names))
                    continue
                agent.send(line)
                try:
                    await agent.run_turn()
                except KeyboardInterrupt:
                    agent.cancel(CancelCause.USER, reason="ctrl-c")
                    print("\n[已取消]")
                renderer.newline()
                print()
        finally:
            unsub_notice()


def _new_bus() -> TypedEventBus:
    return TypedEventBus()


@app.command()
def chat(
    session: Annotated[str | None, typer.Option("--session", "-s", help="恢复指定会话")] = None,
    permission: Annotated[
        str | None, typer.Option("--permission", "-p", help="ask|allow|readonly|deny")
    ] = None,
) -> None:
    """进入交互式对话。"""
    settings = _settings(permission)
    with _writer_lock_guard(settings, "chat"):
        asyncio.run(_chat(settings, session_id=session))


@app.command()
def run(
    prompt: Annotated[str, typer.Argument(help="一次性任务")],
    session: Annotated[str | None, typer.Option("--session", "-s")] = None,
    permission: Annotated[str | None, typer.Option("--permission", "-p")] = None,
    yes: Annotated[bool, typer.Option("--yes", "-y", help="自动批准所有工具调用")] = False,
) -> None:
    """执行一次性任务（默认拒绝所有需要确认的工具）。"""
    settings = _settings(permission or ("allow" if yes else None))
    with _writer_lock_guard(settings, "run"):
        code = asyncio.run(_single_turn(settings, prompt, session_id=session, approver=None))
    raise typer.Exit(code)


@app.command("mcp-serve")
def mcp_serve(
    permission: Annotated[
        str | None,
        typer.Option(
            "--permission",
            "-p",
            help="ask|allow|readonly|deny（默认 ask：只读放行，写/执行类无审批人按 fail-closed 拒绝）",
        ),
    ] = None,
) -> None:
    """以 MCP 服务端（stdio JSON-RPC）对外暴露本机工具。

    stdout 只输出协议消息；日志走 stderr。没有交互审批宿主，被策略要求确认的调用
    会直接返回 TOOL_DENIED；确需放开写/执行类工具时显式传 `-p allow`。
    """
    settings = _settings(permission or "ask")
    with _writer_lock_guard(settings, "mcp-serve"):
        code = asyncio.run(serve_mcp(settings))
    raise typer.Exit(code)


@app.command("sessions")
def list_sessions() -> None:
    """列出历史会话。"""
    settings = _settings(None)
    asyncio.run(_print_sessions(settings))


async def _print_sessions(settings: Settings) -> None:
    async with _runtime(settings) as runtime:
        metas = await runtime.list_sessions()
    if not metas:
        print("（还没有会话）")
        return
    for meta in metas:
        title = meta.title or "(未命名)"
        print(f"{meta.session_id}  {meta.created:%Y-%m-%d %H:%M}  {title}")


@app.command()
def show(session: Annotated[str, typer.Argument(help="会话 ID")]) -> None:
    """打印会话记录与统计。"""
    settings = _settings(None)
    asyncio.run(_show(settings, session))


async def _show(settings: Settings, session_id: str) -> None:
    async with _runtime(settings) as runtime:
        log = await runtime.open_session(session_id)
    for event in log.events:
        if event.type is SessionEventType.USER_MESSAGE:
            print(f"\n\033[1m用户\033[0m: {event.message().text}")
        elif event.type is SessionEventType.ASSISTANT_MESSAGE:
            print(f"\033[1m助手\033[0m: {event.message().text}")
        elif event.type is SessionEventType.TOOL_RESULT:
            code = event.tool_result_code()
            mark = "✗" if code else "✓"
            message = event.data.get("message")
            call_id = message.get("tool_call_id", "") if isinstance(message, dict) else ""
            print(f"  {mark} {call_id} {code or ''}")
    print("\n" + SessionMetrics.from_events(log.events).model_dump_json(indent=2))


@app.command()
def export(
    session: Annotated[str, typer.Argument(help="会话 ID")],
    output: Annotated[
        str | None, typer.Option("--output", "-o", help="输出文件；默认打印到 stdout")
    ] = None,
    fmt: Annotated[str, typer.Option("--format", "-f", help="markdown|json")] = "markdown",
) -> None:
    """导出会话（markdown 便于阅读，json 便于归档）。"""
    settings = _settings(None)
    asyncio.run(_export(settings, session, output, fmt))


async def _export(settings: Settings, session_id: str, output: str | None, fmt: str) -> None:
    from pathlib import Path

    async with _runtime(settings) as runtime:
        log = await runtime.open_session(session_id)

    body = render_json(log) if fmt == "json" else render_markdown(log)

    if output:
        # CLI 已经退出运行时，这里写盘不涉及事件循环里的阻塞——但仍用 to_thread 保持习惯一致。
        await asyncio.to_thread(Path(output).write_text, body, "utf-8")
        print(f"已写入 {output}")
    else:
        print(body)


@app.command("tools")
def list_tools() -> None:
    """列出已注册工具。"""
    settings = _settings(None)
    asyncio.run(_list_tools(settings))


async def _list_tools(settings: Settings) -> None:
    async with _runtime(settings) as runtime:
        for name in runtime.tools.names:
            tool = runtime.tools.require(name)
            print(f"{name:24} {tool.danger:12} {tool.description[:70]}")


@app.command()
def status() -> None:
    """查询同一数据目录下的独立后端是否在运行（不启动任何常驻组件）。"""
    settings = _settings(None)
    raise typer.Exit(status_backend(settings.data_dir))


@app.command()
def stop() -> None:
    """请求同一数据目录下的独立后端正常停止（仅支持通过独立后端入口启动的实例）。"""
    settings = _settings(None)
    raise typer.Exit(stop_backend(settings.data_dir))


@app.command("skills")
def list_skills() -> None:
    """列出可用技能。"""
    settings = _settings(None)
    registry = SkillRegistry.load_dir(settings.skills_dir)
    if not registry.names:
        print(f"（{settings.skills_dir} 下没有技能）")
        return
    for skill in registry.all():
        print(f"{skill.name:20} {skill.description}")


orchestration_cli = typer.Typer(
    add_completion=False,
    help="多智能体编排：worker 上报/提问/查消息/发消息，控制面状态/任务/门禁/消息/答复",
)


@orchestration_cli.command("report")
def orchestration_report(
    dispatch: Annotated[str, typer.Option("--dispatch", help="派发 id（dsp_...）")],
    outcome: Annotated[str, typer.Option("--outcome", help="succeeded|failed|blocked")],
    summary: Annotated[str, typer.Option("--summary", help="一句话结论")] = "",
    files: Annotated[str, typer.Option("--files", help="改动或涉及的文件，逗号分隔")] = "",
) -> None:
    """向本机后端上报本次派发的收尾结论（与答复末尾的收尾块等价）。"""
    from universal_agent.interfaces.cli.orchestration_report import post_orchestration_report

    try:
        result = post_orchestration_report(
            dispatch_id=dispatch,
            outcome=outcome,
            summary=summary,
            files=[item.strip() for item in files.split(",") if item.strip()],
        )
    except RuntimeError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(1) from exc
    raw_task = result.get("task")
    task: dict[str, Any] = raw_task if isinstance(raw_task, dict) else {}
    typer.echo(
        f"已上报：dispatch={dispatch} task={task.get('id', '')} status={task.get('status', '')}"
    )


@orchestration_cli.command("ask")
def orchestration_ask(
    dispatch: Annotated[str, typer.Option("--dispatch", help="派发 id（dsp_...）")],
    question: Annotated[str, typer.Option("--question", help="要向协调者确认的问题")],
    options: Annotated[str, typer.Option("--options", help="可选项，逗号分隔")] = "",
    timeout_s: Annotated[float, typer.Option("--timeout", help="等待答复的最长秒数")] = 300.0,
    no_wait: Annotated[bool, typer.Option("--no-wait", help="只登记提问，不等待答复")] = False,
) -> None:
    """向协调者/用户提问并等待答复（worker 通道；答复后打印答复内容继续工作）。"""
    from universal_agent.interfaces.cli.orchestration_report import (
        ask_orchestration_question,
        wait_for_orchestration_answer,
    )

    option_list = [item.strip() for item in options.split(",") if item.strip()]
    try:
        created = ask_orchestration_question(
            dispatch_id=dispatch, question=question, options=option_list
        )
        raw_question = created.get("question")
        question_record: dict[str, Any] = raw_question if isinstance(raw_question, dict) else {}
        question_id = str(question_record.get("id") or "")
        if no_wait:
            typer.echo(f"已提问：question={question_id} dispatch={dispatch}（未等待答复）")
            return
        answered = wait_for_orchestration_answer(question_id, timeout_s=timeout_s)
    except RuntimeError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(1) from exc
    if str(answered.get("status") or "") == "answered":
        typer.echo(f"答复：{answered.get('answer') or ''}")
        return
    typer.echo("提问未获答复（已随派发作废）；请按收尾协议如实汇报当前进展", err=True)
    raise typer.Exit(2)


def _print_orch_messages(messages: list[Any], acked: int = 0) -> None:
    """打印收件箱消息列表：类型/消息 id/收发方/主题/线程/正文。"""
    if not messages:
        typer.echo("没有新消息")
        return
    for raw in messages:
        item = raw if isinstance(raw, dict) else {}
        reply = f"  reply_to={item.get('reply_to')}" if item.get("reply_to") else ""
        typer.echo(
            f"[{item.get('type')}] {item.get('id')}  {item.get('from')} → {item.get('to')}"
            f"  {item.get('subject')}{reply}"
        )
        body = str(item.get("body") or "").strip()
        if body:
            typer.echo("  " + body.replace("\n", "\n  "))
    if acked:
        typer.echo(f"已确认 {acked} 条消息")


@orchestration_cli.command("check")
def orchestration_check(
    session_id: Annotated[
        str | None,
        typer.Argument(help="群聊会话 ID（管理员/协调者查收件箱；worker 改用 --dispatch）"),
    ] = None,
    dispatch: Annotated[
        str | None, typer.Option("--dispatch", help="派发 id（dsp_...；worker 通道）")
    ] = None,
    reader: Annotated[
        str,
        typer.Option("--reader", help="读者：参与者引用 / dispatch:<id> / user（默认协调者）"),
    ] = "user",
    peek: Annotated[bool, typer.Option("--peek", help="只看不标记已读")] = False,
    ack: Annotated[bool, typer.Option("--ack", help="同时确认收到（ack）")] = False,
    limit: Annotated[int, typer.Option("--limit", help="最多读取条数")] = 100,
    as_json: Annotated[bool, typer.Option("--json", help="输出完整 JSON")] = False,
) -> None:
    """查看发给自己的未读编排消息（默认读取即标记已读；--ack 同时确认收到）。"""
    if dispatch and session_id:
        typer.echo("--dispatch 与 session_id 只能给一个", err=True)
        raise typer.Exit(1)
    if dispatch:
        from universal_agent.interfaces.cli.orchestration_report import (
            check_orchestration_inbox,
        )

        try:
            data = check_orchestration_inbox(dispatch, peek=peek, ack=ack, limit=limit)
        except RuntimeError as exc:
            typer.echo(str(exc), err=True)
            raise typer.Exit(1) from exc
        messages = data.get("messages") or []
    elif session_id:
        from universal_agent.interfaces.cli.orchestration_client import OrchestrationClient

        def _run_admin(client: OrchestrationClient) -> dict[str, Any]:
            result = client.inbox(session_id, reader=reader, peek=peek, limit=limit)
            if ack:
                canonical = str(result.get("reader") or reader)
                count = 0
                for item in result.get("messages") or []:
                    message_id = str(item.get("id") or "") if isinstance(item, dict) else ""
                    if message_id:
                        client.ack_message(session_id, message_id, reader=canonical)
                        count += 1
                result["acked"] = count
            return result

        data = _orch_call(_run_admin)
        messages = data.get("messages") or []
    else:
        typer.echo(
            "请给出群聊会话 ID（管理员/协调者），或用 --dispatch 以 worker 身份查看收件箱",
            err=True,
        )
        raise typer.Exit(1)
    if as_json:
        _emit_json(data if isinstance(data, dict) else {"messages": messages})
        return
    _print_orch_messages(messages, acked=int(data.get("acked") or 0))


@orchestration_cli.command("send")
def orchestration_send(
    dispatch: Annotated[str, typer.Option("--dispatch", help="派发 id（dsp_...）")],
    subject: Annotated[str, typer.Option("--subject", help="消息主题")],
    body: Annotated[str, typer.Option("--body", help="消息正文")] = "",
    message_type: Annotated[
        str, typer.Option("--type", help="status|escalation|question")
    ] = "status",
    to: Annotated[
        str,
        typer.Option("--to", help="收件人：run:<id> / dispatch:<id> / @all / 协调者；空=协调者"),
    ] = "",
    reply_to: Annotated[
        str | None, typer.Option("--reply-to", help="回复的消息 id（msg_...）")
    ] = None,
) -> None:
    """worker 通道：按派发身份给协调者/群聊发消息（收尾仍用 report/收尾块）。"""
    from universal_agent.interfaces.cli.orchestration_report import send_orchestration_message

    try:
        data = send_orchestration_message(
            dispatch_id=dispatch,
            subject=subject,
            body=body,
            message_type=message_type,
            to=to,
            reply_to=reply_to,
        )
    except RuntimeError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(1) from exc
    message = _as_dict(data.get("message"))
    typer.echo(
        f"已发送消息 {message.get('id')}（type={message.get('type')}，to={message.get('to')}）"
    )


def _orch_call(call: Callable[[Any], dict[str, Any]]) -> dict[str, Any]:
    """创建编排控制面客户端并调用；失败统一转非零退出码。"""
    from universal_agent.interfaces.cli.orchestration_client import (
        OrchestrationClient,
        OrchestrationClientError,
    )

    try:
        return call(OrchestrationClient())
    except OrchestrationClientError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(1) from exc


def _emit_json(data: dict[str, Any]) -> None:
    typer.echo(json.dumps(data, ensure_ascii=False, indent=2))


def _as_dict(value: Any) -> dict[str, Any]:
    """把响应里可能是任意值的字段收敛成 dict，便于安全取值。"""
    return value if isinstance(value, dict) else {}


@orchestration_cli.command("status")
def orchestration_status(
    session_id: Annotated[str, typer.Argument(help="群聊会话 ID")],
    as_json: Annotated[bool, typer.Option("--json", help="输出完整 JSON")] = False,
) -> None:
    """查看会话最近一个编排运行：任务 / 门禁 / 最近邮件。"""
    data = _orch_call(lambda client: client.view(session_id))
    if as_json:
        _emit_json(data)
        return
    run = _as_dict(data.get("run"))
    if not run:
        typer.echo("该会话还没有编排运行")
        return
    typer.echo(f"run {run.get('id')}  status={run.get('status')}  {run.get('objective') or ''}")
    for task in data.get("tasks") or []:
        dispatches = task.get("dispatches") or []
        assignee = task.get("assignee") or "-"
        title = task.get("title") or ""
        typer.echo(
            f"  task {task.get('id')}  {task.get('status')}  assignee={assignee}"
            f"  dispatch={len(dispatches)}  {title}"
        )
    for gate in data.get("gates") or []:
        typer.echo(
            f"  gate {gate.get('id')}  task={gate.get('task_id')}  {gate.get('status')}"
            f"  {gate.get('question') or ''}"
        )
    for item in data.get("questions") or []:
        if item.get("status") != "pending":
            continue
        msg_ref = f"（消息 {item.get('message_id')}）" if item.get("message_id") else ""
        typer.echo(
            f"  question {item.get('id')}  dispatch={item.get('dispatch_id')}"
            f"  {item.get('question') or ''}{msg_ref}"
        )
    messages = data.get("messages") or []
    latest = messages[-1].get("subject") if messages else ""
    typer.echo(f"messages: {len(messages)}" + (f"（最近：{latest}）" if latest else ""))


@orchestration_cli.command("questions")
def orchestration_questions(
    session_id: Annotated[str, typer.Argument(help="群聊会话 ID")],
    status: Annotated[str, typer.Option("--status", help="pending|answered|expired")] = "",
    as_json: Annotated[bool, typer.Option("--json", help="输出完整 JSON")] = False,
) -> None:
    """列出当前编排运行的 worker 提问（含答复）。"""
    data = _orch_call(lambda client: client.list_questions(session_id, status=status or None))
    if as_json:
        _emit_json(data)
        return
    questions = data.get("questions") or []
    if not questions:
        typer.echo("当前没有 worker 提问")
        return
    for item in questions:
        typer.echo(
            f"  {item.get('id')}  {item.get('status')}  dispatch={item.get('dispatch_id')}"
            f"  {item.get('question') or ''}"
        )
        if item.get("answer"):
            typer.echo(f"    答复：{item.get('answer')}")


@orchestration_cli.command("answer")
def orchestration_answer(
    session_id: Annotated[str, typer.Argument(help="群聊会话 ID")],
    question_id: Annotated[str, typer.Argument(help="提问 id（q_...）")],
    answer: Annotated[str, typer.Option("--answer", help="答复内容")],
    answered_by: Annotated[str | None, typer.Option("--by", help="答复人标识（默认 user）")] = None,
    as_json: Annotated[bool, typer.Option("--json", help="输出完整 JSON")] = False,
) -> None:
    """答复 worker 的中途提问（答复后立即唤醒同一 worker 继续任务）。"""
    data = _orch_call(
        lambda client: client.answer_question(
            session_id, question_id, answer=answer, answered_by=answered_by
        )
    )
    if as_json:
        _emit_json(data)
        return
    question = _as_dict(data.get("question"))
    dispatch = _as_dict(data.get("dispatch"))
    typer.echo(
        f"已回答提问 {question.get('id') or question_id}"
        f"（dispatch {dispatch.get('id')} status={dispatch.get('status')}）"
    )


orchestration_task_cli = typer.Typer(add_completion=False, help="编排任务：创建 / 派发 / 查看输出")
orchestration_gate_cli = typer.Typer(add_completion=False, help="决策门禁：创建 / 决议")
orchestration_message_cli = typer.Typer(add_completion=False, help="编排邮件：发送一条消息")


@orchestration_task_cli.command("create")
def orchestration_task_create(
    session_id: Annotated[str, typer.Argument(help="群聊会话 ID")],
    spec: Annotated[str, typer.Option("--spec", help="任务工作说明")],
    title: Annotated[str | None, typer.Option("--title", help="任务标题")] = None,
    task_id: Annotated[str | None, typer.Option("--task-id", help="显式任务 id")] = None,
    deps: Annotated[str, typer.Option("--deps", help="依赖任务 id，逗号分隔")] = "",
    parent_id: Annotated[str | None, typer.Option("--parent", help="父任务 id")] = None,
    assignee: Annotated[
        str | None,
        typer.Option("--assignee", help="执行者引用（如 cli:codex）；填了会由监督器自动派发"),
    ] = None,
    as_json: Annotated[bool, typer.Option("--json", help="输出完整 JSON")] = False,
) -> None:
    """新建编排任务（依赖未完成的为 pending，否则 ready）。"""
    dep_ids = [item.strip() for item in deps.split(",") if item.strip()]
    data = _orch_call(
        lambda client: client.create_task(
            session_id,
            spec=spec,
            title=title,
            task_id=task_id,
            deps=dep_ids,
            parent_id=parent_id,
            assignee=assignee,
        )
    )
    if as_json:
        _emit_json(data)
        return
    task = _as_dict(data.get("task"))
    run = _as_dict(data.get("run"))
    typer.echo(f"已创建任务 {task.get('id')}（status={task.get('status')}，run={run.get('id')}）")


@orchestration_task_cli.command("dispatch")
def orchestration_task_dispatch(
    session_id: Annotated[str, typer.Argument(help="群聊会话 ID")],
    task_id: Annotated[str, typer.Argument(help="任务 id")],
    participant: Annotated[str, typer.Option("--participant", help="执行者引用（如 cli:codex）")],
    prompt: Annotated[str | None, typer.Option("--prompt", help="覆盖派发提示词")] = None,
    timeout_s: Annotated[
        float, typer.Option("--timeout", help="等待 worker 整轮结束的秒数（同步阻塞）")
    ] = 600.0,
    as_json: Annotated[bool, typer.Option("--json", help="输出完整 JSON")] = False,
) -> None:
    """把 ready 任务立即派发给指定执行者（会等到该轮 worker 结束才返回）。"""
    data = _orch_call(
        lambda client: client.dispatch_task(
            session_id,
            task_id,
            participant=participant,
            prompt=prompt,
            timeout_s=timeout_s,
        )
    )
    if as_json:
        _emit_json(data)
        return
    task = _as_dict(data.get("task"))
    typer.echo(f"已派发任务 {task.get('id') or task_id}（status={task.get('status')}）")


@orchestration_task_cli.command("output")
def orchestration_task_output(
    session_id: Annotated[str, typer.Argument(help="群聊会话 ID")],
    task_id: Annotated[str, typer.Argument(help="任务 id")],
    as_json: Annotated[bool, typer.Option("--json", help="输出完整 JSON")] = False,
) -> None:
    """回看任务各次派发的 worker 原始输出。"""
    data = _orch_call(lambda client: client.task_output(session_id, task_id))
    if as_json:
        _emit_json(data)
        return
    dispatches = data.get("dispatches") or []
    if not dispatches:
        typer.echo(f"任务 {task_id} 还没有派发记录")
        return
    for item in dispatches:
        typer.echo(
            f"—— dispatch {item.get('id')}  attempt={item.get('attempt')}"
            f"  status={item.get('status')}  participant={item.get('participant')} ——"
        )
        if item.get("output_available"):
            typer.echo(str(item.get("output") or ""))
        else:
            typer.echo("（无输出子会话记录）")


@orchestration_gate_cli.command("create")
def orchestration_gate_create(
    session_id: Annotated[str, typer.Argument(help="群聊会话 ID")],
    task_id: Annotated[str, typer.Argument(help="任务 id")],
    question: Annotated[str, typer.Option("--question", help="需要拍板的问题")],
    options: Annotated[str, typer.Option("--options", help="选项，逗号分隔")] = "",
    as_json: Annotated[bool, typer.Option("--json", help="输出完整 JSON")] = False,
) -> None:
    """给 pending/ready 任务加决策门禁（任务转 blocked 直到首次决议）。"""
    option_list = [item.strip() for item in options.split(",") if item.strip()]
    data = _orch_call(
        lambda client: client.create_gate(
            session_id, task_id, question=question, options=option_list
        )
    )
    if as_json:
        _emit_json(data)
        return
    gate = _as_dict(data.get("gate"))
    task = _as_dict(data.get("task"))
    typer.echo(f"已创建门禁 {gate.get('id')}（任务 {task.get('id')} status={task.get('status')}）")


@orchestration_gate_cli.command("resolve")
def orchestration_gate_resolve(
    session_id: Annotated[str, typer.Argument(help="群聊会话 ID")],
    gate_id: Annotated[str, typer.Argument(help="门禁 id")],
    resolution: Annotated[str, typer.Option("--resolution", help="决议内容")],
    as_json: Annotated[bool, typer.Option("--json", help="输出完整 JSON")] = False,
) -> None:
    """决议门禁：第一次生效；重复同答案幂等，不同答案 409。"""
    data = _orch_call(
        lambda client: client.resolve_gate(session_id, gate_id, resolution=resolution)
    )
    if as_json:
        _emit_json(data)
        return
    gate = _as_dict(data.get("gate"))
    task = _as_dict(data.get("task"))
    typer.echo(
        f"已决议门禁 {gate.get('id') or gate_id}（resolution={gate.get('resolution')}，"
        f"任务 {task.get('id')} status={task.get('status')}）"
    )


@orchestration_message_cli.command("send")
def orchestration_message_send(
    session_id: Annotated[str, typer.Argument(help="群聊会话 ID")],
    subject: Annotated[str, typer.Option("--subject", help="消息主题")],
    body: Annotated[str, typer.Option("--body", help="消息正文")] = "",
    to: Annotated[
        str,
        typer.Option(
            "--to",
            help="收件人：run:<id> / dispatch:<id> / @all / 参与者引用 / 协调者；空=整个运行",
        ),
    ] = "",
    message_type: Annotated[
        str,
        typer.Option(
            "--type", help="status|dispatch|worker_done|escalation|question|decision_gate|heartbeat"
        ),
    ] = "status",
    sender: Annotated[str, typer.Option("--sender", help="发件人标识")] = "user",
    reply_to: Annotated[
        str | None,
        typer.Option(
            "--reply-to", help="被回复的消息 id（msg_...）；回复待答提问会联动答复并唤醒 worker"
        ),
    ] = None,
    as_json: Annotated[bool, typer.Option("--json", help="输出完整 JSON")] = False,
) -> None:
    """发一条编排邮件（地址解析 + 收件箱投递；回复待答提问时联动答复唤醒）。"""
    data = _orch_call(
        lambda client: client.send_message(
            session_id,
            subject=subject,
            body=body,
            to=to,
            message_type=message_type,
            sender=sender,
            reply_to=reply_to,
        )
    )
    if as_json:
        _emit_json(data)
        return
    message = _as_dict(data.get("message"))
    typer.echo(
        f"已记录消息 {message.get('id')}（type={message.get('type')}，to={message.get('to')}）"
    )
    if data.get("auto_answered"):
        typer.echo(f"  （已作为提问 {data.get('auto_answered')} 的答复并唤醒同一 worker）")
    for raw in data.get("deliveries") or []:
        item = raw if isinstance(raw, dict) else {}
        if item.get("pending_question"):
            typer.echo(
                f"  （派发 {item.get('dispatch_id')} 正等待提问 {item.get('pending_question')} "
                "的答复；消息将在答复唤醒时随答复一并投递）"
            )
        elif item.get("wake_requested"):
            typer.echo(f"  （派发 {item.get('dispatch_id')} 等待中，已安排唤醒并投递消息）")


@orchestration_message_cli.command("ack")
def orchestration_message_ack(
    session_id: Annotated[str, typer.Argument(help="群聊会话 ID")],
    message_id: Annotated[str, typer.Argument(help="消息 id（msg_...）")],
    reader: Annotated[
        str, typer.Option("--reader", help="读者：参与者引用 / dispatch:<id> / user")
    ] = "user",
    as_json: Annotated[bool, typer.Option("--json", help="输出完整 JSON")] = False,
) -> None:
    """把一条编排邮件标为某读者已读并确认收到（幂等）。"""
    data = _orch_call(lambda client: client.ack_message(session_id, message_id, reader=reader))
    if as_json:
        _emit_json(data)
        return
    message = _as_dict(data.get("message"))
    typer.echo(f"已确认消息 {message.get('id') or message_id}（reader={data.get('reader')}）")


orchestration_cli.add_typer(orchestration_task_cli, name="task")
orchestration_cli.add_typer(orchestration_gate_cli, name="gate")
orchestration_cli.add_typer(orchestration_message_cli, name="message")
app.add_typer(orchestration_cli, name="orchestration")


def main() -> None:
    app()


__all__ = ["ConsoleApprover", "ConsoleRenderer", "app", "main"]
