"""API 模块辅助（R1-09 内部拆分）：恢复执行证据/派发状态投影、心跳请求解析、loopback/origin 安全守卫、工作区定位、UI 挂载与工具状态视图。函数体逐字搬移，create_app 反向 import。"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import (
    FileResponse,
    Response,
)
from fastapi.staticfiles import StaticFiles
from pydantic import ValidationError

from universal_agent.agent.loop import (
    AgentStatus,
)
from universal_agent.agent.runtime_events import (
    EVENT_NOTICE,
    NoticeRaised,
)

# FE 产品接口层（补齐新后端尚未覆盖的产品 API）
from universal_agent.bootstrap.application import Runtime
from universal_agent.heartbeat.contracts import (
    HeartbeatBudget,
    HeartbeatNotificationPref,
)
from universal_agent.heartbeat.service import HeartbeatError
from universal_agent.interfaces.api.common import (
    ADMIN_COOKIE_NAME,
    is_loopback_host,
    require_loopback,
    session_workspace,
)
from universal_agent.interfaces.api.product_support import error_status
from universal_agent.interfaces.api.requests import (
    HeartbeatModeParseError,
)
from universal_agent.kernel.clock import parse_iso_utc
from universal_agent.kernel.errors import (
    SessionError,
)
from universal_agent.kernel.execution import ToolExecution
from universal_agent.kernel.goal import GoalAction, GoalOrigin
from universal_agent.session import commands
from universal_agent.session.events import SessionEventType
from universal_agent.session.goal import (
    SessionGoalService,
    fold_goal,
)
from universal_agent.tool.execution.local import (
    ExecError,
    Workspace,
)
from universal_agent.tool.registry import sanitize_tool_name

_HEARTBEAT_NOT_FOUND_CODES = frozenset({"task_not_found"})


_HEARTBEAT_CONFLICT_CODES = frozenset(
    {
        "task_not_active",
        "task_cancelled",
        "task_paused",
        "user_schedule_priority",
        "config_version_mismatch",
        "agent_cannot_resume_user_paused_task",
    }
)


def resume_execution_evidence(
    events: Any,
    *,
    since_seq: int,
    tool_call_id: str | None,
    since_ts: datetime | None = None,
) -> str | None:
    """从续跑轮次的新增事件里找真实执行证据；找不到就返回 None（不得标 EXECUTED）。

    凭据消费发生在**工具执行前**的审批放行阶段（broker.approve →
    consume_approval_by_fingerprint），只证明"模型重发了同一调用且复用了批准"，
    不证明工具有没有跑、跑成没跑成。真正的执行证据只能是工具执行后落盘的
    `tool/result` 事件：

    - seq 必须大于续跑前的水位：排除原 turn 里那次"等待审批、未执行"的旧结果；
    - tool_call_id 必须匹配（同一调用）：否则别的工具成功不能替它作证；
    - 结果必须非错误，且执行阶段不是 NOT_EXECUTED/PARTIAL/UNKNOWN；
      旧日志没有 `execution` 字段时保守回退：只凭 is_error=False 不足以证明
      副作用真的发生，按"未证实"处理（fail-closed）。

    返回证据描述字符串（供审计 reason），无证据返回 None。
    """
    if not tool_call_id:
        return None
    for event in events:
        if event.type is not SessionEventType.TOOL_RESULT or event.seq <= since_seq:
            continue
        if since_ts is not None:
            ts = getattr(event, "ts", None)
            if ts is not None and ts < since_ts:
                continue
        raw = event.data.get("message")
        if not isinstance(raw, dict) or raw.get("tool_call_id") != tool_call_id:
            continue
        if raw.get("is_error") is True:
            continue
        execution = event.data.get("execution")
        if execution not in (ToolExecution.EXECUTED.value, ToolExecution.EXECUTED):
            # 旧日志 None / UNKNOWN / PARTIAL / NOT_EXECUTED 一律不算成功证据。
            continue
        code = event.data.get("code")
        if code not in (None, ""):
            continue
        return f"tool/result seq={event.seq} execution=executed"
    return None


def resume_dispatch_state(
    events: Any,
    *,
    tool_call_id: str | None,
    since_ts: datetime | None = None,
    since_seq: int = 0,
) -> str:
    """B5：判断获批调用在日志中处于哪个阶段（fail-closed）。

    返回 ``NO_CALL``/``NOT_STARTED`` 表示有明确"未执行"证据，可安全接续；
    ``UNKNOWN``/``ATTEMPTED`` 表示可能已有副作用，禁止自动重放。
    """
    if not tool_call_id:
        return "UNKNOWN"
    seen_call = False
    started = False
    has_result = False
    for event in events:
        if event.seq <= since_seq:
            continue
        if since_ts is not None:
            ts = getattr(event, "ts", None)
            if ts is not None and ts < since_ts:
                continue
        data = event.data if isinstance(event.data, dict) else {}
        if data.get("tool_call_id") != tool_call_id:
            continue
        if event.type is SessionEventType.TOOL_CALL:
            seen_call = True
        elif event.type is SessionEventType.TOOL_START:
            started = True
        elif event.type is SessionEventType.TOOL_RESULT:
            has_result = True
    if has_result or started:
        return "UNKNOWN"
    return "NOT_STARTED" if seen_call else "NO_CALL"


def _heartbeat_http_error(exc: HeartbeatError) -> HTTPException:
    """把服务层稳定错误码映射为 HTTP 状态（404 不存在 / 409 状态冲突 / 400 校验）。"""
    if exc.code in _HEARTBEAT_NOT_FOUND_CODES:
        status = 404
    elif exc.code in _HEARTBEAT_CONFLICT_CODES:
        status = 409
    else:
        status = 400
    return error_status(status, exc.code, exc.message)


def _parse_api_time(value: str) -> datetime:
    """解析 ISO 8601 预约时间；无时区按 UTC 处理，非法格式抛 HeartbeatError。"""
    if not (value or "").strip():
        raise HeartbeatError("invalid_next_check_at", "next_check_at must not be empty")
    try:
        return parse_iso_utc(value, naive_timezone=UTC)
    except ValueError as exc:
        raise HeartbeatError(
            "invalid_next_check_at", f"next_check_at must be ISO 8601: {value!r}"
        ) from exc


def _parse_heartbeat_budget(raw: dict[str, Any] | None) -> HeartbeatBudget:
    try:
        return HeartbeatBudget(**(raw or {}))
    except ValidationError as exc:
        raise HeartbeatError("invalid_budget", str(exc)) from exc


def _parse_heartbeat_notification(raw: dict[str, Any] | None) -> HeartbeatNotificationPref:
    try:
        return HeartbeatNotificationPref(**(raw or {}))
    except ValidationError as exc:
        raise HeartbeatError("invalid_notification", str(exc)) from exc


def _heartbeat_enum(enum_type: Any, value: Any, *, field: str) -> Any:
    if isinstance(value, enum_type):
        return value
    try:
        return enum_type(value)
    except ValueError as exc:
        allowed = ", ".join(item.value for item in enum_type)
        raise HeartbeatModeParseError(f"{field} must be one of: {allowed}") from exc


def _mount_ui(api: FastAPI, ui_dir: Path | None, admin_token: str = "") -> None:
    """把前端构建产物挂进来。未构建时静默跳过——API 不该因为缺页面而不可用。

    catch-all 必须在所有 API 路由注册之后添加，否则它会把 `/sessions` 也吃掉。
    R07：管理 cookie **只由** `/api/admin/session` 显式换票（回环 + 控制凭据，
    或一次性配对码）下发。首页文档导航、静态资源、任意 dist 文件读取一律不再
    set_cookie，普通浏览器打开页面不再自动获得管理权。
    """
    if ui_dir is None:
        return
    index = ui_dir / "index.html"
    if not index.is_file():
        return

    assets = ui_dir / "assets"
    if assets.is_dir():
        api.mount("/assets", StaticFiles(directory=assets), name="assets")

    # 入口 HTML 严禁缓存：文件名不带内容哈希，浏览器一旦按启发式缓存住旧 index，
    # 重建前端后新窗口仍会加载旧 JS（用户看到的是上一版界面，Ctrl+F5 之外无从自救）。
    # `/assets/*` 文件名带哈希，可长缓存；只要 index 每次都最新，引用就不会错。
    no_store = {
        "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
        "Pragma": "no-cache",
        "Expires": "0",
    }

    @api.get("/{full_path:path}", include_in_schema=False)
    def spa(full_path: str, request: Request) -> FileResponse:
        candidate = ui_dir / full_path
        # 只允许命中 dist 内的真实文件，避免用 `../` 读出构建目录之外的东西。
        if (
            full_path
            and candidate.is_file()
            and candidate.resolve().is_relative_to(ui_dir.resolve())
        ):
            # 静态资源：不携带任何管理 cookie（D9）；HTML 入口也不许缓存。
            if candidate.suffix.lower() == ".html":
                return FileResponse(candidate, headers=no_store)
            return FileResponse(candidate)
        # 首页文档导航不再下发管理 cookie：管理会话必须显式换票
        # （桌面启动器走 `/api/admin/session?pair=1` + `?code=...`）。
        return FileResponse(index, headers=no_store)


def _private_paths(runtime: Runtime, workspace: Workspace) -> tuple[Path, ...]:
    """文件树与直接预览执行相同限制。个人目录、受管副本可在数据根下独立授权。"""
    root = workspace.root
    settings = runtime.settings
    data = settings.data_dir.resolve()
    protected = [settings.attachments_for(root), settings.memory_file, settings.skills_dir]
    for item in (settings.env_file, settings.connectors_file, settings.mcp_servers_file):
        if item is not None:
            protected.append(item)
    if root != runtime.personal_workspace and not (
        runtime.worktrees and root in runtime.worktrees.managed_roots()
    ):
        protected.append(data)
    return tuple(item.resolve() for item in protected)


def _resolve_in_workspace(workspace: Workspace, path: str, private: tuple[Path, ...]) -> Path:
    try:
        target = workspace.resolve(path)
        parts = target.relative_to(workspace.root).parts
    except (ExecError, OSError, RuntimeError, ValueError) as exc:
        raise HTTPException(status_code=400, detail="文件路径无效或超出工作区") from exc
    if any(
        part.casefold() in {".ua", ".git", ".env"} or part.casefold().startswith(".env.")
        for part in parts
    ) or any(target.is_relative_to(item) for item in private):
        raise HTTPException(403, detail="运行数据、配置或附件不能通过项目文件接口访问")
    return target


def resource_root_allowed(runtime: Runtime, root: Path, session_id: str | None) -> bool:
    """任务与会话文件共用真实根及工作树归属规则；不切换当前执行目录。"""
    try:
        if not root.is_absolute() or not runtime.workspace_accessible(root):
            return False
        route = runtime.worktrees.git_route(root) if runtime.worktrees is not None else None
        return route is None or route[0] == session_id
    except (OSError, ValueError, RuntimeError):
        return False


def bound_workspace_root(runtime: Runtime, log: Any) -> Path:
    """会话文件与附件使用已登记的真实目录，隐藏候选不会撤销已有绑定。"""
    if not getattr(log.meta, "cwd", None) and not getattr(log.meta, "personal", False):
        raise HTTPException(403, detail="会话工作区未确认，请先挂载")
    root = session_workspace(log, runtime)
    if root is None or not resource_root_allowed(runtime, root, log.meta.session_id):
        raise HTTPException(403, detail="会话工作区已失效或不属于当前会话，请检查挂载")
    return root


def _view_workspace(runtime: Runtime, root: str | None) -> Workspace:
    """只读视图的工作区根：传 root 时必须在允许列表内，绝不借查看文件读越权目录。"""
    candidate = Path(root).expanduser().resolve() if root else runtime.execution.workspace.root
    allowed = {Path(item["path"]).resolve() for item in runtime.workspace_options()}
    personal = getattr(runtime, "personal_workspace", None)
    if personal is not None:
        allowed.add(Path(personal).resolve())
    worktrees = getattr(runtime, "worktrees", None)
    if worktrees is not None:
        allowed |= worktrees.managed_roots()
    if candidate not in allowed or not runtime.workspace_accessible(candidate):
        raise HTTPException(status_code=400, detail="workspace root not allowed")
    # 快照而非可切换的全局对象；读文件跨 await 时不得跟着别的会话换根。
    return Workspace(candidate)


def _require_loopback_client(request: Request) -> None:
    """可信目标/确认接口只接受本机回环请求。

    明确边界：这只是降低"服务意外暴露到外部网络"的风险，**不等于身份鉴权**——
    本机上的任何程序/用户只要能访问该端口，仍可调用这些接口。
    """
    require_loopback(request, what="该接口")


def _set_admin_cookie(response: Response, token: str, request: Request) -> None:
    """只在可信初始化入口下发独立设备 cookie，不传控制令牌。

    HttpOnly + SameSite=strict 保持不变；Secure 只在 https 请求下设置——本机 http
    部署若加 Secure，浏览器不会存，前端管理请求会全部 403。
    """
    response.headers["Cache-Control"] = "no-store"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.set_cookie(
        ADMIN_COOKIE_NAME,
        token,
        max_age=30 * 24 * 60 * 60,
        httponly=True,
        samesite="strict",
        path="/",
        secure=(request.url.scheme == "https"),
    )


def _require_trusted_origin(request: Request) -> None:
    """状态修改端点的 CSRF 守卫：带浏览器来源头时必须是回环来源；无来源头放行。

    服务只绑定回环地址，CLI/脚本/TestClient 不发送 Origin/Referer，因此"无头放行"
    不会打断既有合法路径；跨站表单/fetch 带来的 `Origin: https://evil` 会被挡住。
    这是 D3/D9 的取舍端点：直接要求 admin 会让现有浏览器前端与回环脚本拿到 403，
    故这里用来源头校验替代；审批 / llm-trace 等真正敏感面仍走 `_require_admin`。
    """
    raw = request.headers.get("origin") or request.headers.get("referer")
    if not raw:
        return
    try:
        host = urlparse(raw).hostname or ""
    except ValueError:
        host = ""
    if not is_loopback_host(host):
        raise HTTPException(
            status_code=403,
            detail={
                "code": "UNTRUSTED_ORIGIN",
                "message": "状态修改请求必须来自本机回环来源（Origin/Referer）",
            },
        )


def _workspace_occupants(state: Any) -> list[dict[str, str]]:
    """返回阻止工作区切换的在途占用者（会话/任务）；空列表表示空闲。

    只认"正在跑"的信号：交互 turn、锁持有、运行中的常驻 Agent、后台驱动在途项。
    空闲常驻 Agent 不算占用——它们会在 `switch_workspace` 后的 `_drop_idle_residents`
    里被丢弃并按新装配重建。
    """
    occupants: list[dict[str, str]] = []
    seen: set[str] = set()

    def add(sid: str, reason: str) -> None:
        if sid not in seen:
            seen.add(sid)
            occupants.append({"session_id": sid, "reason": reason})

    for sid in sorted(getattr(state, "interactive_sessions", ()) or ()):
        add(sid, "interactive-turn")
    for sid in sorted(getattr(state, "stale", ()) or ()):
        add(sid, "pending-turn")
    for sid in sorted(getattr(state, "runners", {}) or {}):
        add(sid, "active-agent")
    for sid, cached in (getattr(state, "residents", {}) or {}).items():
        try:
            if cached[1].status is AgentStatus.RUNNING:
                add(sid, "running-resident")
        except Exception:  # pragma: no cover - 缓存结构异常按占用处理，保守拒绝
            add(sid, "resident-unknown")
    runtime = getattr(state, "runtime", None)
    lock_maps = [getattr(state, "locks", {}) or {}]
    if runtime is not None:
        lock_maps.append(getattr(runtime, "session_locks", {}) or {})
        subagent_runs = getattr(runtime, "subagent_runs", None)
        if subagent_runs is not None:
            for run in subagent_runs.list_runs():
                if not run.state.terminal:
                    add(run.child_session or run.run_id, "subagent-run")
    for lock_map in lock_maps:
        for sid, lock in lock_map.items():
            try:
                if lock.locked():
                    add(sid, "session-lock")
            except Exception:  # pragma: no cover
                pass
    driver = getattr(state, "driver", None)
    if driver is not None:
        for sid in getattr(driver, "inflight", ()) or ():
            add(str(sid), "background-task")
    return occupants


# create_app 从本模块导入该别名；实现已统一到 common.py。
_session_workspace = session_workspace


async def _tool_state_view(rt: Runtime, session_id: str | None) -> list[dict[str, Any]]:
    """`/tools` 的六态投影：全部来自注册表 / MCP server / llm_trace / 会话事件。

    不新增模型请求；trace 未开启或没有会话范围时，declared/invoked 如实给
    registry 投影或 unknown，不按 danger/source 猜。
    """
    definitions: dict[str, Any] = {}
    for definition in rt.tools.catalog():
        definitions.setdefault(sanitize_tool_name(definition.name), definition)
    # worlds/MCP 的 definitions 是"留一份引用"供运行时开关用的快照：禁用只改
    # registered 集合（unregister），快照仍在。投影必须跳过已禁用的来源，否则
    # /tools 会把用户已关掉的工具重新报成"已声明"。
    for group in rt.worlds.values():
        if not getattr(group, "enabled", True):
            continue
        for definition in getattr(group, "definitions", ()) or ():
            definitions.setdefault(sanitize_tool_name(definition.name), definition)
    for record in getattr(rt, "_mcp_records", {}).values():
        if not getattr(record, "enabled", True):
            continue
        for definition in getattr(record, "definitions", ()) or ():
            definitions.setdefault(sanitize_tool_name(definition.name), definition)

    registered = set(rt.tools.names)
    mcp_names: set[str] = set()
    mcp_states: dict[str, str] = {}
    for record in getattr(rt, "_mcp_records", {}).values():
        client = getattr(record, "client", None)
        state = str(client.state()) if client is not None else "stopped"
        for group_name, group in rt.worlds.items():
            if group_name == getattr(record, "world_name", None):
                for name in group.tool_names():
                    mcp_names.add(name)
                    mcp_states[name] = state
        for definition in getattr(record, "definitions", ()) or ():
            name = sanitize_tool_name(definition.name)
            mcp_names.add(name)
            mcp_states[name] = state

    declared: dict[str, int] = {}
    trace = getattr(rt, "llm_trace_store", None)
    records_fn = getattr(trace, "_records", None)
    if callable(records_fn):
        for row in records_fn()[-200:]:
            if session_id and row.get("session_id") != session_id:
                continue
            for tool in (row.get("request") or {}).get("tools") or ():
                if not isinstance(tool, dict):
                    continue
                raw_name = (tool.get("function") or {}).get("name") or tool.get("name")
                if raw_name:
                    key = sanitize_tool_name(str(raw_name))
                    declared[key] = declared.get(key, 0) + 1

    calls: dict[str, int] = {}
    results: dict[str, int] = {}
    if session_id:
        try:
            log = await rt.open_session(session_id)
        except (FileNotFoundError, SessionError) as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        for event in log.events:
            if event.type not in (SessionEventType.TOOL_CALL, SessionEventType.TOOL_RESULT):
                continue
            data = event.data or {}
            raw_name = data.get("name")
            message_data = data.get("message")
            if not raw_name and isinstance(message_data, dict):
                raw_name = message_data.get("name")
            if not raw_name:
                continue
            key = sanitize_tool_name(str(raw_name))
            if event.type == SessionEventType.TOOL_CALL:
                calls[key] = calls.get(key, 0) + 1
            else:
                results[key] = results.get(key, 0) + 1

    rows: list[dict[str, Any]] = []
    for name in sorted(definitions):
        definition = definitions[name]
        is_external = bool(getattr(definition, "requires_external_authorization", False)) or str(
            getattr(definition, "source", "") or ""
        ).lower().startswith(("mcp", "connector"))
        in_registry = name in registered
        allowed = in_registry and (not is_external or rt.external_tools_enabled)
        if name in mcp_names:
            record = next(
                (
                    r
                    for r in getattr(rt, "_mcp_records", {}).values()
                    if name
                    in {sanitize_tool_name(d.name) for d in getattr(r, "definitions", ()) or ()}
                ),
                None,
            )
            allowed = in_registry and bool(record is not None and getattr(record, "enabled", False))
        rows.append(
            {
                "name": name,
                "danger": str(getattr(definition, "danger", "read")),
                "description": str(getattr(definition, "description", "") or ""),
                "source": str(getattr(definition, "source", "unknown") or "unknown"),
                "installed": True,
                "allowed": bool(allowed),
                "started": mcp_states.get(name, "n/a") if name in mcp_names else "n/a",
                "discoverable": in_registry,
                "declared": declared.get(name, 0) if declared else in_registry,
                "invoked": (
                    f"{calls.get(name, 0)}/{results.get(name, 0)}" if session_id else "unknown"
                ),
            }
        )
    return rows


async def _open(runtime: Runtime, session_id: str, *, recover: bool = False) -> Any:
    """打开会话。`recover=True` 表示调用方**即将独占写入**，允许顺手修半开现场。

    默认 `False` 是刻意的：这个函数被 `GET /sessions/{id}`、改名、用量统计之类的
    只读路径共用。让"看一眼"默认带上写副作用，是最容易被后来者踩中的一类坑。
    """
    try:
        if recover:
            return await runtime.resume_session(session_id)
        return await runtime.open_session(session_id)
    except (FileNotFoundError, SessionError) as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


async def _run_command(log: Any, command: commands.Command, *, bus: Any = None) -> dict[str, Any]:
    """执行一条斜杠命令：落盘 → （可选）广播 → 返回给调用方的结果。

    用户的输入仍然作为 `user_message` 落盘（他确实打了这句话），
    而命令的**输出**不落盘、只广播：它不是模型说的话，进对话历史会污染上下文，
    也会让下一轮的多模态消息里出现一条"凭空出现的助手发言"。

    `turn` 用"最后一条 turn"而不是新开一个：命令不属于任何 turn，硬造一个
    会让日志里出现有 `turn/end` 却没有 `turn/start` 的残轮。
    """
    current = fold_goal(log.events)
    result = commands.run(command, current)
    log.user_message(command.text)
    if result.operation is not None and current is not None:
        # G-01 / F-03：Goal 写入只走 `SessionGoalService.apply`（状态机 + 修订号 CAS），
        # 不再直接落 `goal/change`。用户亲手打的斜杠命令按可信入口 `author=USER` 落盘；
        # clear 时服务写的是墓碑快照（被清掉的那一个），与既有事件载荷一致。
        SessionGoalService(log).apply(
            GoalAction(result.operation),
            revision=current.revision,
            author=GoalOrigin.USER,
            turn=log.last_turn(),
            step=0,
        )
    await log.flush(durable=True)
    if bus is not None:
        await bus.emit(EVENT_NOTICE, NoticeRaised(text=result.text, source="command"))
    return {
        "command": command.text,
        "text": result.text,
        "operation": result.operation,
        "goal": result.goal.model_dump(mode="json") if result.goal is not None else None,
    }
