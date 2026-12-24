"""`orchestration_*`：多智能体编排面（P1-C2，复用任务 DAG + 子代理派发 + 文件所有权隔离）。

四个工具组成一个编排面，不新增第二套调度器 / 锁 / 存储 / 审批通道（DEC-016）：

- `orchestration_plan`：提交编排计划（**R4 强制审批**）。批准后把批次写成当前会话的
  统一任务 DAG 计划，并持久化编排记录（`data_dir/orchestrations/<orch_id>.json`）；
  `auto_run=True` 时立即在后台启动波次驱动；
- `orchestration_status`：查询编排状态（批次状态 / 尝试次数 / 子会话 id / 报告摘要）；
- `orchestration_control`：`start` / `pause` / `resume` / `stop` / `retry`；未支持动作
  （`skip` / `update_batch` / `answer` / `resolve_arbitration`）明确返回「MVP 未支持」；
- `orchestration_report`：**供编排批次的子代理会话调用**：上报完成/阻塞、改动文件与说明；
  越界文件记入 `out_of_owns`，不计为成功。

安全口径：
- `orchestration_plan` 静态 `danger=DESTRUCTIVE`（R4 逐次确认、不记忆）；handler 能运行
  即代表审批已过（与 `submit_plan` 同一先例），handler 内不再、也不能自判「是否已批准」；
- `orchestration_control` 基础 `WRITE` + `danger_when`：`start` / `retry` / `resume` 会启动
  子代理派发与写工作区，抬到 `EXEC`；`pause` / `stop` 与未支持动作保持 `WRITE`；
- `plan` / `status` / `control` 子代理禁用（`is_subagent` → `TOOL_BLOCKED`）；`report`
  允许子代理调用（它本来就是给批次子会话用的），主会话调用由服务以 `denied` 拒绝；
- 服务缺失 / 不满足 Protocol → `TOOL_BLOCKED`；
- 服务失败码 → 工具错误码固定映射：`conflict`/未知 → `TOOL_FAILED`、`not_found` →
  `TOOL_NOT_FOUND`、`denied` → `TOOL_DENIED`、`blocked` → `TOOL_BLOCKED`、`invalid` /
  `unsupported` → `TOOL_INVALID_ARGUMENTS`。

本模块只依赖 tool/kernel/security/model 与 pydantic：服务实现经 `ctx.services["orchestrations"]`
注入（bootstrap 装配 `OrchestrationService`），子代理通道经 `ctx.services["subagent"]` 取，
工具本身不 import 运行时（`OrchestrationServiceLike` 是本地结构 Protocol）。
"""

from __future__ import annotations

import json
import re
from typing import Any, Literal, Protocol, cast, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field, model_validator

from universal_agent.kernel.errors import ErrorCode
from universal_agent.model.types import JsonValue
from universal_agent.security.permission import DangerLevel
from universal_agent.tool.types import (
    ToolContext,
    ToolDefinition,
    ToolOutcome,
)

_SUBAGENT_BLOCKED = "子代理不能创建或控制编排，请在父会话操作"
_NO_SERVICE_BLOCKED = "编排服务没有装配（当前运行不支持 orchestration_*）"

# 批次 id：自动补 b1..bN；显式给出（含自动补后）必须是 1..32 位字母/数字/下划线/连字符。
_BATCH_ID_PATTERN = re.compile(r"^[A-Za-z0-9_-]{1,32}$")
_OWN_PATTERN_MAX = 200
_BATCHES_MAX = 12
# 工具回给模型的文本（可读文案 + JSON）总上限，避免长计划把上下文撑爆。
_CONTENT_MAX_CHARS = 8_000

# 服务失败码 → 工具错误码闭集。`conflict`（状态冲突，例如已有进行中的编排）归 TOOL_FAILED：
# 它不是权限拒绝，而是当前状态不可执行；未知码同样收敛到 TOOL_FAILED，不猜权限语义。
_FAILURE_CODE_MAP: dict[str, ErrorCode] = {
    "conflict": ErrorCode.TOOL_FAILED,
    "not_found": ErrorCode.TOOL_NOT_FOUND,
    "denied": ErrorCode.TOOL_DENIED,
    "blocked": ErrorCode.TOOL_BLOCKED,
    "invalid": ErrorCode.TOOL_INVALID_ARGUMENTS,
    "unsupported": ErrorCode.TOOL_INVALID_ARGUMENTS,
    str(ErrorCode.TOOL_NOT_FOUND): ErrorCode.TOOL_NOT_FOUND,
    str(ErrorCode.TOOL_DENIED): ErrorCode.TOOL_DENIED,
    str(ErrorCode.TOOL_BLOCKED): ErrorCode.TOOL_BLOCKED,
    str(ErrorCode.TOOL_INVALID_ARGUMENTS): ErrorCode.TOOL_INVALID_ARGUMENTS,
    str(ErrorCode.TOOL_FAILED): ErrorCode.TOOL_FAILED,
}


@runtime_checkable
class OrchestrationServiceLike(Protocol):
    """编排服务的最小形状（bootstrap 的 `OrchestrationService` 实现）。

    约定：方法返回普通 dict；`{"ok": True, ...}` 成功，
    `{"ok": False, "code": "...", "error": "..."}` 失败，`code` 取
    `conflict` / `not_found` / `denied` / `blocked` / `invalid` / `unsupported` / `failed`。
    """

    async def plan(
        self,
        *,
        session_id: str,
        workspace: str,
        title: str,
        goal: str,
        batches: list[dict[str, Any]],
        policy: dict[str, Any],
        spawner: Any | None,
    ) -> dict[str, Any]: ...

    def status(self, *, session_id: str, orchestration_id: str = "") -> dict[str, Any]: ...

    async def control(
        self,
        *,
        session_id: str,
        action: str,
        orchestration_id: str = "",
        batch_id: str = "",
        reason: str = "",
        spawner: Any | None,
    ) -> dict[str, Any]: ...

    async def report(
        self,
        *,
        session_id: str,
        batch_id: str,
        status: str,
        changed_files: list[str],
        notes: str,
        blocking_issue: str,
    ) -> dict[str, Any]: ...


def _normalize_pattern(pattern: str) -> str:
    """owns 模式规范化（与装配层 `normalize_rel` 同一口径：反斜杠→'/'、去 './'、去首尾空白）。"""
    text = pattern.strip().replace("\\", "/")
    while text.startswith("./"):
        text = text[2:]
    return text


def _check_own_pattern(batch_id: str, pattern: str) -> None:
    text = pattern.strip()
    if not text or len(text) > _OWN_PATTERN_MAX:
        raise ValueError(f"批次 {batch_id} 的 owns 元素必须为 1..{_OWN_PATTERN_MAX} 个字符")
    if ".." in text:
        raise ValueError(f"批次 {batch_id} 的 owns 元素不能包含 '..'：{pattern!r}")
    normalized = _normalize_pattern(text)
    if normalized.startswith("/") or (len(normalized) > 1 and normalized[1] == ":"):
        raise ValueError(f"批次 {batch_id} 的 owns 元素必须是相对工作区的路径模式：{pattern!r}")


def _literal_prefix(pattern: str) -> tuple[str, bool]:
    """返回 (首个通配符之前的字面前缀, 是否含通配符)。"""
    for index, char in enumerate(pattern):
        if char in "*?[":
            return pattern[:index], True
    return pattern, False


def _owns_patterns_overlap(left: str, right: str) -> bool:
    """两个 owns glob 是否可能匹配同一路径（保守判断：证据不足时按重叠处理）。"""
    a = _normalize_pattern(left)
    b = _normalize_pattern(right)
    if not a or not b:
        return False
    if a == b:
        return True
    if a.endswith("/"):
        a = a + "**"
    if b.endswith("/"):
        b = b + "**"
    pa, wa = _literal_prefix(a)
    pb, wb = _literal_prefix(b)
    if pa == pb:
        return True
    if pb.startswith(pa) and (pa.endswith("/") or wa):
        return True
    if pa.startswith(pb) and (pb.endswith("/") or wb):
        return True
    return False


def _owns_overlap(left: list[str], right: list[str]) -> bool:
    return any(_owns_patterns_overlap(a, b) for a in left for b in right)


def _check_ownership_conflicts(batches: list[BatchSpec]) -> None:
    """owns 有交叉的两批次必须存在（传递）依赖关系，否则并发写同一文件无法归因。"""
    deps: dict[str, list[str]] = {batch.id: list(batch.depends_on) for batch in batches}

    def reachable(start: str) -> set[str]:
        seen: set[str] = set()
        frontier = list(deps.get(start, ()))
        while frontier:
            current = frontier.pop()
            if current in seen:
                continue
            seen.add(current)
            frontier.extend(deps.get(current, ()))
        return seen

    closures = {batch.id: reachable(batch.id) for batch in batches}
    for index, left in enumerate(batches):
        for right in batches[index + 1 :]:
            if not _owns_overlap(left.owns, right.owns):
                continue
            if right.id in closures[left.id] or left.id in closures[right.id]:
                continue
            raise ValueError(
                f"批次 {left.id} 与 {right.id} 的 owns 有交叉，但两者之间没有（传递）依赖关系；"
                "请用 depends_on 明确先后顺序，避免并发写同一文件"
            )


def _check_cycles(batches: list[BatchSpec]) -> None:
    deps: dict[str, list[str]] = {batch.id: list(batch.depends_on) for batch in batches}
    state: dict[str, int] = {}
    stack: list[str] = []

    def visit(node: str) -> None:
        current = state.get(node, 0)
        if current == 1:
            cycle = " -> ".join([*stack[stack.index(node) :], node])
            raise ValueError(f"批次依赖成环：{cycle}")
        if current == 2:
            return
        state[node] = 1
        stack.append(node)
        for dep in deps.get(node, ()):
            visit(dep)
        stack.pop()
        state[node] = 2

    for batch in batches:
        visit(batch.id)


class BatchSpec(BaseModel):
    """一个编排批次：交给一个子代理会话的任务说明 + 它可写的路径范围。"""

    model_config = ConfigDict(extra="forbid")

    id: str = Field(
        default="",
        max_length=32,
        description=(
            "批次 id（可省略，按位置自动补 b1..bN；显式给出时 1..32 位字母/数字/下划线/连字符）"
        ),
    )
    title: str = Field(min_length=1, max_length=120, description="批次标题（一句话说明要做什么）")
    spec: str = Field(
        min_length=1,
        max_length=4000,
        description="交给该批次子代理的任务说明（子代理看不到主对话，必须自包含）",
    )
    owns: list[str] = Field(
        default_factory=list,
        description=(
            "本批次可写的相对工作区 posix glob（如 src/a/**）；执行层强制隔离，只能写匹配路径。"
            "留空表示只读批次（子代理只有只读权限）"
        ),
    )
    depends_on: list[str] = Field(
        default_factory=list,
        description="前置批次 id 列表（必须引用同一计划内的批次；有依赖即按 DAG 分波派发）",
    )

    @model_validator(mode="after")
    def _check_id_pattern(self) -> BatchSpec:
        if self.id and _BATCH_ID_PATTERN.fullmatch(self.id) is None:
            raise ValueError("批次 id 只能由字母、数字、下划线、连字符组成（1..32 位）")
        return self


class OrchestrationPolicy(BaseModel):
    """编排驱动策略：并发上限 / 单批次最大尝试次数 / 创建后是否自动启动。"""

    model_config = ConfigDict(extra="forbid")

    max_parallel: int = Field(
        default=2, ge=1, le=4, description="同时派发的批次数上限（1..4，默认 2）"
    )
    max_attempts: int = Field(
        default=2,
        ge=1,
        le=2,
        description="单批次最大尝试次数（1..2，默认 2；失败未达上限自动重试）",
    )
    auto_run: bool = Field(
        default=False,
        description="为真时创建后立即在后台启动波次派发；默认 false（需 control start）",
    )


class OrchestrationPlanArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str = Field(min_length=1, max_length=120, description="编排标题")
    goal: str = Field(min_length=1, max_length=2000, description="编排目标（总任务说明与验收口径）")
    batches: list[BatchSpec] = Field(
        min_length=1, max_length=_BATCHES_MAX, description="批次列表（1–12 个，构成依赖图）"
    )
    policy: OrchestrationPolicy = Field(default_factory=OrchestrationPolicy, description="驱动策略")

    @model_validator(mode="after")
    def _resolve_batches(self) -> OrchestrationPlanArgs:
        # 省略 id 时按位置补 b1..bN；补完后再校验唯一性、未知依赖、自依赖、环、owns 合法性与冲突。
        resolved: list[BatchSpec] = []
        for index, batch in enumerate(self.batches, start=1):
            resolved.append(batch.model_copy(update={"id": f"b{index}"}) if not batch.id else batch)
        ids = [batch.id for batch in resolved]
        duplicates = sorted({batch_id for batch_id in ids if ids.count(batch_id) > 1})
        if duplicates:
            raise ValueError(f"批次 id 不能重复：{', '.join(duplicates)}")
        known = set(ids)
        for batch in resolved:
            if batch.id in batch.depends_on:
                raise ValueError(f"批次 {batch.id} 不能依赖自身")
            unknown = [dep for dep in batch.depends_on if dep not in known]
            if unknown:
                raise ValueError(
                    f"批次 {batch.id} 的 depends_on 引用了不存在的批次：{', '.join(unknown)}"
                )
            for pattern in batch.owns:
                _check_own_pattern(batch.id, pattern)
        _check_cycles(resolved)
        _check_ownership_conflicts(resolved)
        self.batches = resolved
        return self


class OrchestrationStatusArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    orchestration_id: str = Field(
        default="", max_length=40, description="编排 id（形如 orch_xxxxxxxx）；留空取本会话最近一条"
    )


class OrchestrationControlArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: Literal[
        "start",
        "pause",
        "resume",
        "stop",
        "retry",
        "skip",
        "update_batch",
        "answer",
        "resolve_arbitration",
    ] = Field(
        description=(
            "操作：start 启动波次派发；pause 暂停（在跑批次收尾后不再派新批次）；resume 恢复；"
            "stop 停止并取消编排任务；retry 重置指定失败批次并重新派发（需 batch_id）。"
            "skip / update_batch / answer / resolve_arbitration 为 MVP 未支持动作"
        )
    )
    orchestration_id: str = Field(
        default="", max_length=40, description="编排 id；留空取本会话最近一条"
    )
    batch_id: str = Field(default="", max_length=32, description="批次 id（retry 必填）")
    reason: str = Field(default="", max_length=200, description="操作原因（stop/retry 可填）")

    @model_validator(mode="after")
    def _check_retry_batch(self) -> OrchestrationControlArgs:
        if self.action == "retry" and not self.batch_id.strip():
            raise ValueError("action=retry 必须提供 batch_id（要重试的批次 id）")
        return self


class OrchestrationReportArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    batch_id: str = Field(min_length=1, max_length=32, description="你负责的批次 id")
    status: Literal["done", "blocked"] = Field(
        default="done", description="上报状态：done 完成 / blocked 被阻塞"
    )
    changed_files: list[str] = Field(
        default_factory=list,
        description="本批次实际改动的文件（相对工作区路径；会与 owns 比对，越界记入 out_of_owns）",
    )
    notes: str = Field(default="", max_length=2000, description="结论 / 说明（给主会话看的摘要）")
    blocking_issue: str = Field(
        default="", max_length=1000, description="阻塞原因（status=blocked 时填写）"
    )


def _control_danger(arguments: dict[str, JsonValue]) -> DangerLevel:
    """按 action 细化危险等级：start/retry/resume 会派发子代理写工作区 → EXEC；其余 WRITE。"""
    action = arguments.get("action")
    if action in ("start", "retry", "resume"):
        return DangerLevel.EXEC
    return DangerLevel.WRITE


def _blocked(content: str) -> ToolOutcome:
    return ToolOutcome(content=content, is_error=True, code=str(ErrorCode.TOOL_BLOCKED))


def _payload_of(value: object) -> dict[str, Any] | None:
    raw: Any = value
    return raw if isinstance(raw, dict) else None


def _json_value(payload: dict[str, Any]) -> JsonValue:
    """经 JSON 往返收口为 JsonValue：保证 value 一定可序列化、与模型看到的文本同源。"""
    dumped: str = json.dumps(payload, ensure_ascii=False, default=str)
    return cast(JsonValue, json.loads(dumped))


def _render(human: str, payload: dict[str, Any]) -> str:
    """可读中文文案 + JSON（总长 ≤ `_CONTENT_MAX_CHARS`，超出截断 JSON 部分）。"""
    text = json.dumps(payload, ensure_ascii=False, default=str)
    head = human.strip()
    half = _CONTENT_MAX_CHARS // 2
    if len(head) > half:
        head = head[: half - 1] + "…"
    room = _CONTENT_MAX_CHARS - len(head) - 1
    if room < 64:
        return head[:_CONTENT_MAX_CHARS]
    if len(text) > room:
        text = text[: max(1, room - 16)] + "…（已截断）"
    return f"{head}\n{text}" if head else text


def _failure_outcome(result: dict[str, Any]) -> ToolOutcome:
    raw_code = str(result.get("code") or "")
    code = _FAILURE_CODE_MAP.get(raw_code, ErrorCode.TOOL_FAILED)
    error = str(result.get("error") or "").strip() or "编排操作失败"
    return ToolOutcome(
        content=f"编排操作失败（{raw_code or 'failed'}）：{error}",
        is_error=True,
        code=str(code),
        value={"ok": False, "code": str(code), "reason": raw_code},
    )


def _service(ctx: ToolContext) -> OrchestrationServiceLike | None:
    raw = ctx.services.get("orchestrations")
    if isinstance(raw, OrchestrationServiceLike):
        return raw
    return None


def _spawner(ctx: ToolContext) -> Any | None:
    raw = ctx.services.get("subagent")
    return raw if callable(raw) else None


def _workspace(ctx: ToolContext) -> str:
    """当前工作区根路径字符串（取不到时返回空串；服务层为空则跳过工作区绑定）。"""
    execution = ctx.services.get("execution")
    workspace = getattr(execution, "workspace", None)
    root = getattr(workspace, "root", None)
    return str(root) if root is not None else ""


def _status_text(payload: dict[str, Any]) -> str:
    lines = [
        f"编排 {payload.get('orchestration_id', '?')}「{payload.get('title', '')}」："
        f"状态 {payload.get('status', '?')} · 任务 {payload.get('task_id', '?')}"
        f"（{payload.get('task_status', '?')}）"
    ]
    batches = payload.get("batches")
    if isinstance(batches, list):
        for item in batches:
            if not isinstance(item, dict):
                continue
            line = (
                f"- 批次 {item.get('id', '?')}「{item.get('title', '')}」："
                f"{item.get('status', '?')} · 尝试 {item.get('attempts', 0)} 次"
            )
            session_id = item.get("session_id")
            if session_id:
                line += f" · 子会话 {session_id}"
            report = item.get("report")
            if isinstance(report, dict):
                line += (
                    f" · 上报 {report.get('status', '?')}"
                    f"（越界 {report.get('out_of_owns', 0)} 个文件）"
                )
            lines.append(line)
    last_error = str(payload.get("last_error") or "").strip()
    if last_error:
        lines.append(f"最近错误：{last_error}")
    return "\n".join(lines)


def _control_text(action: str, payload: dict[str, Any]) -> str:
    head = (
        f"编排 {payload.get('orchestration_id', '?')}：action={action} 已处理，"
        f"当前状态 {payload.get('status', '?')}"
    )
    if payload.get("changed") is not True:
        head += "（无变化，幂等）"
    message = str(payload.get("message") or "").strip()
    return f"{head}。{message}" if message else f"{head}。"


async def orchestration_plan(ctx: ToolContext, args: OrchestrationPlanArgs) -> ToolOutcome:
    if ctx.services.get("is_subagent"):
        return _blocked(_SUBAGENT_BLOCKED)
    service = _service(ctx)
    if service is None:
        return _blocked(_NO_SERVICE_BLOCKED)
    batches = [
        {
            "id": batch.id,
            "title": batch.title,
            "spec": batch.spec,
            "owns": list(batch.owns),
            "depends_on": list(batch.depends_on),
        }
        for batch in args.batches
    ]
    policy = {
        "max_parallel": args.policy.max_parallel,
        "max_attempts": args.policy.max_attempts,
        "auto_run": args.policy.auto_run,
    }
    try:
        # 能到 handler 就说明执行器已完成 R4 审批（静态 danger=DESTRUCTIVE → must_confirm=True、
        # 不记忆）；这里不再、也不能自己判断「是否已批准」——模型也没有任何「已批准」参数可传。
        raw: object = await service.plan(
            session_id=ctx.session_id,
            workspace=_workspace(ctx),
            title=args.title,
            goal=args.goal,
            batches=batches,
            policy=policy,
            spawner=_spawner(ctx),
        )
    except Exception as exc:  # 服务异常收敛为工具失败，不向 loop 抛
        return ToolOutcome(
            content=f"创建编排失败：{type(exc).__name__}: {exc}",
            is_error=True,
            code=str(ErrorCode.TOOL_FAILED),
        )
    payload = _payload_of(raw)
    if payload is None:
        return ToolOutcome(
            content="编排服务返回了无法识别的结果",
            is_error=True,
            code=str(ErrorCode.TOOL_FAILED),
        )
    if payload.get("ok") is not True:
        return _failure_outcome(payload)
    orch_id = str(payload.get("orchestration_id") or "?")
    task_id = str(payload.get("task_id") or "?")
    raw_batches = payload.get("batches")
    batch_ids = [str(item) for item in raw_batches] if isinstance(raw_batches, list) else []
    note = str(payload.get("note") or "").strip()
    if payload.get("started") is True:
        human = (
            f"编排已创建：orchestration_id={orch_id}，已写入任务 DAG（task_id={task_id}，"
            f"{len(batch_ids)} 个批次：{'、'.join(batch_ids)}），后台波次派发已启动；"
            "用 orchestration_status 查看进度，用 orchestration_control 暂停/停止。"
        )
    else:
        tail = f"（{note}）" if note else ""
        human = (
            f"编排已创建：orchestration_id={orch_id}，已写入任务 DAG（task_id={task_id}，"
            f"{len(batch_ids)} 个批次：{'、'.join(batch_ids)}），后台波次派发未启动{tail}；"
            '可在主会话用 orchestration_control(action="start") 启动。'
        )
    return ToolOutcome(content=_render(human, payload), value=_json_value(payload))


async def orchestration_status(ctx: ToolContext, args: OrchestrationStatusArgs) -> ToolOutcome:
    if ctx.services.get("is_subagent"):
        return _blocked(_SUBAGENT_BLOCKED)
    service = _service(ctx)
    if service is None:
        return _blocked(_NO_SERVICE_BLOCKED)
    try:
        raw: object = service.status(
            session_id=ctx.session_id, orchestration_id=args.orchestration_id.strip()
        )
    except Exception as exc:
        return ToolOutcome(
            content=f"查询编排状态失败：{type(exc).__name__}: {exc}",
            is_error=True,
            code=str(ErrorCode.TOOL_FAILED),
        )
    payload = _payload_of(raw)
    if payload is None:
        return ToolOutcome(
            content="编排服务返回了无法识别的结果",
            is_error=True,
            code=str(ErrorCode.TOOL_FAILED),
        )
    if payload.get("ok") is not True:
        return _failure_outcome(payload)
    return ToolOutcome(content=_render(_status_text(payload), payload), value=_json_value(payload))


async def orchestration_control(ctx: ToolContext, args: OrchestrationControlArgs) -> ToolOutcome:
    if ctx.services.get("is_subagent"):
        return _blocked(_SUBAGENT_BLOCKED)
    service = _service(ctx)
    if service is None:
        return _blocked(_NO_SERVICE_BLOCKED)
    try:
        raw: object = await service.control(
            session_id=ctx.session_id,
            action=args.action,
            orchestration_id=args.orchestration_id.strip(),
            batch_id=args.batch_id.strip(),
            reason=args.reason.strip(),
            spawner=_spawner(ctx),
        )
    except Exception as exc:
        return ToolOutcome(
            content=f"编排控制失败：{type(exc).__name__}: {exc}",
            is_error=True,
            code=str(ErrorCode.TOOL_FAILED),
        )
    payload = _payload_of(raw)
    if payload is None:
        return ToolOutcome(
            content="编排服务返回了无法识别的结果",
            is_error=True,
            code=str(ErrorCode.TOOL_FAILED),
        )
    if payload.get("ok") is not True:
        return _failure_outcome(payload)
    return ToolOutcome(
        content=_render(_control_text(args.action, payload), payload),
        value=_json_value(payload),
    )


async def orchestration_report(ctx: ToolContext, args: OrchestrationReportArgs) -> ToolOutcome:
    # 刻意不拦子代理：这个工具就是给编排批次的子代理会话上报用的；主会话调用由服务以
    # 「只有编排批次的子会话可以上报」拒绝（TOOL_DENIED）。
    service = _service(ctx)
    if service is None:
        return _blocked(_NO_SERVICE_BLOCKED)
    try:
        raw: object = await service.report(
            session_id=ctx.session_id,
            batch_id=args.batch_id.strip(),
            status=args.status,
            changed_files=list(args.changed_files),
            notes=args.notes,
            blocking_issue=args.blocking_issue,
        )
    except Exception as exc:
        return ToolOutcome(
            content=f"上报编排批次失败：{type(exc).__name__}: {exc}",
            is_error=True,
            code=str(ErrorCode.TOOL_FAILED),
        )
    payload = _payload_of(raw)
    if payload is None:
        return ToolOutcome(
            content="编排服务返回了无法识别的结果",
            is_error=True,
            code=str(ErrorCode.TOOL_FAILED),
        )
    if payload.get("ok") is not True:
        return _failure_outcome(payload)
    batch_id = str(payload.get("batch_id") or args.batch_id)
    status = str(payload.get("status") or args.status)
    raw_out = payload.get("out_of_owns")
    out_of_owns = [str(item) for item in raw_out] if isinstance(raw_out, list) else []
    raw_changed = payload.get("changed_files")
    changed = [str(item) for item in raw_changed] if isinstance(raw_changed, list) else []
    if out_of_owns:
        human = (
            f"已记录批次 {batch_id} 的上报（status={status}）：有 {len(out_of_owns)} 个文件"
            f"不在本批次 owns 范围内，已记录为越界（out_of_owns）：{'、'.join(out_of_owns)}；"
            "越界改动不计入本批次成功。"
        )
    else:
        human = (
            f"已记录批次 {batch_id} 的上报（status={status}）：改动 {len(changed)} 个文件，"
            "均在 owns 范围内。"
        )
    # 越界只记录不判工具失败（is_error=False），value.owned=False 明确告知模型需要修正。
    return ToolOutcome(content=_render(human, payload), value=_json_value(payload))


def build_orchestration_tools() -> list[ToolDefinition]:
    return [
        ToolDefinition(
            name="orchestration_plan",
            priority=8,
            category="orchestration",
            always_visible=False,
            description=(
                "提交多智能体编排计划（R4 强制逐次确认）：批次按 depends_on 构成 DAG，"
                "批准后写入当前会话的统一任务计划，并记录到 data_dir/orchestrations/。"
                "每项批次含 id（可省略自动补 b1..bN）、title、spec（交给该批次子代理的自包含说明）、"
                "owns（可写的相对工作区 glob；空=只读批次；有交叉的批次必须有依赖先后）、"
                "depends_on；policy 含 max_parallel(1..4)/max_attempts(1..2)/auto_run。"
                "驱动按依赖分波派发子代理，成功以系统身份推进步骤，失败自动重试；"
                "批次子代理在执行层被限制只能写 owns 匹配的文件。"
                "创建后用 orchestration_status 查进度、orchestration_control 控制。仅主会话可用。"
            ),
            args_model=OrchestrationPlanArgs,
            handler=orchestration_plan,
            # R4：批准意味着允许按依赖图派发子代理并写工作区，必须逐次确认（默认 ALLOW 也弹、
            # 不记忆）；不得降低为更低危险等级。
            danger=DangerLevel.DESTRUCTIVE,
            concurrency_safe=False,
            timeout_s=60.0,
        ),
        ToolDefinition(
            name="orchestration_status",
            priority=8,
            category="orchestration",
            always_visible=False,
            description=(
                "查询多智能体编排状态：批次步骤状态、尝试次数、子会话 id、批次上报摘要与任务状态。"
                "orchestration_id 留空取本会话最近一条编排。仅主会话可用。"
            ),
            args_model=OrchestrationStatusArgs,
            handler=orchestration_status,
            danger=DangerLevel.READ,
            concurrency_safe=True,
            timeout_s=30.0,
        ),
        ToolDefinition(
            name="orchestration_control",
            priority=8,
            category="orchestration",
            always_visible=False,
            description=(
                "控制多智能体编排：start 启动波次派发（EXEC）；pause 暂停（在跑批次收尾后不再派新批次）；"
                "resume 恢复；stop 停止并取消编排任务；retry 重置并重试某个失败批次（需 batch_id）。"
                "skip / update_batch / answer / resolve_arbitration 为 MVP 未支持动作。"
                "orchestration_id 留空取本会话最近一条。仅主会话可用。"
            ),
            args_model=OrchestrationControlArgs,
            handler=orchestration_control,
            # 基础 WRITE；start/retry/resume 会派发子代理写工作区，由 danger_when 抬到 EXEC。
            danger=DangerLevel.WRITE,
            danger_when=_control_danger,
            concurrency_safe=False,
            timeout_s=60.0,
        ),
        ToolDefinition(
            name="orchestration_report",
            priority=8,
            category="orchestration",
            always_visible=False,
            description=(
                "编排批次子代理上报（批次会话专用）：上报 batch_id、status（done/blocked）、"
                "changed_files（实际改动的相对路径，与 owns 比对，越界记入 out_of_owns）、notes、"
                "blocking_issue。只有绑定到该批次的活动子会话可以上报；越界改动不计为成功。"
            ),
            args_model=OrchestrationReportArgs,
            handler=orchestration_report,
            danger=DangerLevel.WRITE,
            concurrency_safe=False,
            timeout_s=30.0,
        ),
    ]


__all__ = [
    "BatchSpec",
    "OrchestrationControlArgs",
    "OrchestrationPlanArgs",
    "OrchestrationPolicy",
    "OrchestrationReportArgs",
    "OrchestrationServiceLike",
    "OrchestrationStatusArgs",
    "build_orchestration_tools",
]
