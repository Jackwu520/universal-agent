"""多智能体编排的纯逻辑（P0 任务层）：状态闭集、标识、worker 收尾块解析与结算判定。

与 Orca 的编排模型对齐（`Run` / `Task` / `Dispatch` / `Message` / `DecisionGate`），
但只保留当前真正用到的部分：

- `Run`：一次群聊协作的命名空间（一 个群聊会话对应一个活动 Run）；
- `Task`：工作项（`spec` + `deps` 依赖 + 六态状态机）；
- `Dispatch`：一个 Task 的一次执行尝试（同任务多次尝试各有独立 id，迟到汇报不能结算错误尝试）；
- `Message`：派发/汇报/升级/门禁等编排邮件（收件箱事实，不是模型 surface）；
- `DecisionGate`：阻塞任务直到有人拍板的问题（第一次决议生效）。

持久化在 `store.py`（独立 SQLite）；HTTP 接线在 `interfaces/api/app.py`。
本模块不依赖 FastAPI / Runtime / 存储，方便单测。
"""

from __future__ import annotations

import os
import re
import secrets
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

# —— 状态闭集（写入时校验，读出的字符串也按此解释） ——

RUN_STATUSES: frozenset[str] = frozenset({"active", "completed", "failed"})
TASK_STATUSES: frozenset[str] = frozenset(
    {"pending", "ready", "dispatched", "completed", "failed", "blocked"}
)
DISPATCH_STATUSES: frozenset[str] = frozenset(
    {"pending", "dispatched", "waiting", "completed", "failed", "circuit_broken"}
)
# worker 提问（ask）：pending 等答复，answered 已答复，expired 随派发结算作废。
QUESTION_STATUSES: frozenset[str] = frozenset({"pending", "answered", "expired"})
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


def retry_delay_from_env(environ: Mapping[str, str] | None = None) -> float:
    """从环境变量读取自动重试退避秒数（`UA_ORCH_RETRY_DELAY`，默认 `DEFAULT_RETRY_DELAY`）。

    非法/空值回落默认值，负值按 0 处理。API 层与 Runtime 使用同一口径（`Runtime` 的
    orchestration store 与接口层的 `AppState` 共享同一实例，不再各算一份）。
    """
    env = os.environ if environ is None else environ
    raw = str(env.get("UA_ORCH_RETRY_DELAY", "") or "").strip()
    try:
        value = float(raw) if raw else DEFAULT_RETRY_DELAY
    except ValueError:
        value = DEFAULT_RETRY_DELAY
    return max(0.0, value)


# 看护（P2）默认值：单次派发硬超时、无心跳判定阈值、失联判定宽限（秒）。
# 硬超时留得比外部 CLI 单轮上限（1800s）宽，作为"进程还活着但不收尾"的兜底；
# 无心跳阈值只看最后一次事件推进时间，比硬超时短得多，用来尽早识别"卡死"。
DEFAULT_DISPATCH_TIMEOUT = 3600.0
DEFAULT_STALL_SECONDS = 900.0
DEFAULT_DEAD_GRACE_SECONDS = 60.0

# Task / Dispatch 标识允许的形态：与写任务 `TASK_ID_RE` 一致，便于写任务 id 直接当 Task id。
ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,47}$")

# worker 收尾块标记：worker 在最终答复末尾给出，宿主解析后结算 Dispatch。
REPORT_START = "===WORKER_REPORT==="
REPORT_END = "===END==="

# worker 提问块标记：没有收尾块时解析，宿主挂起 Dispatch 等答复后唤醒同一 worker。
QUESTION_START = "===WORKER_QUESTION==="
QUESTION_END = "===END==="

# 编排邮件地址：`@all`/`run:<id>` 广播给运行全体成员；`dispatch:<id>` 直投某派发；
# 参与者 id / `@引用` 直投某参与者；`user`/`coordinator`/run.coordinator 为协调者地址。
ADDRESS_ALL = "@all"
RUN_ADDRESS_PREFIX = "run:"
DISPATCH_ADDRESS_PREFIX = "dispatch:"
COORDINATOR_ADDRESSES: frozenset[str] = frozenset({"user", "coordinator"})

# 未汇报 / 通道异常的原因码：写入 Dispatch.last_failure，供监督器与界面区分。
FAILURE_UNREPORTED = "unreported"
FAILURE_ABORTED = "aborted"
FAILURE_BLOCKED = "blocked"
FAILURE_ERROR = "error"
FAILURE_LOST = "lost"
FAILURE_WORKER_FAILED = "worker_failed"
FAILURE_ESCALATION = "escalation"
FAILURE_TIMEOUT = "timeout"
FAILURE_STALLED = "stalled"

# 看护信号（三类明确区分）：超时 / 无心跳 / 失联（无活跃执行器）。
LIVENESS_OK = "ok"
LIVENESS_TIMEOUT = "timeout"
LIVENESS_STALLED = "stalled"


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
class WorkerQuestion:
    """worker 在最终答复末尾提交的提问块（向 coordinator/用户确认后继续）。"""

    question: str
    options: tuple[str, ...] = ()


@dataclass(frozen=True)
class MessageAddress:
    """解析后的邮件收件人地址：`kind` ∈ all / run / dispatch / participant。"""

    kind: str
    value: str
    canonical: str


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


def _question_block(text: str) -> tuple[int, str] | None:
    """定位最后一个提问块；返回 `(块起始下标, 块正文)`，找不到标记返回 None。"""
    start = text.rfind(QUESTION_START)
    if start < 0:
        return None
    rest = text[start + len(QUESTION_START) :]
    end = rest.find(QUESTION_END)
    body = rest[:end] if end >= 0 else rest
    return start, body


def _parse_question_body(body: str) -> WorkerQuestion | None:
    lines: list[str] = []
    options: list[str] = []
    for line in body.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        separator = "：" if "：" in stripped and ":" not in stripped else ":"
        key = _normalize_key(stripped.split(separator, 1)[0]) if separator in stripped else ""
        if key == "options":
            options = [
                item.strip() for item in re.split(r"[,，;；/|]", stripped.split(separator, 1)[1])
            ]
            options = [item for item in options if item]
        elif key == "question":
            lines.append(stripped.split(separator, 1)[1].strip())
        else:
            lines.append(stripped)
    question = " ".join(part for part in lines if part)
    if not question:
        return None
    return WorkerQuestion(question=question, options=tuple(options))


def parse_worker_question(text: str) -> WorkerQuestion | None:
    """从最终答复里解析提问块；缺失或格式无效返回 None。"""
    located = _question_block(text)
    if located is None:
        return None
    return _parse_question_body(located[1])


def split_worker_question(text: str) -> tuple[str, WorkerQuestion | None]:
    """拆出（去掉提问块后的可见文本, 提问块）；格式无效时不剥离原文。"""
    located = _question_block(text)
    if located is None:
        return text, None
    question = _parse_question_body(located[1])
    if question is None:
        return text, None
    start, _ = located
    return text[:start].rstrip(), question


def parse_message_address(raw: str, *, run_id: str | None = None) -> MessageAddress:
    """解析收件人地址（纯语法解析，不做参与者/运行存在性校验）。

    - 空 → 发给当前运行（`run:<run_id>`；尚无运行时 canonical 为空，由调用方处理）；
    - `@all` → 运行内广播；
    - `run:<id>` → 某运行广播；
    - `dispatch:<id>` → 某个派发；
    - `@<引用>` 或其它文本 → 参与者引用（由调用方按会话参与者表解析成参与者 id）。
    """
    text = (raw or "").strip()
    if not text:
        return MessageAddress("run", run_id or "", f"run:{run_id}" if run_id else "")
    lowered = text.lower()
    if lowered == ADDRESS_ALL:
        return MessageAddress("all", "", ADDRESS_ALL)
    if lowered.startswith(RUN_ADDRESS_PREFIX):
        value = text[len(RUN_ADDRESS_PREFIX) :].strip()
        if not value:
            raise OrchestrationError("INVALID_ADDRESS", "run: 地址缺少运行 id", status=400)
        return MessageAddress("run", value, f"run:{value}")
    if lowered.startswith(DISPATCH_ADDRESS_PREFIX):
        value = text[len(DISPATCH_ADDRESS_PREFIX) :].strip()
        if not value:
            raise OrchestrationError("INVALID_ADDRESS", "dispatch: 地址缺少派发 id", status=400)
        return MessageAddress("dispatch", value, f"dispatch:{value}")
    ref = text[1:].strip() if text.startswith("@") else text
    if not ref:
        raise OrchestrationError("INVALID_ADDRESS", "收件人地址不能为空", status=400)
    return MessageAddress("participant", ref, ref)


def is_coordinator_address(raw: str, coordinator: str) -> bool:
    """`user` / `coordinator` / run.coordinator 都指向协调者地址。"""
    clean = (raw or "").strip().lower()
    return clean in COORDINATOR_ADDRESSES or clean == (coordinator or "").strip().lower()


def message_reaches(
    message: Mapping[str, Any],
    *,
    reader: str,
    run_id: str,
    coordinator: str,
    participant: str | None = None,
    dispatch_id: str | None = None,
    aliases: Sequence[str] = (),
) -> bool:
    """一条邮件是否进入某个读者的收件箱（纯函数）。

    - 自己发的消息不回显；
    - `@all` / 本运行的 `run:<id>` 进入运行内所有成员（含协调者）收件箱；其它运行的广播不进入；
    - `dispatch:<id>` 只进入该派发收件箱；
    - 参与者 id / 别名（含 `@` 前缀）进入该参与者的派发/参与者收件箱；
    - 协调者地址（`user` / `coordinator` / run.coordinator）进入协调者收件箱。
    """
    to_addr = str(message.get("to") or "").strip().lower()
    from_addr = str(message.get("from") or "").strip().lower()
    clean_reader = (reader or "").strip().lower()
    clean_run = (run_id or "").strip().lower()
    clean_coordinator = (coordinator or "").strip().lower()
    if not to_addr:
        return True
    self_tokens = {clean_reader}
    if participant:
        self_tokens.add(participant.strip().lower())
    if dispatch_id:
        self_tokens.add(f"dispatch:{dispatch_id.strip().lower()}")
    self_tokens.update(str(alias).strip().lower() for alias in aliases if str(alias).strip())
    if from_addr in self_tokens:
        return False
    if to_addr == ADDRESS_ALL or to_addr == f"run:{clean_run}":
        return True
    if to_addr.startswith(RUN_ADDRESS_PREFIX):
        return False
    if to_addr.startswith(DISPATCH_ADDRESS_PREFIX):
        return dispatch_id is not None and to_addr == f"dispatch:{dispatch_id.strip().lower()}"
    if to_addr == clean_reader:
        return True
    if participant:
        tokens = {participant.strip().lower(), f"@{participant.strip().lower()}"}
        for alias in aliases:
            clean = str(alias).strip().lower()
            if clean:
                tokens.add(clean)
                tokens.add(f"@{clean}")
        if to_addr in tokens:
            return True
    if clean_reader in COORDINATOR_ADDRESSES or clean_reader == clean_coordinator:
        coord_tokens = {clean_coordinator, f"@{clean_coordinator}", *COORDINATOR_ADDRESSES}
        coord_tokens.update(f"@{item}" for item in COORDINATOR_ADDRESSES)
        if to_addr in coord_tokens:
            return True
    return False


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
    elif turn_status == "timeout":
        last_failure = FAILURE_TIMEOUT
        body = error or "派发执行超过看护时限，已判定失败"
    elif turn_status == "stalled":
        last_failure = FAILURE_STALLED
        body = error or "派发长时间没有心跳（无进展信号），已判定失败"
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


def _parse_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed


def duration_seconds(start: str | None, end: str | None) -> float:
    """两个 ISO 时间戳之间的秒数（不可解析或倒序按 0 计，只用于展示统计）。"""
    begin = _parse_iso(start)
    finish = _parse_iso(end)
    if begin is None or finish is None:
        return 0.0
    return max(0.0, (finish - begin).total_seconds())


def classify_liveness(
    *,
    created_at: str | None,
    last_heartbeat_at: str | None,
    now: str,
    timeout_s: float,
    stall_s: float,
) -> str:
    """看护判定（纯函数）：`timeout`（总时长超限）优先于 `stalled`（长期无心跳）。

    只看时间戳，不看进程状态：进程是否还活着由调用方用活跃执行器表另行判断（失联）。
    时间戳脏/缺失时按"仍存活"处理（fail-open），避免脏数据把在途任务误判失败。
    """
    current = _parse_iso(now)
    created = _parse_iso(created_at)
    if current is None or created is None:
        return LIVENESS_OK
    if timeout_s > 0 and (current - created).total_seconds() >= timeout_s:
        return LIVENESS_TIMEOUT
    heartbeat = _parse_iso(last_heartbeat_at) or created
    if stall_s > 0 and (current - heartbeat).total_seconds() >= stall_s:
        return LIVENESS_STALLED
    return LIVENESS_OK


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
    "ADDRESS_ALL",
    "COORDINATOR_ADDRESSES",
    "DEFAULT_DEAD_GRACE_SECONDS",
    "DEFAULT_DISPATCH_TIMEOUT",
    "DEFAULT_MAX_ATTEMPTS",
    "DEFAULT_RETRY_DELAY",
    "DEFAULT_STALL_SECONDS",
    "DISPATCH_ADDRESS_PREFIX",
    "DISPATCH_STATUSES",
    "FAILURE_ABORTED",
    "FAILURE_BLOCKED",
    "FAILURE_ERROR",
    "FAILURE_ESCALATION",
    "FAILURE_LOST",
    "FAILURE_STALLED",
    "FAILURE_TIMEOUT",
    "FAILURE_UNREPORTED",
    "FAILURE_WORKER_FAILED",
    "GATE_STATUSES",
    "ID_RE",
    "LIVENESS_OK",
    "LIVENESS_STALLED",
    "LIVENESS_TIMEOUT",
    "MESSAGE_TYPES",
    "QUESTION_END",
    "QUESTION_START",
    "QUESTION_STATUSES",
    "REPORT_END",
    "REPORT_START",
    "RUN_ADDRESS_PREFIX",
    "RUN_STATUSES",
    "TASK_STATUSES",
    "WORKER_OUTCOMES",
    "MessageAddress",
    "OrchestrationError",
    "SettlementPlan",
    "WorkerQuestion",
    "WorkerReport",
    "classify_liveness",
    "deps_satisfied",
    "duration_seconds",
    "is_coordinator_address",
    "iso_after",
    "message_payload",
    "message_reaches",
    "new_id",
    "parse_message_address",
    "parse_worker_question",
    "parse_worker_report",
    "plan_settlement",
    "retry_due",
    "run_status_for",
    "split_worker_question",
    "split_worker_report",
    "valid_id",
]
