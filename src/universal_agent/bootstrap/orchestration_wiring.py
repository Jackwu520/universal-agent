"""多智能体编排接线：`OrchestrationService` + 文件所有权隔离（P1-C2）。

设计约束（DEC-016）：编排**复用**统一任务 DAG（`task/service.py`）、既有子代理派发
（`ctx.services["subagent"]` / `SubagentSpawner`）与执行层准入（`_finalize_admission` /
`_validity_guard`），不新增第二套调度器、锁、存储或审批通道：

- **记录**：`<data_dir>/orchestrations/<orch_id>.json`（临时文件 + `os.replace` 原子写）。
  构造时加载；缺失/损坏按无记录处理；`status == "running"` 的记录在重启后标为
  `interrupted`（`last_error="driver lost on process restart"`），保留 attempts/reports，
  可用 `orchestration_control(action="resume"|"start")` 重新驱动。
- **计划**：`plan` 校验批次图（复用 `validate_batches`）→ 创建当前会话的
  `UnifiedTask`（`category=MULTI_STEP`、`source=USER`、`actor=SYSTEM` → 直接 ACTIVE 并
  绑定主会话）→ `set_plan(mode=DAG, actor=SYSTEM)` → 落盘记录；`auto_run` 且有 spawner
  时立即后台启动驱动（`asyncio.create_task`）。
- **驱动（`_run`）**：按 `UnifiedTaskService.ready_steps` 分波，最多 `max_parallel` 个
  批次并发；每个批次经 spawner 以 `SubagentRequest(step_id=batch_id, owns=owns,
  readonly=not owns)` 派发（`start_step`/`fail_step` 由既有 spawner 完成，驱动不重复）。
  成功 → 驱动以 `TaskActor.SYSTEM` `advance_step` 置 DONE；失败 → 按 `max_attempts`
  决定 `replan` 重试（保留 DONE，重置未完成步骤为 PENDING，任务回 ACTIVE）或整体
  `failed`（任务由 spawner 置 BLOCKED）；全部 DONE → `complete(verified=False,
  actor=SYSTEM)` 并标 `completed`。**不靠 sleep 轮询**：`asyncio.wait(FIRST_COMPLETED)`
  等子批次、`asyncio.Event` 等恢复；`pause`/`resume` 只用进程内标志 + 事件（不调
  `tasks.pause`，避免误伤子任务）；`stop` 取消驱动并 `tasks.cancel`。
- **文件所有权（执行层强制）**：批次子会话的 owns 在 `_make_spawner.spawn` 登记到
  `Runtime._batch_owns[child_session]`；`_validity_guard` 拒绝该子会话除白名单
  （`write_file` / `edit_file` / `propose_patch` / 只做上报记录的 `orchestration_report`）
  外的全部非 READ 工具；`_finalize_admission` 的 `pre_check` 对写文件工具按
  `ownership_block` 做路径校验（越出工作区或不在 owns 内一律 DENY，且不消耗授权额度）。
  本模块只提供纯函数与编排服务，不 import `tool/executor.py` / `security/` 实现。
"""

from __future__ import annotations

import asyncio
import contextlib
import fnmatch
import json
import logging
import os
import re
import secrets
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from universal_agent.kernel.clock import Clock
from universal_agent.kernel.task import (
    PlanMode,
    PlanStep,
    PlanStepStatus,
    TaskActor,
    TaskCategory,
    TaskSource,
    TaskVerification,
)
from universal_agent.subagent.tools import (
    SubagentRequest,
    SubagentResult,
    SubagentSpawner,
)
from universal_agent.task.service import TaskManagementError, UnifiedTaskService

_LOGGER = logging.getLogger(__name__)

# 记录目录（相对 data_dir）与 id 形状（同时用作落盘文件名校验，杜绝路径穿越）。
ORCHESTRATIONS_DIRNAME = "orchestrations"
_ORCH_ID_PATTERN = re.compile(r"^orch_[A-Za-z0-9]+$")
_BATCH_ID_PATTERN = re.compile(r"^[A-Za-z0-9_-]{1,32}$")

# 批次与 owns 规模上限（与工具层参数模型同口径；服务层兜底校验）。
MAX_BATCHES = 12
OWN_PATTERN_MAX = 200

# 活跃（非终态）编排状态：同会话同时只允许一条。
ACTIVE_STATUSES: frozenset[str] = frozenset({"idle", "running", "paused"})
# 控制动作：MVP 支持闭集；其余动作（skip/update_batch/answer/resolve_arbitration）明确报 unsupported。
SUPPORTED_ACTIONS: frozenset[str] = frozenset({"start", "pause", "resume", "stop", "retry"})

# 写文件类工具：只有它们走参数级路径所有权校验（`ownership_block`）；其余非 READ 工具
# 由 `_validity_guard` 白名单直接拒绝。
WRITE_PATH_TOOLS: frozenset[str] = frozenset({"write_file", "edit_file", "propose_patch"})

# stop / shutdown 的等待上限：不能让取消收尾把控制面或 Runtime.close 挂住。
STOP_DRAIN_TIMEOUT_S = 3.0
SHUTDOWN_TIMEOUT_S = 3.0

# report 摘要截断长度（status 视图里的 report 摘要 ≤ 300 字）。
_REPORT_SUMMARY_CHARS = 300


def _fail(code: str, error: str) -> dict[str, Any]:
    return {"ok": False, "code": code, "error": error}


def _ok(orch_id: str, status: str) -> dict[str, Any]:
    return {"ok": True, "orchestration_id": orch_id, "status": status}


def _now(clock: Clock | Callable[[], datetime]) -> datetime:
    """从注入的时钟取当前时间：同时接受 `Clock`（`.now()`）与 `Callable[[], datetime]`。"""
    now_attr = getattr(clock, "now", None)
    if callable(now_attr):
        value: Any = now_attr()
        if isinstance(value, datetime):
            return value
    if callable(clock):
        value = clock()
        if isinstance(value, datetime):
            return value
    return datetime.now(UTC)


# —— 文件所有权（执行层强制） ——


def normalize_rel(path: str) -> str:
    """把路径规范为相对工作区的 posix 文本：反斜杠→'/'、去首尾空白、去前导 './'。"""
    text = str(path).strip().replace("\\", "/")
    while text.startswith("./"):
        text = text[2:]
    return text


def _normalize_pattern(pattern: str) -> str:
    """owns 模式规范化：`normalize_rel` + 末尾 '/' 视为目录通配（`src/` → `src/**`）。"""
    text = normalize_rel(pattern)
    if text.endswith("/"):
        text = text + "**"
    return text


def owns_matches(owns: Sequence[str], rel: str) -> bool:
    """`rel`（相对工作区 posix 路径）是否落在 owns 任一模式内。

    匹配口径写清：每个 owns 元素是 **posix glob**，用 `fnmatch.fnmatchcase` 对
    `normalize_rel(rel)` 逐条匹配（区分大小写）。fnmatch 的 `*` 会跨越 `/`（例如
    `src/*` 也匹配 `src/a/b.py`）；需要严格单层时用 `src/*/*.py` 之类写法。以 `/` 结尾
    的模式按目录通配处理（`src/` 等价 `src/**`）。空 owns 列表不匹配任何路径。
    """
    target = normalize_rel(rel)
    if not target:
        return False
    for pattern in owns:
        normalized = _normalize_pattern(pattern)
        if normalized and fnmatch.fnmatchcase(target, normalized):
            return True
    return False


def ownership_block(
    owns: Sequence[str],
    tool: str,
    arguments: Mapping[str, Any],
    workspace_root: Path,
) -> str | None:
    """写文件工具的参数级所有权校验；返回阻塞原因（None=放行）。

    只检查写文件类工具（`write_file` / `edit_file` / `propose_patch`，参数 `path`）；
    其他工具不在此函数处理（由 `_validity_guard` 白名单拒绝）。fail-closed：
    - 缺少可校验的 `path`（缺失/非字符串/空白）→ 拒绝；
    - 绝对路径或 `..` 解析后越出 `workspace_root` → 拒绝「越出工作区」；
    - 解析后的相对 posix 路径不匹配 owns → 拒绝（带上 owns 列表便于模型修正）。
    """
    if tool not in WRITE_PATH_TOOLS:
        return None
    raw = arguments.get("path")
    if not isinstance(raw, str) or not raw.strip():
        return (
            f"文件所有权隔离：{tool} 缺少可校验的路径参数（path），"
            "无法确认是否在 owns 范围内，已拒绝"
        )
    root = Path(workspace_root).resolve()
    text = raw.strip()
    candidate = Path(text)
    if not candidate.is_absolute():
        candidate = root / text
    try:
        resolved = candidate.resolve()
    except (OSError, ValueError):
        return f"文件所有权隔离：无法解析路径 {raw!r}，已拒绝"
    try:
        relative = resolved.relative_to(root)
    except ValueError:
        return f"文件所有权隔离：路径 {raw} 越出工作区，禁止写入"
    rel = relative.as_posix()
    if not owns_matches(owns, rel):
        shown = "、".join(str(item) for item in owns) or "（空）"
        return f"文件所有权隔离：路径 {rel} 不在本批次 owns 范围（{shown}）内，禁止写入"
    return None


# —— 批次图校验（纯函数） ——


def _literal_prefix(pattern: str) -> tuple[str, bool]:
    for index, char in enumerate(pattern):
        if char in "*?[":
            return pattern[:index], True
    return pattern, False


def _patterns_overlap(left: str, right: str) -> bool:
    """两个 owns glob 是否可能匹配同一路径（保守判断：证据不足时按重叠处理）。"""
    a = _normalize_pattern(left)
    b = _normalize_pattern(right)
    if not a or not b:
        return False
    if a == b:
        return True
    pa, wa = _literal_prefix(a)
    pb, wb = _literal_prefix(b)
    if pa == pb:
        return True
    if pb.startswith(pa) and (pa.endswith("/") or wa):
        return True
    if pa.startswith(pb) and (pb.endswith("/") or wb):
        return True
    return False


def _owns_overlap(left: Sequence[str], right: Sequence[str]) -> bool:
    return any(_patterns_overlap(a, b) for a in left for b in right)


def _check_cycles(deps: Mapping[str, Sequence[str]], order: Sequence[str]) -> None:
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

    for node in order:
        visit(node)


def _normalize_own_pattern(batch_id: str, pattern: object) -> str:
    if not isinstance(pattern, str):
        raise ValueError(f"批次 {batch_id} 的 owns 元素必须是字符串")
    text = pattern.strip()
    if not text or len(text) > OWN_PATTERN_MAX:
        raise ValueError(f"批次 {batch_id} 的 owns 元素必须为 1..{OWN_PATTERN_MAX} 个字符")
    if ".." in text:
        raise ValueError(f"批次 {batch_id} 的 owns 元素不能包含 '..'：{pattern!r}")
    normalized = normalize_rel(text)
    if normalized.startswith("/") or (len(normalized) > 1 and normalized[1] == ":"):
        raise ValueError(f"批次 {batch_id} 的 owns 元素必须是相对工作区的路径模式：{pattern!r}")
    return normalized


def validate_batches(batches: object) -> list[dict[str, Any]]:
    """校验并规范化编排批次（工具层已用 pydantic 校验；这里是服务层兜底）。

    规则：1..12 个批次；`id` 省略时按位置补 `b1..bN`，给出则 `^[A-Za-z0-9_-]{1,32}$`
    且唯一；`title` 1..120 字；`spec` 1..4000 字；`owns` 元素 1..200 字、不含 `..`、
    必须是相对路径模式；`depends_on` 只能引用存在的批次、不得依赖自身、不得成环；
    `owns` 有交叉的两批次必须存在（传递）依赖先后，否则并发写同一文件无法归因。
    返回规范化后的批次 dict 列表；任何违规抛中文 `ValueError`。
    """
    if not isinstance(batches, Sequence) or isinstance(batches, (str, bytes)):
        raise ValueError("batches 必须是批次列表")
    if not batches:
        raise ValueError("batches 至少需要 1 个批次")
    if len(batches) > MAX_BATCHES:
        raise ValueError(f"batches 最多 {MAX_BATCHES} 个批次（当前 {len(batches)} 个）")
    normalized: list[dict[str, Any]] = []
    for index, raw in enumerate(batches, start=1):
        if not isinstance(raw, Mapping):
            raise ValueError(f"第 {index} 个批次必须是对象")
        raw_id = str(raw.get("id") or "").strip()
        batch_id = raw_id or f"b{index}"
        if _BATCH_ID_PATTERN.fullmatch(batch_id) is None:
            raise ValueError(
                f"批次 id {batch_id!r} 只能由字母、数字、下划线、连字符组成（1..32 位）"
            )
        title = str(raw.get("title") or "").strip()
        if not title or len(title) > 120:
            raise ValueError(f"批次 {batch_id} 的 title 必须为 1..120 个字符")
        spec = str(raw.get("spec") or "").strip()
        if not spec or len(spec) > 4000:
            raise ValueError(f"批次 {batch_id} 的 spec 必须为 1..4000 个字符")
        owns_raw = raw.get("owns", [])
        if owns_raw is None:
            owns_raw = []
        if isinstance(owns_raw, (str, bytes)) or not isinstance(owns_raw, Sequence):
            raise ValueError(f"批次 {batch_id} 的 owns 必须是字符串列表")
        owns = [_normalize_own_pattern(batch_id, item) for item in owns_raw]
        deps_raw = raw.get("depends_on", [])
        if deps_raw is None:
            deps_raw = []
        if isinstance(deps_raw, (str, bytes)) or not isinstance(deps_raw, Sequence):
            raise ValueError(f"批次 {batch_id} 的 depends_on 必须是字符串列表")
        depends_on: list[str] = []
        for dep in deps_raw:
            if not isinstance(dep, str) or not dep.strip():
                raise ValueError(f"批次 {batch_id} 的 depends_on 含非法元素：{dep!r}")
            text = dep.strip()
            if text not in depends_on:
                depends_on.append(text)
        normalized.append(
            {"id": batch_id, "title": title, "spec": spec, "owns": owns, "depends_on": depends_on}
        )
    ids = [str(item["id"]) for item in normalized]
    duplicates = sorted({batch_id for batch_id in ids if ids.count(batch_id) > 1})
    if duplicates:
        raise ValueError(f"批次 id 不能重复：{', '.join(duplicates)}")
    known = set(ids)
    deps: dict[str, list[str]] = {}
    for item in normalized:
        batch_id = str(item["id"])
        depends = [str(dep) for dep in item["depends_on"]]
        if batch_id in depends:
            raise ValueError(f"批次 {batch_id} 不能依赖自身")
        unknown = [dep for dep in depends if dep not in known]
        if unknown:
            raise ValueError(
                f"批次 {batch_id} 的 depends_on 引用了不存在的批次：{', '.join(unknown)}"
            )
        deps[batch_id] = depends
    _check_cycles(deps, ids)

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

    closures = {batch_id: reachable(batch_id) for batch_id in ids}
    for index, left in enumerate(normalized):
        for right in normalized[index + 1 :]:
            left_id = str(left["id"])
            right_id = str(right["id"])
            if not _owns_overlap(list(left["owns"]), list(right["owns"])):
                continue
            if right_id in closures[left_id] or left_id in closures[right_id]:
                continue
            raise ValueError(
                f"批次 {left_id} 与 {right_id} 的 owns 有交叉，但两者之间没有（传递）依赖关系；"
                "请用 depends_on 明确先后顺序，避免并发写同一文件"
            )
    return normalized


def _normalize_policy(policy: object) -> dict[str, Any]:
    raw: Mapping[str, Any] = policy if isinstance(policy, Mapping) else {}
    max_parallel = raw.get("max_parallel", 2)
    max_attempts = raw.get("max_attempts", 2)
    auto_run = raw.get("auto_run", False)
    if (
        isinstance(max_parallel, bool)
        or not isinstance(max_parallel, int)
        or not 1 <= max_parallel <= 4
    ):
        raise ValueError("policy.max_parallel 必须是 1..4 的整数")
    if (
        isinstance(max_attempts, bool)
        or not isinstance(max_attempts, int)
        or not 1 <= max_attempts <= 2
    ):
        raise ValueError("policy.max_attempts 必须是 1..2 的整数")
    if not isinstance(auto_run, bool):
        raise ValueError("policy.auto_run 必须是布尔值")
    return {"max_parallel": max_parallel, "max_attempts": max_attempts, "auto_run": auto_run}


class _DriverControl:
    """驱动控制块（进程内，不落盘）：暂停/停止标志 + 恢复唤醒事件。"""

    __slots__ = ("paused", "stopped", "wake")

    def __init__(self) -> None:
        self.paused = False
        self.stopped = False
        self.wake = asyncio.Event()


class OrchestrationService:
    """多智能体编排服务：计划落成任务 DAG + 记录落盘 + 波次驱动 + 上报 + 控制。

    `clock` 接受 `Clock`（`.now()`）或 `Callable[[], datetime]`；`Runtime.__init__`
    传入 `self.clock`。服务**不持久化 spawner**：spawner 只在进程内当前调用（plan/control）
    使用，重启后需由主会话经 `orchestration_control(action="start"|"resume")` 重新提供。
    """

    def __init__(
        self,
        *,
        tasks: UnifiedTaskService,
        data_dir: Path,
        clock: Clock | Callable[[], datetime],
    ) -> None:
        self._tasks = tasks
        self._root = Path(data_dir) / ORCHESTRATIONS_DIRNAME
        self._clock = clock
        self._records: dict[str, dict[str, Any]] = {}
        self._controls: dict[str, _DriverControl] = {}
        self._drivers: dict[str, asyncio.Task[None]] = {}
        self._load()

    # —— 持久化 ——

    def _now_iso(self) -> str:
        return _now(self._clock).isoformat()

    def _touch(self, record: dict[str, Any]) -> None:
        record["updated_at"] = self._now_iso()

    def _record_path(self, orch_id: str) -> Path:
        return self._root / f"{orch_id}.json"

    def _save(self, record: Mapping[str, Any]) -> None:
        """原子写：临时文件写完再 `os.replace`（损坏/半截 JSON 不会被当成合法记录）。"""
        orch_id = str(record.get("orchestration_id") or "")
        if _ORCH_ID_PATTERN.fullmatch(orch_id) is None:
            raise OSError(f"非法编排 id：{orch_id!r}")
        self._root.mkdir(parents=True, exist_ok=True)
        path = self._record_path(orch_id)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, path)

    def _save_quiet(self, record: dict[str, Any]) -> bool:
        """落盘失败不抛（驱动/控制面继续可用），但把原因写进 last_error。"""
        try:
            self._save(record)
            return True
        except OSError as exc:
            _LOGGER.warning(
                "orchestration record save failed for %s: %s",
                record.get("orchestration_id"),
                exc,
            )
            record["last_error"] = f"编排记录落盘失败：{exc}"[:2000]
            return False

    def _load(self) -> None:
        if not self._root.is_dir():
            return
        for path in sorted(self._root.glob("*.json")):
            try:
                raw: Any = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                _LOGGER.warning("orchestration record unreadable: %s", path)
                continue
            if not isinstance(raw, dict):
                continue
            orch_id = str(raw.get("orchestration_id") or path.stem)
            # 只认规范文件名（防路径穿越/手工垃圾文件）：文件名必须就是编排 id。
            if _ORCH_ID_PATTERN.fullmatch(orch_id) is None or orch_id != path.stem:
                continue
            if not isinstance(raw.get("batches"), list) or not isinstance(raw.get("policy"), dict):
                continue
            if not raw.get("task_id") or not raw.get("session_id"):
                continue
            record: dict[str, Any] = dict(raw)
            record["orchestration_id"] = orch_id
            record["status"] = str(record.get("status") or "idle")
            attempts = record.get("attempts")
            record["attempts"] = dict(attempts) if isinstance(attempts, dict) else {}
            reports = record.get("reports")
            record["reports"] = dict(reports) if isinstance(reports, dict) else {}
            record["last_error"] = str(record.get("last_error") or "")
            if record["status"] == "running":
                # 进程重启后驱动任务已不在：如实标 interrupted（可用 resume/start 重新驱动），
                # attempts/reports 原样保留，不重跑未知结局的在飞批次。
                record["status"] = "interrupted"
                record["last_error"] = "driver lost on process restart"
                record["updated_at"] = self._now_iso()
                self._save_quiet(record)
            self._records[orch_id] = record

    # —— 查询辅助 ——

    def _resolve(self, session_id: str, orchestration_id: str) -> dict[str, Any] | None:
        """按 id 解析编排记录；只返回属于 `session_id` 的记录（不泄露别的会话存在性）。"""
        oid = orchestration_id.strip()
        if oid:
            record = self._records.get(oid)
            if record is None or str(record.get("session_id")) != session_id:
                return None
            return record
        candidates = [
            record
            for record in self._records.values()
            if str(record.get("session_id")) == session_id
        ]
        if not candidates:
            return None
        return max(
            candidates,
            key=lambda rec: (
                str(rec.get("updated_at") or ""),
                str(rec.get("created_at") or ""),
                str(rec.get("orchestration_id") or ""),
            ),
        )

    def _active_for_session(self, session_id: str) -> dict[str, Any] | None:
        candidates = [
            record
            for record in self._records.values()
            if str(record.get("session_id")) == session_id
            and str(record.get("status")) in ACTIVE_STATUSES
        ]
        if not candidates:
            return None
        return max(
            candidates,
            key=lambda rec: (
                str(rec.get("updated_at") or ""),
                str(rec.get("created_at") or ""),
                str(rec.get("orchestration_id") or ""),
            ),
        )

    @staticmethod
    def _batch_by_id(record: Mapping[str, Any], batch_id: str) -> dict[str, Any] | None:
        for batch in record.get("batches") or []:
            if isinstance(batch, Mapping) and str(batch.get("id")) == batch_id:
                return dict(batch)
        return None

    def _driver_alive(self, orch_id: str) -> bool:
        task = self._drivers.get(orch_id)
        return task is not None and not task.done()

    # —— plan ——

    async def plan(
        self,
        *,
        session_id: str,
        workspace: str,
        title: str,
        goal: str,
        batches: list[dict[str, Any]],
        policy: dict[str, Any],
        spawner: SubagentSpawner | None,
    ) -> dict[str, Any]:
        active = self._active_for_session(session_id)
        if active is not None:
            return _fail(
                "conflict",
                f"当前会话已有进行中的编排 {active['orchestration_id']}"
                f"（状态 {active['status']}），请先完成或 stop 后再创建新编排",
            )
        existing = self._tasks.current_for_session(session_id)
        if existing is not None:
            return _fail(
                "conflict",
                f"当前会话已有活动任务 {existing.id}（状态 {existing.status.value}），"
                "请先完成或取消该任务后再创建编排",
            )
        try:
            normalized = validate_batches(batches)
            policy_norm = _normalize_policy(policy)
        except ValueError as exc:
            return _fail("invalid", str(exc))
        task_id = f"orch-task-{secrets.token_hex(4)}"
        orch_id = f"orch_{secrets.token_hex(4)}"
        try:
            self._tasks.create(
                task_id,
                title[:240],
                goal[:2000],
                category=TaskCategory.MULTI_STEP,
                source=TaskSource.USER,
                actor=TaskActor.SYSTEM,
                session_id=session_id,
                priority=60,
            )
        except TaskManagementError as exc:
            return _fail("failed", f"创建编排任务失败：{exc.message}")
        if workspace:
            with contextlib.suppress(TaskManagementError):
                self._tasks.bind_task_workspace(task_id, workspace)
        steps = [
            PlanStep(
                id=str(batch["id"]),
                title=str(batch["title"])[:2000],
                depends_on=tuple(str(dep) for dep in batch["depends_on"]),
            )
            for batch in normalized
        ]
        try:
            self._tasks.set_plan(
                task_id,
                steps,
                mode=PlanMode.DAG,
                actor=TaskActor.SYSTEM,
                reason="orchestration_plan",
            )
        except TaskManagementError as exc:
            with contextlib.suppress(Exception):
                self._tasks.cancel(
                    task_id, actor=TaskActor.SYSTEM, reason="orchestration plan rejected"
                )
            return _fail("invalid", f"编排计划写入任务 DAG 失败：{exc.message}")
        now = self._now_iso()
        record: dict[str, Any] = {
            "orchestration_id": orch_id,
            "task_id": task_id,
            "session_id": session_id,
            "workspace": workspace,
            "title": title[:120],
            "goal": goal[:2000],
            "batches": normalized,
            "policy": policy_norm,
            "status": "idle",
            "attempts": {},
            "reports": {},
            "created_at": now,
            "updated_at": now,
            "last_error": "",
        }
        self._records[orch_id] = record
        try:
            self._save(record)
        except OSError as exc:
            self._records.pop(orch_id, None)
            with contextlib.suppress(Exception):
                self._tasks.cancel(
                    task_id, actor=TaskActor.SYSTEM, reason="orchestration record save failed"
                )
            return _fail("failed", f"编排记录落盘失败：{exc}")
        started = False
        if policy_norm["auto_run"]:
            if spawner is not None and callable(spawner):
                started = self._start_driver(record, spawner)
                note = (
                    "auto_run=true：后台波次派发已启动"
                    if started
                    else "auto_run=true：编排驱动已在运行中"
                )
            else:
                note = (
                    "auto_run=true 但当前上下文没有可用的子代理派发通道，"
                    '记录保持 idle；可在主会话用 orchestration_control(action="start") 启动'
                )
        else:
            note = 'auto_run=false：记录保持 idle，用 orchestration_control(action="start") 启动'
        self._touch(record)
        self._save_quiet(record)
        return {
            "ok": True,
            "orchestration_id": orch_id,
            "task_id": task_id,
            "status": str(record["status"]),
            "batches": [str(batch["id"]) for batch in normalized],
            "policy": dict(policy_norm),
            "auto_run": policy_norm["auto_run"],
            "started": started,
            "note": note,
        }

    # —— status ——

    def status(self, *, session_id: str, orchestration_id: str = "") -> dict[str, Any]:
        record = self._resolve(session_id, orchestration_id)
        if record is None:
            if orchestration_id.strip():
                return _fail(
                    "not_found", f"未找到编排 {orchestration_id.strip()}（或不属于当前会话）"
                )
            return _fail("not_found", "当前会话没有编排记录")
        task = self._tasks.get(str(record["task_id"]))
        steps_by_id = {step.id: step for step in task.plan.steps} if task is not None else {}
        attempts: Mapping[str, Any] = (
            record["attempts"] if isinstance(record.get("attempts"), Mapping) else {}
        )
        reports: Mapping[str, Any] = (
            record["reports"] if isinstance(record.get("reports"), Mapping) else {}
        )
        batches_out: list[dict[str, Any]] = []
        for batch in record.get("batches") or []:
            if not isinstance(batch, Mapping):
                continue
            batch_id = str(batch.get("id") or "")
            step = steps_by_id.get(batch_id)
            raw_attempts = attempts.get(batch_id, 0)
            report = reports.get(batch_id)
            batches_out.append(
                {
                    "id": batch_id,
                    "title": str(batch.get("title") or ""),
                    "status": step.status.value if step is not None else "missing",
                    "attempts": raw_attempts if isinstance(raw_attempts, int) else 0,
                    "depends_on": [str(dep) for dep in batch.get("depends_on") or []],
                    "owns": [str(item) for item in batch.get("owns") or []],
                    "session_id": str(step.session_id or "") if step is not None else "",
                    "report": _report_summary(report),
                }
            )
        return {
            "ok": True,
            "orchestration_id": str(record["orchestration_id"]),
            "task_id": str(record["task_id"]),
            "status": str(record["status"]),
            "task_status": task.status.value if task is not None else "missing",
            "title": str(record.get("title") or ""),
            "policy": dict(record["policy"]) if isinstance(record.get("policy"), Mapping) else {},
            "batches": batches_out,
            "last_error": str(record.get("last_error") or ""),
        }

    # —— control ——

    async def control(
        self,
        *,
        session_id: str,
        action: str,
        orchestration_id: str = "",
        batch_id: str = "",
        reason: str = "",
        spawner: SubagentSpawner | None,
    ) -> dict[str, Any]:
        if action not in SUPPORTED_ACTIONS:
            return _fail(
                "unsupported",
                f"orchestration_control 暂不支持 action={action}（MVP 仅支持 start/pause/resume/stop/retry）",
            )
        record = self._resolve(session_id, orchestration_id)
        if record is None:
            if orchestration_id.strip():
                return _fail(
                    "not_found", f"未找到编排 {orchestration_id.strip()}（或不属于当前会话）"
                )
            return _fail("not_found", "当前会话没有编排记录")
        if action == "start":
            return self._control_start(record, spawner)
        if action == "pause":
            return self._control_pause(record)
        if action == "resume":
            return await self._control_resume(record, spawner)
        if action == "stop":
            return await self._control_stop(record, reason)
        return self._control_retry(record, batch_id, spawner)

    def _control_start(
        self, record: dict[str, Any], spawner: SubagentSpawner | None
    ) -> dict[str, Any]:
        orch_id = str(record["orchestration_id"])
        status = str(record["status"])
        if status == "running" and self._driver_alive(orch_id):
            return {
                **_ok(orch_id, "running"),
                "changed": False,
                "message": "编排已在运行中",
            }
        if status in ("completed", "failed", "stopped"):
            return _fail(
                "conflict",
                f"编排 {orch_id} 已处于终态 {status}，不能再次 start；"
                '失败批次可用 orchestration_control(action="retry", batch_id=...) 重试',
            )
        if status == "paused":
            return _fail(
                "conflict",
                f'编排 {orch_id} 已暂停（paused），请用 orchestration_control(action="resume") 继续',
            )
        if not callable(spawner):
            return _fail("blocked", "当前上下文没有可用的子代理派发通道，无法启动编排驱动")
        task = self._tasks.get(str(record["task_id"]))
        if task is None:
            return _fail("not_found", f"编排任务 {record['task_id']} 不存在")
        if task.status.value in ("cancelled", "archived", "completed"):
            return _fail(
                "conflict", f"编排任务 {record['task_id']} 已处于 {task.status.value}，不能启动"
            )
        stale_running = any(step.status is PlanStepStatus.RUNNING for step in task.plan.steps)
        if status == "interrupted" or stale_running:
            # 重启/中断后残留的 RUNNING 步骤没有活着的子会话：重置为 PENDING 再驱动。
            try:
                self._reset_pending(record)
            except TaskManagementError as exc:
                return _fail("conflict", f"重置中断批次失败：{exc.message}")
        record["last_error"] = ""
        if not self._start_driver(record, spawner):
            return {
                **_ok(orch_id, str(record["status"])),
                "changed": False,
                "message": "编排驱动已在运行中",
            }
        return {
            **_ok(orch_id, str(record["status"])),
            "changed": True,
            "message": "编排驱动已启动：按依赖图分波派发子代理",
        }

    def _control_pause(self, record: dict[str, Any]) -> dict[str, Any]:
        orch_id = str(record["orchestration_id"])
        status = str(record["status"])
        if status == "paused":
            control = self._controls.get(orch_id)
            if control is not None:
                control.paused = True
            return {**_ok(orch_id, "paused"), "changed": False, "message": "编排已处于暂停状态"}
        if status != "running":
            return _fail(
                "conflict", f"编排 {orch_id} 当前状态为 {status}，只有运行中的编排可以 pause"
            )
        control = self._controls.get(orch_id)
        if control is not None:
            control.paused = True
        record["status"] = "paused"
        self._touch(record)
        self._save_quiet(record)
        return {
            **_ok(orch_id, "paused"),
            "changed": True,
            "message": "编排已暂停：在跑的批次收尾后不再派发新批次（不暂停统一任务本身）",
        }

    async def _control_resume(
        self, record: dict[str, Any], spawner: SubagentSpawner | None
    ) -> dict[str, Any]:
        orch_id = str(record["orchestration_id"])
        status = str(record["status"])
        if status == "running" and self._driver_alive(orch_id):
            return {**_ok(orch_id, "running"), "changed": False, "message": "编排已在运行中"}
        if status not in ("paused", "interrupted"):
            return _fail(
                "conflict", f"编排 {orch_id} 当前状态为 {status}，只有已暂停或中断的编排可以 resume"
            )
        control = self._controls.get(orch_id)
        driver = self._drivers.get(orch_id)
        if status == "paused" and driver is not None and not driver.done() and control is not None:
            # 驱动还活着（在等 wake）：清暂停标志并唤醒，不重启驱动。
            control.paused = False
            record["status"] = "running"
            record["last_error"] = ""
            self._touch(record)
            self._save_quiet(record)
            control.wake.set()
            return {
                **_ok(orch_id, "running"),
                "changed": True,
                "message": "编排已恢复：驱动继续派发后续批次",
            }
        if not callable(spawner):
            return _fail(
                "blocked",
                "编排驱动不在运行且当前上下文没有可用的子代理派发通道，无法恢复；请在主会话执行 resume",
            )
        task = self._tasks.get(str(record["task_id"]))
        if task is None:
            return _fail("not_found", f"编排任务 {record['task_id']} 不存在")
        if task.status.value in ("cancelled", "archived", "completed"):
            return _fail(
                "conflict", f"编排任务 {record['task_id']} 已处于 {task.status.value}，不能恢复"
            )
        try:
            self._reset_pending(record)
        except TaskManagementError as exc:
            return _fail("conflict", f"重置未完成批次失败：{exc.message}")
        if control is not None:
            control.paused = False
            control.stopped = False
        record["last_error"] = ""
        if not self._start_driver(record, spawner):
            return {
                **_ok(orch_id, str(record["status"])),
                "changed": False,
                "message": "编排驱动已在运行中",
            }
        return {**_ok(orch_id, "running"), "changed": True, "message": "编排驱动已重新启动"}

    async def _control_stop(self, record: dict[str, Any], reason: str) -> dict[str, Any]:
        orch_id = str(record["orchestration_id"])
        status = str(record["status"])
        if status == "stopped":
            return {**_ok(orch_id, "stopped"), "changed": False, "message": "编排已处于停止状态"}
        if status == "completed":
            return _fail("conflict", f"编排 {orch_id} 已完成，不能 stop")
        control = self._controls.get(orch_id)
        if control is not None:
            control.stopped = True
            control.paused = False
            control.wake.set()
        driver = self._drivers.get(orch_id)
        if driver is not None and not driver.done():
            # 先置 stopped 再取消：驱动收尾时保留该状态，不会误标 interrupted。
            record["status"] = "stopped"
            self._touch(record)
            self._save_quiet(record)
            driver.cancel()
            try:
                await asyncio.wait_for(asyncio.shield(driver), timeout=STOP_DRAIN_TIMEOUT_S)
            except (TimeoutError, asyncio.CancelledError):
                pass
            except Exception:  # 收尾失败不阻塞 stop：下面的 cancel 仍会收敛任务
                _LOGGER.debug("orchestration driver drain failed for %s", orch_id, exc_info=True)
        task = self._tasks.get(str(record["task_id"]))
        if task is not None and task.status.value not in ("completed", "cancelled", "archived"):
            with contextlib.suppress(TaskManagementError):
                self._tasks.cancel(
                    task.id, actor=TaskActor.USER, reason=reason or "orchestration stopped"
                )
        record["status"] = "stopped"
        self._touch(record)
        self._save_quiet(record)
        self._controls.pop(orch_id, None)
        return {
            **_ok(orch_id, "stopped"),
            "changed": True,
            "message": f"编排已停止并取消编排任务 {record['task_id']}",
        }

    def _control_retry(
        self, record: dict[str, Any], batch_id: str, spawner: SubagentSpawner | None
    ) -> dict[str, Any]:
        orch_id = str(record["orchestration_id"])
        target = batch_id.strip()
        if not target:
            return _fail("invalid", "action=retry 必须提供 batch_id（要重试的批次 id）")
        if self._batch_by_id(record, target) is None:
            return _fail("invalid", f"编排 {orch_id} 中没有批次 {target!r}")
        if not callable(spawner):
            return _fail("blocked", "当前上下文没有可用的子代理派发通道，无法重试批次")
        if self._driver_alive(orch_id):
            return _fail(
                "conflict", f"编排 {orch_id} 的驱动仍在运行，请先 pause 或 stop 再 retry 指定批次"
            )
        task_id = str(record["task_id"])
        task = self._tasks.get(task_id)
        if task is None:
            return _fail("not_found", f"编排任务 {task_id} 不存在")
        if task.status.value in ("cancelled", "archived", "completed"):
            return _fail("conflict", f"编排任务 {task_id} 已处于 {task.status.value}，不能 retry")
        step = next((item for item in task.plan.steps if item.id == target), None)
        if step is None:
            return _fail("invalid", f"任务 {task_id} 的计划里没有批次 {target!r}")
        orch_status = str(record["status"])
        allowed = step.status is PlanStepStatus.FAILED or (
            orch_status in ("failed", "interrupted", "paused")
            and step.status is PlanStepStatus.PENDING
        )
        if not allowed:
            return _fail(
                "conflict",
                f"批次 {target} 当前步骤状态 {step.status.value}（编排 {orch_status}）；"
                "只有失败步骤，或失败/中断/暂停编排中的待执行批次可以 retry",
            )
        try:
            self._reset_pending(record, clean_ids={target})
        except TaskManagementError as exc:
            return _fail("conflict", f"重试重规划失败：{exc.message}")
        record["last_error"] = ""
        if not self._start_driver(record, spawner):
            return {
                **_ok(orch_id, str(record["status"])),
                "changed": False,
                "message": "编排驱动已在运行中",
            }
        attempts = record["attempts"] if isinstance(record.get("attempts"), Mapping) else {}
        return {
            **_ok(orch_id, "running"),
            "changed": True,
            "batch_id": target,
            "attempts": attempts.get(target, 0),
            "message": f"批次 {target} 已重置为 PENDING 并重新派发（attempts 保留为 {attempts.get(target, 0)}）",
        }

    def _reset_pending(self, record: dict[str, Any], *, clean_ids: set[str] | None = None) -> None:
        """把未完成步骤重建为 PENDING 并 `replan`（DONE 由 replan 原样保留，任务回 ACTIVE）。

        `clean_ids=None`：所有未完成步骤清空 result/failure/declared_result/session_id
        （中断恢复 / 暂停后重新驱动）；`clean_ids` 指定时只清目标批次，其余非 DONE 步骤
        统一回 PENDING（失败批次/中断批次重跑时不让未完成步骤从计划里消失）。
        """
        task_id = str(record["task_id"])
        task = self._tasks.get(task_id)
        if task is None:
            raise TaskManagementError("TASK_NOT_FOUND", f"no task named {task_id!r}")
        by_id = {step.id: step for step in task.plan.steps}
        rebuilt: list[PlanStep] = []
        for batch in record.get("batches") or []:
            if not isinstance(batch, Mapping):
                continue
            step = by_id.get(str(batch.get("id") or ""))
            if step is None or step.status is PlanStepStatus.DONE:
                continue
            clean = (
                clean_ids is None
                or step.id in clean_ids
                or step.status is not PlanStepStatus.PENDING
            )
            if clean:
                rebuilt.append(
                    step.model_copy(
                        update={
                            "status": PlanStepStatus.PENDING,
                            "result": None,
                            "failure": None,
                            "declared_result": None,
                            "session_id": None,
                            "approval_id": None,
                        }
                    )
                )
            else:
                rebuilt.append(step.model_copy(update={"status": PlanStepStatus.PENDING}))
        if not rebuilt:
            raise TaskManagementError("TASK_CONFLICT", "没有可重置的未完成批次")
        self._tasks.replan(task_id, rebuilt, mode=PlanMode.DAG)

    # —— report ——

    async def report(
        self,
        *,
        session_id: str,
        batch_id: str,
        status: str,
        changed_files: list[str],
        notes: str,
        blocking_issue: str,
    ) -> dict[str, Any]:
        target = batch_id.strip()
        found: tuple[dict[str, Any], PlanStep] | None = None
        for record in self._records.values():
            task = self._tasks.get(str(record.get("task_id")))
            if task is None:
                continue
            step = next(
                (item for item in task.plan.steps if item.session_id == session_id),
                None,
            )
            if step is not None:
                found = (record, step)
                break
        if found is None:
            return _fail("denied", "只有编排批次的子会话可以上报（当前会话没有绑定到任何编排批次）")
        record, step = found
        batch = self._batch_by_id(record, step.id)
        if batch is None:
            return _fail("denied", "只有编排批次的子会话可以上报（找不到对应批次定义）")
        if step.id != target:
            return _fail(
                "denied", f"当前会话绑定的是批次 {step.id}，不能以批次 {target} 的名义上报"
            )
        normalized = [normalize_rel(item) for item in changed_files if normalize_rel(item)]
        owns = [str(item) for item in batch.get("owns") or []]
        out_of_owns = [rel for rel in normalized if not owns_matches(owns, rel)]
        reports = record.get("reports")
        if not isinstance(reports, dict):
            reports = {}
            record["reports"] = reports
        reports[step.id] = {
            "status": status,
            "changed_files": normalized,
            "out_of_owns": out_of_owns,
            "notes": notes[:2000],
            "blocking_issue": blocking_issue[:1000],
            "at": self._now_iso(),
        }
        self._touch(record)
        self._save_quiet(record)
        return {
            "ok": True,
            "orchestration_id": str(record["orchestration_id"]),
            "batch_id": step.id,
            "recorded": True,
            "status": status,
            "changed_files": normalized,
            "out_of_owns": out_of_owns,
            "owned": not out_of_owns,
        }

    # —— 驱动 ——

    def _start_driver(self, record: dict[str, Any], spawner: SubagentSpawner) -> bool:
        orch_id = str(record["orchestration_id"])
        existing = self._drivers.get(orch_id)
        if existing is not None and not existing.done():
            return False
        control = self._controls.get(orch_id)
        if control is None:
            control = _DriverControl()
            self._controls[orch_id] = control
        control.stopped = False
        control.paused = False
        control.wake.clear()
        record["status"] = "running"
        self._touch(record)
        driver: asyncio.Task[None] = asyncio.create_task(self._run(orch_id, spawner, control))
        self._drivers[orch_id] = driver
        self._save_quiet(record)
        return True

    @staticmethod
    def _batch_prompt(record: Mapping[str, Any], batch: Mapping[str, Any]) -> str:
        owns = [str(item) for item in batch.get("owns") or []]
        lines = [str(batch.get("spec") or "")]
        lines.append("")
        lines.append(f"【编排批次】编排目标：{record.get('goal', '')}")
        lines.append(f"你负责批次 {batch.get('id', '?')}「{batch.get('title', '')}」。")
        if owns:
            lines.append(
                "本批次 owns（只能修改这些路径，执行层强制隔离，越界写入会被拒绝）："
                + "、".join(owns)
            )
            lines.append(
                "shell / exec_argv / delete_path / apply_change / revert_change 等写或执行类工具"
                "在本批次被禁用；只能用 write_file / edit_file / propose_patch 修改 owns 内的文件。"
            )
        else:
            lines.append("本批次是只读批次（owns 为空）：只能读/搜索，不能写文件或执行命令。")
        lines.append(
            f'完成后调用 orchestration_report(batch_id="{batch.get("id", "?")}", status="done", '
            'changed_files=[...], notes="...") 上报；被阻塞时 status="blocked" 并填 blocking_issue。'
        )
        return "\n".join(lines)

    def _build_request(
        self, record: Mapping[str, Any], batch: Mapping[str, Any]
    ) -> SubagentRequest:
        owns = tuple(str(item) for item in batch.get("owns") or [])
        batch_id = str(batch.get("id") or "")
        title = f"编排 {batch_id} {batch.get('title', '')}"
        return SubagentRequest(
            prompt=self._batch_prompt(record, batch),
            title=title[:60],
            parent_session=str(record["session_id"]),
            turn=0,
            step_id=batch_id,
            readonly=not owns,
            owns=owns,
        )

    def _mark_failed_step(self, task_id: str, step_id: str, reason: str) -> None:
        """spawner 抛异常（未走到自身 fail_step）时兜底：步骤仍 RUNNING/PENDING → FAILED。"""
        task = self._tasks.get(task_id)
        if task is None:
            return
        step = next((item for item in task.plan.steps if item.id == step_id), None)
        if step is None or step.status not in (
            PlanStepStatus.PENDING,
            PlanStepStatus.READY,
            PlanStepStatus.RUNNING,
        ):
            return
        with contextlib.suppress(Exception):
            self._tasks.fail_step(task_id, step_id, reason[:2000])

    async def _run(self, orch_id: str, spawner: SubagentSpawner, control: _DriverControl) -> None:
        record = self._records.get(orch_id)
        if record is None:
            return
        running: dict[str, asyncio.Task[SubagentResult]] = {}

        async def _dispatch(batch: Mapping[str, Any]) -> SubagentResult:
            # spawner 类型是 Awaitable（不一定是 Coroutine），包一层协程供 create_task。
            return await spawner(self._build_request(record, batch), None)

        try:
            while True:
                if control.stopped or record["status"] == "stopped":
                    break
                if control.paused or record["status"] == "paused":
                    # 暂停：只在波次之间等待（在跑的批次跑完），resume 用 Event 唤醒，不 sleep 轮询。
                    control.wake.clear()
                    if control.stopped or not control.paused:
                        continue
                    await control.wake.wait()
                    continue
                task_id = str(record["task_id"])
                task = self._tasks.get(task_id)
                if task is None:
                    record["status"] = "failed"
                    record["last_error"] = f"编排任务 {task_id} 不存在"
                    break
                task_status = task.status.value
                if task_status == "completed":
                    record["status"] = "completed"
                    break
                if task_status == "cancelled":
                    record["status"] = "stopped"
                    record["last_error"] = str(record.get("last_error") or "") or "编排任务已被取消"
                    break
                if task_status == "archived":
                    record["status"] = "stopped"
                    break
                ready = [
                    step for step in self._tasks.ready_steps(task_id) if step.id not in running
                ]
                policy = record["policy"] if isinstance(record.get("policy"), Mapping) else {}
                raw_parallel = policy.get("max_parallel", 2)
                max_parallel = raw_parallel if isinstance(raw_parallel, int) else 2
                slots = max(0, max_parallel - len(running))
                for step in ready[:slots]:
                    batch = self._batch_by_id(record, step.id)
                    if batch is None:
                        continue
                    running[step.id] = asyncio.create_task(_dispatch(batch))
                if running:
                    done, _pending = await asyncio.wait(
                        set(running.values()), return_when=asyncio.FIRST_COMPLETED
                    )
                    completed_ids = [sid for sid, child in running.items() if child in done]
                    attempts: dict[str, int] = dict(record.get("attempts") or {})
                    failures: list[tuple[str, str]] = []
                    for sid in completed_ids:
                        child = running.pop(sid)
                        attempts[sid] = int(attempts.get(sid, 0)) + 1
                        try:
                            result = await child
                        except asyncio.CancelledError:
                            if control.stopped or record["status"] == "stopped":
                                record["attempts"] = attempts
                                raise
                            reason = "子代理派发被取消"
                            self._mark_failed_step(task_id, sid, reason)
                            failures.append((sid, reason))
                            continue
                        except Exception as exc:
                            reason = f"{type(exc).__name__}: {exc}"[:2000]
                            self._mark_failed_step(task_id, sid, reason)
                            failures.append((sid, reason))
                            continue
                        if result.error is None and result.reason == "completed":
                            try:
                                # spawner 成功时只以 MODEL 声明结论（步骤仍 RUNNING）；
                                # 驱动以 SYSTEM 权威推进置 DONE（仍不冒充程序核验）。
                                self._tasks.advance_step(
                                    task_id,
                                    sid,
                                    (result.text or "completed")[:2000],
                                    actor=TaskActor.SYSTEM,
                                )
                            except TaskManagementError as exc:
                                failures.append((sid, f"advance_step 失败：{exc.message}"))
                        else:
                            failures.append(
                                (sid, (result.error or result.reason or "子代理未完成")[:2000])
                            )
                    record["attempts"] = attempts
                    self._touch(record)
                    self._save_quiet(record)
                    if failures:
                        if control.stopped or record["status"] == "stopped":
                            break
                        raw_attempts = policy.get("max_attempts", 2)
                        max_attempts = raw_attempts if isinstance(raw_attempts, int) else 2
                        exhausted = [
                            sid for sid, _ in failures if int(attempts.get(sid, 0)) >= max_attempts
                        ]
                        if exhausted:
                            # 达到重试上限：整体失败（任务由 spawner 置 BLOCKED）；在飞的其它
                            # 批次在 finally 取消（其步骤由 spawner 侧 _abort_bound 标 FAILED）。
                            first = exhausted[0]
                            reason = next(text for sid, text in failures if sid == first)
                            record["status"] = "failed"
                            record["last_error"] = (
                                f"批次 {first} 重试 {attempts.get(first, 0)} 次后仍失败：{reason}"
                            )[:2000]
                            break
                        retry_ids = {sid for sid, _ in failures}
                        try:
                            # 未达上限：保留 DONE，重置未完成步骤并让任务回 ACTIVE 后重试。
                            self._reset_pending(record, clean_ids=retry_ids)
                        except TaskManagementError as exc:
                            record["status"] = "failed"
                            record["last_error"] = f"重试重规划失败：{exc.message}"[:2000]
                            break
                        self._touch(record)
                        self._save_quiet(record)
                    continue
                # running 为空：没有新批次可派发，判定收尾状态。
                steps = task.plan.steps
                if steps and all(step.status is PlanStepStatus.DONE for step in steps):
                    try:
                        # verified=False：编排完成只是"批次都宣称完成"，不冒充程序核验通过。
                        self._tasks.complete(
                            task_id,
                            TaskVerification(
                                verified=False,
                                reason="orchestration finished; awaiting user verification",
                                evidence=(str(record["session_id"]),),
                            ),
                            actor=TaskActor.SYSTEM,
                        )
                    except TaskManagementError as exc:
                        record["status"] = "failed"
                        record["last_error"] = f"完成编排任务失败：{exc.message}"[:2000]
                        break
                    record["status"] = "completed"
                    record["last_error"] = ""
                    break
                failed_steps = [step for step in steps if step.status is PlanStepStatus.FAILED]
                record["status"] = "failed"
                if failed_steps:
                    first_failed = failed_steps[0]
                    record["last_error"] = (
                        f"批次 {first_failed.id} 失败：{first_failed.failure or '未知原因'}"
                    )[:2000]
                else:
                    record["last_error"] = (
                        f"任务状态 {task_status} 没有可派发的就绪批次，无法继续编排"
                    )
                break
        except asyncio.CancelledError:
            if record["status"] not in ("stopped", "failed", "completed"):
                record["status"] = "interrupted"
                record["last_error"] = (
                    str(record.get("last_error") or "")
                    or "编排驱动被取消（进程关闭或外部取消）；可用 resume 重新驱动"
                )
            raise
        except Exception as exc:  # 驱动自身异常：不吞，写 last_error 并落盘
            record["status"] = "failed"
            record["last_error"] = f"编排驱动异常：{type(exc).__name__}: {exc}"[:2000]
        finally:
            for child in list(running.values()):
                child.cancel()
            if running:
                with contextlib.suppress(BaseException):
                    await asyncio.wait_for(
                        asyncio.gather(*running.values(), return_exceptions=True),
                        timeout=STOP_DRAIN_TIMEOUT_S,
                    )
            with contextlib.suppress(BaseException):
                self._touch(record)
                self._save_quiet(record)
                self._drivers.pop(orch_id, None)

    # —— 生命周期 ——

    async def shutdown(self) -> None:
        """取消所有驱动任务（Runtime.close 调）：取消后记录标 interrupted 并落盘，可 resume。"""
        drivers = [task for task in self._drivers.values() if not task.done()]
        for driver in drivers:
            driver.cancel()
        if drivers:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(
                    asyncio.gather(*drivers, return_exceptions=True),
                    timeout=SHUTDOWN_TIMEOUT_S,
                )
        self._drivers.clear()
        self._controls.clear()


def _report_summary(report: object) -> dict[str, Any] | None:
    """status 视图里的批次上报摘要（≤300 字，避免长 notes 撑爆状态输出）。"""
    if not isinstance(report, Mapping):
        return None
    out_of_owns = report.get("out_of_owns")
    changed = report.get("changed_files")
    return {
        "status": str(report.get("status") or ""),
        "notes": str(report.get("notes") or "")[:_REPORT_SUMMARY_CHARS],
        "blocking_issue": str(report.get("blocking_issue") or "")[:_REPORT_SUMMARY_CHARS],
        "out_of_owns": len(out_of_owns) if isinstance(out_of_owns, list) else 0,
        "changed_files": len(changed) if isinstance(changed, list) else 0,
        "at": str(report.get("at") or ""),
    }


__all__ = [
    "ACTIVE_STATUSES",
    "MAX_BATCHES",
    "ORCHESTRATIONS_DIRNAME",
    "SUPPORTED_ACTIONS",
    "WRITE_PATH_TOOLS",
    "OrchestrationService",
    "normalize_rel",
    "ownership_block",
    "owns_matches",
    "validate_batches",
]
