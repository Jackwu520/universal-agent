"""多智能体编排的纯逻辑（P0 任务层）：状态闭集、标识、worker 收尾块解析与结算判定。

与 Orca 的编排模型对齐（`Run` / `Task` / `Dispatch` / `Message` / `DecisionGate`），
但只保留当前真正用到的部分：

- `Run`：一次群聊协作的命名空间（一 个群聊会话对应一个活动 Run）；
- `Task`：工作项（`spec` + `deps` 依赖 + 六态状态机）；
- `Dispatch`：一个 Task 的一次执行尝试（同任务多次尝试各有独立 id，迟到汇报不能结算错误尝试）；
- `Message`：派发/汇报/升级/门禁等编排邮件（收件箱事实，不是模型 surface）；
- `DecisionGate`：阻塞任务直到有人拍板的问题（第一次决议生效）。

持久化在 `orchestration_store.py`（独立 SQLite）；HTTP 接线在 `interfaces/api/app.py`。
本模块不依赖 FastAPI / Runtime / 存储，方便单测。
"""

from __future__ import annotations

import re
import secrets
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

# —— 状态闭集（写入时校验，读出的字符串也按此解释） ——

RUN_STATUSES: frozenset[str] = frozenset({"active", "completed", "failed"})
TASK_STATUSES: frozenset[str] = frozenset(
    {"pending", "ready", "dispatched", "completed", "failed", "blocked"}
)
DISPATCH_STATUSES: frozenset[str] = frozenset(
    {"pending", "dispatched", "completed", "failed", "circuit_broken"}
)
MESSAGE_TYPES: frozenset[str] = frozenset(
    {
        "status",
        "dispatch",
        "worker_done",
        "escalation",
        "question",
        "decision_gate",
        "heartbeat",
    }
)
GATE_STATUSES: frozenset[str] = frozenset({"pending", "resolved", "timeout"})
WORKER_OUTCOMES: frozenset[str] = frozenset({"succeeded", "failed", "blocked"})

# 同一任务最多尝试次数：连续失败达到上限即熔断，Task 置 `failed`（Orca 的 circuit breaker）。
DEFAULT_MAX_ATTEMPTS = 3

# 监督器自动重试的默认退避秒数（失败/中止的任务回到 ready 后等这么久再自动重派）。
DEFAULT_RETRY_DELAY = 5.0

# Task / Dispatch 标识允许的形态：与写任务 `TASK_ID_RE` 一致，便于写任务 id 直接当 Task id。
ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,47}$")

# worker 收尾块标记：worker 在最终答复末尾给出，宿主解析后结算 Dispatch。
REPORT_START = "===WORKER_REPORT==="
REPORT_END = "===END==="

# 未汇报 / 通道异常的原因码：写入 Dispatch.last_failure，供监督器与界面区分。
FAILURE_UNREPORTED = "unreported"
FAILURE_ABORTED = "aborted"
FAILURE_BLOCKED = "blocked"
FAILURE_ERROR = "error"
FAILURE_LOST = "lost"
FAILURE_WORKER_FAILED = "worker_failed"
FAILURE_ESCALATION = "escalation"


class OrchestrationError(Exception):
    """编排状态错误（不满足前提的迁移）；API 层映射为 HTTP 错误。"""

    def __init__(self, code: str, message: str, *, status: int = 409) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status


@dataclass(frozen=True)
class WorkerReport:
    """worker 在最终答复末尾提交的收尾块。"""

    outcome: str
    summary: str = ""
    files: tuple[str, ...] = ()


@dataclass(frozen=True)
class SettlementPlan:
    """一次 Dispatch 结算的判定结果（纯函数产出，存储层照此落库）。"""

    dispatch_status: str  # completed | failed
    outcome: str | None  # succeeded | failed | None（未汇报/升级）
    last_failure: str | None
    task_status: str  # completed | ready | failed | blocked
    failure_increment: bool
    message_type: str  # worker_done | escalation | status
    message_subject: str
    message_body: str


def new_id(prefix: str) -> str:
    """生成稳定前缀的编排标识：`run_...` / `task_...` / `dsp_...` / `msg_...` / `gate_...`。"""
    return f"{prefix}_{secrets.token_hex(6)}"


def valid_id(value: str) -> bool:
    return bool(ID_RE.match(value))


def _normalize_key(raw: str) -> str:
    return raw.strip().lower().replace("-", "_").replace(" ", "")


def _normalize_outcome(raw: str) -> str:
    return raw.strip().lower()


def _parse_files(raw: str) -> tuple[str, ...]:
    parts = re.split(r"[,，;；]", raw)
    files: list[str] = []
    for part in parts:
        item = part.strip().strip("`\"'")
        if item and item not in files:
            files.append(item)
    return tuple(files)


def _report_block(text: str) -> tuple[int, str] | None:
    """定位最后一个收尾块；返回 `(块起始下标, 块正文)`，找不到标记返回 None。"""
    start = text.rfind(REPORT_START)
    if start < 0:
        return None
    rest = text[start + len(REPORT_START) :]
    end = rest.find(REPORT_END)
    body = rest[:end] if end >= 0 else rest
    return start, body


def _parse_report_body(body: str) -> WorkerReport | None:
    outcome = ""
    summary = ""
    files: tuple[str, ...] = ()
    for line in body.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        separator = "：" if "：" in stripped and ":" not in stripped else ":"
        if separator not in stripped:
            continue
        key, value = stripped.split(separator, 1)
        name = _normalize_key(key)
        if name == "outcome":
            outcome = _normalize_outcome(value)
        elif name == "summary":
            summary = value.strip()
        elif name == "files":
            files = _parse_files(value)
    if outcome not in WORKER_OUTCOMES:
        return None
    return WorkerReport(outcome=outcome, summary=summary, files=files)


def parse_worker_report(text: str) -> WorkerReport | None:
    """从最终答复里解析收尾块；缺失或格式无效返回 None。"""
    located = _report_block(text)
    if located is None:
        return None
    return _parse_report_body(located[1])


def split_worker_report(text: str) -> tuple[str, WorkerReport | None]:
    """拆出（去掉收尾块后的可见文本, 收尾块）。

    只有收尾块能解析时才剥离文本，避免把格式坏掉的原文从用户眼前藏起来；
    收尾块约定在答复末尾，因此解析成功时从标记起整段剥掉。
    """
    located = _report_block(text)
    if located is None:
        return text, None
    report = _parse_report_body(located[1])
    if report is None:
        return text, None
    start, _ = located
    return text[:start].rstrip(), report


def plan_settlement(
    report: WorkerReport | None,
    turn_status: str,
    *,
    failure_count: int,
    max_attempts: int = DEFAULT_MAX_ATTEMPTS,
    error: str | None = None,
) -> SettlementPlan:
    """结算判定：完成权威来自本次 Dispatch，未汇报的回合不算完成。

    - `report.outcome == succeeded` → Dispatch 完成、Task 完成；
    - `failed` → Dispatch 失败、Task 回到 `ready`（累计失败达到上限则 `failed` 熔断）；
    - `blocked` → Dispatch 失败、Task `blocked`（升级给人拍板，不计入失败次数）；
    - 无收尾块 → 按回合结局落 `unreported / aborted / blocked / error / lost`：
      正常结束但未汇报按失败计（可重试，超限熔断）；被取消 `aborted` 不计失败、任务回 `ready`。
    """
    if report is not None:
        if report.outcome == "succeeded":
            return SettlementPlan(
                dispatch_status="completed",
                outcome="succeeded",
                last_failure=None,
                task_status="completed",
                failure_increment=False,
                message_type="worker_done",
                message_subject="worker_done: succeeded",
                message_body=report.summary,
            )
        if report.outcome == "failed":
            return _failed_plan(
                last_failure=FAILURE_WORKER_FAILED,
                failure_count=failure_count,
                max_attempts=max_attempts,
                outcome="failed",
                message_type="worker_done",
                subject="worker_done: failed",
                body=report.summary or "worker 报告未能完成任务",
            )
        return SettlementPlan(
            dispatch_status="failed",
            outcome=None,
            last_failure=FAILURE_ESCALATION,
            task_status="blocked",
            failure_increment=False,
            message_type="escalation",
            message_subject="escalation: blocked",
            message_body=report.summary or "worker 阻塞，等待协调者/人决定",
        )

    if turn_status == "completed":
        last_failure = FAILURE_UNREPORTED
        body = error or "回合正常结束但没有提交收尾块（===WORKER_REPORT===）"
    elif turn_status == "aborted":
        return SettlementPlan(
            dispatch_status="failed",
            outcome=None,
            last_failure=FAILURE_ABORTED,
            task_status="ready",
            failure_increment=False,
            message_type="status",
            message_subject="status: aborted",
            message_body=error or "回合被中断，任务待重新派发",
        )
    elif turn_status == "blocked":
        return SettlementPlan(
            dispatch_status="failed",
            outcome=None,
            last_failure=FAILURE_BLOCKED,
            task_status="blocked",
            failure_increment=False,
            message_type="escalation",
            message_subject="escalation: blocked",
            message_body=error or "回合被阻塞（等待外部条件/审批），任务挂起",
        )
    elif turn_status == "lost":
        last_failure = FAILURE_LOST
        body = error or "派发所在进程已结束（重启对账），无法确认结果"
    else:
        last_failure = FAILURE_ERROR
        body = error or "回合执行出错"
    return _failed_plan(
        last_failure=last_failure,
        failure_count=failure_count,
        max_attempts=max_attempts,
        outcome=None,
        message_type="status",
        subject=f"status: {last_failure}",
        body=body,
    )


def _failed_plan(
    *,
    last_failure: str,
    failure_count: int,
    max_attempts: int,
    outcome: str | None,
    message_type: str,
    subject: str,
    body: str,
) -> SettlementPlan:
    next_count = failure_count + 1
    task_status = "failed" if next_count >= max_attempts else "ready"
    return SettlementPlan(
        dispatch_status="failed",
        outcome=outcome,
        last_failure=last_failure,
        task_status=task_status,
        failure_increment=True,
        message_type=message_type,
        message_subject=subject,
        message_body=body,
    )


def iso_after(now: str, seconds: float) -> str:
    """在 ISO 时间戳基础上顺延若干秒；解析失败时退回原值（不因时钟格式阻断结算）。"""
    try:
        base = datetime.fromisoformat(now)
    except ValueError:
        return now
    if base.tzinfo is None:
        base = base.replace(tzinfo=UTC)
    return (base + timedelta(seconds=max(0.0, seconds))).isoformat(timespec="seconds")


def retry_due(retry_at: str | None, now: str) -> bool:
    """任务是否已到可自动重派的时间：未设退避（None/空）视为立即到期。"""
    if not retry_at:
        return True
    try:
        due = datetime.fromisoformat(retry_at)
        current = datetime.fromisoformat(now)
    except ValueError:
        # 时间戳不可解析时宁可按"已到期"处理，避免任务因脏数据永远卡在 ready。
        return True
    if due.tzinfo is None:
        due = due.replace(tzinfo=UTC)
    if current.tzinfo is None:
        current = current.replace(tzinfo=UTC)
    return current >= due


def deps_satisfied(deps: list[str], statuses: dict[str, str]) -> bool:
    """任务依赖是否全部完成：依赖缺失或未完成都视为未满足（fail-closed）。"""
    return all(statuses.get(dep) == "completed" for dep in deps)


def run_status_for(task_statuses: list[str]) -> str:
    """由任务状态汇总 Run 状态：有未决任务保持 active；全部收尾后按是否失败定论。"""
    if not task_statuses:
        return "active"
    if any(status in {"pending", "ready", "dispatched", "blocked"} for status in task_statuses):
        return "active"
    if any(status == "failed" for status in task_statuses):
        return "failed"
    return "completed"


def message_payload(data: dict[str, Any]) -> dict[str, Any]:
    """裁剪编排邮件载荷为可 JSON 序列化的纯量（拒绝对象，调用方传 dict 即可）。"""
    return {str(key): value for key, value in data.items() if value is not None}


__all__ = [
    "DEFAULT_MAX_ATTEMPTS",
    "DEFAULT_RETRY_DELAY",
    "DISPATCH_STATUSES",
    "FAILURE_ABORTED",
    "FAILURE_BLOCKED",
    "FAILURE_ERROR",
    "FAILURE_ESCALATION",
    "FAILURE_LOST",
    "FAILURE_UNREPORTED",
    "FAILURE_WORKER_FAILED",
    "GATE_STATUSES",
    "ID_RE",
    "MESSAGE_TYPES",
    "REPORT_END",
    "REPORT_START",
    "RUN_STATUSES",
    "TASK_STATUSES",
    "WORKER_OUTCOMES",
    "OrchestrationError",
    "SettlementPlan",
    "WorkerReport",
    "deps_satisfied",
    "iso_after",
    "message_payload",
    "new_id",
    "parse_worker_report",
    "plan_settlement",
    "retry_due",
    "run_status_for",
    "split_worker_report",
    "valid_id",
]
