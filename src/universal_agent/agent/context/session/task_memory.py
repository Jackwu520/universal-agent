"""任务工作记忆：跨轮可恢复的任务事实、出处、版本与生命周期（Context 2.0）。

设计边界（与任务书一致）：

- **只存事实、出处、版本、相关性与不确定性**。主模型仍然自行决定方案、规划与行动；
  这里不提供行动禁令，也不改变权限、审批、重放守卫或完成核验。
- **日志是唯一事实源**。所有记录都是 `task/memory` 控制面事件，生命周期是
  `task/lifecycle`；内存里只有从事件折叠出来的投影，可随时按事件位置幂等重建。
  记录被替代或释放时不删除事件——历史版本仍可回查，只是默认不再作为当前事实注入。
- **权威性分层**：`author="user"`（用户原文抽取的约束）、`author="program"`
  （正式 Goal、验收条件、程序核验/工具结果）与 `author="model"`（模型补充的
  技术事实、决策理由、失败记录）。模型不能替代或撤销权威记录，也不能把未核验的
  自述标成已核验；冲突无法判定时两条都保留并标为分歧，由主模型或用户裁决。
- **任务归属**：正式任务用稳定的 Goal 标识（`goal-<goal_id>`），无 Goal 的持续任务
  按需建立轻量标识（`lt-<起始用户消息 seq>`），并持有对原始请求消息的引用。
  切换任务后只注入当前任务记录与用户显式共享的记录；归属不明的记录不自动混入。
- **释放**：任务核验通过、用户明确结束、取消或过期后写 `release`/`cancel`/`expire`
  生命周期事件；投影不再注入、检索默认不可命中，但原始事件、用户文件与审计日志
  保留。重启后折叠结果一致，已释放任务不会自动复活。
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

from pydantic import Field

from universal_agent.agent.context.session.events import (
    SessionEvent,
    SessionEventType,
    TaskLifecycleData,
    TaskMemoryData,
)
from universal_agent.agent.context.session.log import SessionLog
from universal_agent.agent.intelligence.contracts.types import JsonValue, StrictModel
from universal_agent.agent.kernel.types.clock import Clock

# 记录类别的闭集。`plan` 一般由 Todo 投影承担，这里保留给需要引用的计划事实。
KINDS: frozenset[str] = frozenset(
    {
        "goal",
        "constraint",
        "decision",
        "fact",
        "evidence",
        "failure",
        "open_question",
        "progress",
        "artifact",
        "plan",
        "note",
    }
)

# 模型笔记允许写的类别：它是"带来源的陈述"，不是用户要求、授权或完成状态。
MODEL_KINDS: frozenset[str] = frozenset(
    {"fact", "decision", "failure", "open_question", "progress", "note", "artifact"}
)

# 只有这些来源的记录算权威来源：模型不能改写它们。
AUTHORITATIVE_AUTHORS: frozenset[str] = frozenset({"user", "program"})

# 任务终态（终态任务不再注入、默认不可召回，直到新任务建立）。
TERMINAL_STATUSES: frozenset[str] = frozenset({"completed", "cancelled", "released", "expired"})

# 判定"用户明确开启一个新任务"的表述。只用于轻量任务的边界；正式 Goal 由
# `update_goal` / `clear` 驱动，不靠措辞猜测。
_NEW_TASK_RE = re.compile(
    r"(?:^|[\n。；;！!，,]\s*)(?:新任务|换个任务|换一个任务|另一个任务|先做另一个|开始新任务)\s*(?:[:：，,])?"
)

# 约束抽取：只抽取用户原文里带明确硬约束措辞的句子，不改写、不引申。
_CONSTRAINT_MARKERS: tuple[str, ...] = (
    "必须",
    "不要",
    "不得",
    "禁止",
    "严禁",
    "只能",
    "不能",
    "一律",
    "务必",
    "不许",
    "不允许",
    "不可以",
    "别动",
    "保持",
    "改用",
    "改成",
    "使用",
)
# 需求句：无固定标记词也覆盖（"导出 JSON Lines 格式"），但不把疑问/寒暄当永久约束。
_REQUIREMENT_CUES: tuple[str, ...] = (
    *_CONSTRAINT_MARKERS,
    "改为",
    "改成",
    "改用",
    "换成",
    "换用",
    "替换为",
    "替换成",
    "取消",
    "作废",
    "废弃",
    "不再",
    "写到",
    "写入",
    "输出",
    "导出",
    "保存到",
    "保存为",
    "放到",
    "放在",
    "格式",
    "重写",
    "重新",
    "忽略",
    "移除",
    "删除",
    "要求",
    "保留",
    "采用",
)
# 明确变更信号（用于程序侧保守识别需求修订；语义不明时只标冲突/待确认，不删旧要求）。
_CHANGE_CUE_RE = re.compile(
    r"(改为|改成|改用|换成|换用|替换为|替换成|被替换|不再|作废|废弃|取消|不要再用|别再用|改回|重写为|由.{0,24}改为)"
)
# 只是讨论备选方案/假设/暂缓的表述：既不替代旧约束，也不登记成新的永久要求。
_DISCUSSION_SENTENCE_RE = re.compile(
    r"(在考虑|考虑要不要|考虑是否|只是讨论|仅是讨论|先讨论|只是问问|仅供参考|供参考|"
    r"备选方案|另一个方案|要不要.{0,24}(?:改|换|采用|变成)|"
    r"是否.{0,16}(?:改|换|采用|变成)|"
    r"(?:也许|或许|可能).{0,16}(?:改|换|采用|变成)|"
    r"(?:以后|将来|之后).{0,8}(?:可能|也许|或许|会).{0,8}(?:改|换|采用|变成)|"
    r"(?:如果|假如|假设|要是).{0,24}(?:改|换|采用|变成).{0,12}"
    r"(?:会怎样|怎么样|如何|会不会|好不好|行不行|有何影响|什么影响)|"
    r"(?:改|换|采用|变成).{0,12}(?:会怎样|怎么样|如何|会不会|好不好|行不行|有何影响|什么影响)|"
    r"待定)"
)
# 同句里重述“仍有效”的限制：带这些信号时只把含明确变更信号的分句当作变更对象，
# 避免重述条款与被替代对象的相似度把无关旧约束顶成替代目标。
_RESTATEMENT_CUE_RE = re.compile(r"(仍|仍然|依旧|继续|保持|照旧|不变|不受影响|其余|其它|其他)")
_CLAUSE_SPLIT_RE = re.compile(r"[，,]+")
_SENTENCE_SPLIT_RE = re.compile(r"[。；;！!？?\n]+")
_FRAMING_SENTENCE_RE = re.compile(
    r"^(第[0-9一二三四五六七八九十百零]+轮[^\n]{0,12}启动|最终目标[：:]|以下是[^\n]{0,40}(约束|要求|规则))"
)
# 轮次/条目编号前缀："第4轮需求修订："、"turn2.1 "、"R02S1.1 "。只用于判断句子正文，
# 记录里仍逐字保留完整原文。
_TURN_LABEL_RE = re.compile(
    r"^(?:第\s*[0-9一二三四五六七八九十百零]+\s*(?:轮|步|阶段)[^：:\n]{0,10}[：:]\s*"
    r"|[A-Za-z]*\d+[A-Za-z0-9]*(?:\.\d+)+\s+"
    r"|[A-Za-z]+\d+\s*[：:]\s*)"
)
# 叙述/例行进度句开头（"继续推进…"、"核对…确认没有越界写入…"）：整条消息保留原文
# 不代表每句都是永久约束；没有硬性要求信号的这类句子不占关键约束块。
_NARRATIVE_START_RE = re.compile(
    r"^(?:请|先|并|再|继续|独立|详细|逐一|逐项|认真|同时|然后|随后|最后)*\s*"
    r"(?:例行|核对|检查|确认|复核|核实|记录|登记|整理|推进|继续|执行|等待|汇总|跟进|汇报|查看|补充)"
)
# 硬性要求/变更信号：带这些词的句子即使以叙述动词开头也登记（例如"请重写…"、
# "错误或未完成的产物不能算通过"）。
_STRONG_REQUIREMENT_CUES: tuple[str, ...] = (
    "必须",
    "不得",
    "禁止",
    "严禁",
    "只能",
    "不能",
    "一律",
    "务必",
    "不许",
    "不允许",
    "不可以",
    "不要",
    "不再",
    "改为",
    "改成",
    "改用",
    "换成",
    "换用",
    "替换为",
    "替换成",
    "取消",
    "作废",
    "废弃",
    "重写",
    "删除",
    "移除",
    "忽略",
    "要求",
)
_COMPOSITE_SPLIT_RE = re.compile(r"[。；;\n]+")
_QUESTION_SENTENCE_RE = re.compile(
    r"^(为什么|怎么|如何|是否|能否|能不能|可否|要不要|是不是|有没有)"
)
_ASCII_TOKEN_RE = re.compile(r"[a-z][a-z0-9_./-]{1,}")
_CJK_RUN_RE = re.compile(r"[\u4e00-\u9fff]+")
_CHANGE_STOP_BIGRAMS: frozenset[str] = frozenset(
    {
        "改为",
        "改成",
        "改用",
        "换成",
        "换用",
        "不再",
        "作废",
        "废弃",
        "取消",
        "使用",
        "必须",
        "不要",
        "不得",
        "禁止",
        "严禁",
        "只能",
        "不能",
        "一律",
        "务必",
        "不许",
        "保持",
        "输出",
        "写到",
        "要求",
        "采用",
        "替换",
        "重写",
        "重新",
        "当前",
        "所有",
        "一条",
        "这个",
        "那个",
    }
)
_MAX_CONSTRAINTS_PER_MESSAGE = 24
_MAX_RECORD_TEXT = 600
_EVIDENCE_REF_RE = re.compile(r"^(?:seq:\d+|path:.+|R\d+)$")


class TaskMemoryError(ValueError):
    """任务记忆写入校验失败（参数非法、越权替代、证据地址无效）。"""


class SourceRef(StrictModel):
    """记录出处：可定位回原始事件/工具调用/文件，而不是一句无法核实的自述。"""

    type: str = "program"
    seq: int | None = None
    turn: int | None = None
    step: int | None = None
    tool_call_id: str | None = None
    tool: str | None = None
    path: str | None = None
    quote: str | None = None
    goal_id: str | None = None
    revision: int | None = None


class TaskRecord(StrictModel):
    """一条任务记录（折叠后的读模型）。"""

    id: str
    task_id: str
    kind: str
    text: str
    author: str = "program"  # user | program | model
    source: SourceRef = Field(default_factory=SourceRef)
    status: str = "active"  # active | superseded | retired | deprecated
    version: int = 1
    supersedes: list[str] = Field(default_factory=list)
    superseded_by: str | None = None
    depends_on: list[str] = Field(default_factory=list)
    evidence: list[str] = Field(default_factory=list)
    conflicts_with: list[str] = Field(default_factory=list)
    shared: bool = False
    verified: bool = False
    created_at: str | None = None

    @property
    def authoritative(self) -> bool:
        return self.author in AUTHORITATIVE_AUTHORS

    @property
    def current(self) -> bool:
        return self.status == "active"


@dataclass
class TaskSnapshot:
    """从事件流折叠出的任务记忆投影；`last_seq` 用于增量折叠缓存。"""

    current_task_id: str | None = None
    current_origin: str | None = None
    current_goal_id: str | None = None
    current_goal_revision: int | None = None
    current_source_seq: int | None = None
    current_status: str = "idle"
    records: dict[str, TaskRecord] = field(default_factory=dict)
    task_order: list[str] = field(default_factory=list)
    task_meta: dict[str, dict[str, Any]] = field(default_factory=dict)
    released: set[str] = field(default_factory=set)
    terminal: dict[str, str] = field(default_factory=dict)
    errors: int = 0
    lifecycle_events: int = 0
    last_seq: int = -1

    def task_records(self, task_id: str | None) -> list[TaskRecord]:
        return [record for record in self.records.values() if record.task_id == task_id]

    def active_records(
        self, task_id: str | None = None, *, include_shared: bool = True
    ) -> list[TaskRecord]:
        """默认注入集合：当前任务的生效记录 + 用户显式共享的生效记录。"""
        result: list[TaskRecord] = []
        for record in self.records.values():
            if not record.current:
                continue
            if record.task_id == task_id:
                result.append(record)
            elif include_shared and record.shared and record.task_id not in self.released:
                result.append(record)
        return result

    def current(self) -> bool:
        return (
            self.current_task_id is not None
            and self.current_status == "active"
            and self.current_task_id not in self.released
            and self.current_task_id not in self.terminal
        )


def fold_task_state(
    events: Sequence[SessionEvent], base: TaskSnapshot | None = None
) -> TaskSnapshot:
    """按事件顺序折叠任务状态。损坏或非法的控制面事件被跳过并计数，不放大成崩溃。"""
    snapshot = base if base is not None else TaskSnapshot()
    start = snapshot.last_seq + 1
    for event in events[start:]:
        snapshot.last_seq = event.seq
        if event.type is SessionEventType.TASK_LIFECYCLE:
            try:
                lifecycle = TaskLifecycleData.model_validate(event.data)
            except Exception:
                snapshot.errors += 1
                continue
            _apply_lifecycle(snapshot, lifecycle)
        elif event.type is SessionEventType.TASK_MEMORY:
            try:
                memory = TaskMemoryData.model_validate(event.data)
            except Exception:
                snapshot.errors += 1
                continue
            _apply_memory(snapshot, memory)
    return snapshot


def _apply_lifecycle(snapshot: TaskSnapshot, data: TaskLifecycleData) -> None:
    snapshot.lifecycle_events += 1
    op = data.operation
    task_id = data.task_id
    if not task_id:
        snapshot.errors += 1
        return
    if op in ("start", "switch"):
        previous = snapshot.current_task_id
        snapshot.current_task_id = task_id
        snapshot.current_origin = data.origin or "lightweight"
        snapshot.current_goal_id = data.goal_id
        snapshot.current_goal_revision = data.goal_revision
        snapshot.current_source_seq = data.source_seq
        snapshot.current_status = "active"
        if task_id not in snapshot.task_order:
            snapshot.task_order.append(task_id)
        meta = snapshot.task_meta.setdefault(task_id, {})
        meta.update(
            {
                "origin": snapshot.current_origin,
                "goal_id": data.goal_id,
                "goal_revision": data.goal_revision,
                "source_seq": data.source_seq,
                "reason": data.reason,
                "turn": data.turn,
            }
        )
        # 旧任务被切走即归档：它不再是当前任务，记录不会被注入新任务。
        if previous and previous != task_id and previous not in snapshot.terminal:
            snapshot.task_meta.setdefault(previous, {})["archived"] = True
    elif op == "bind_goal":
        # 轻量任务转正式 Goal：任务标识保持不变，记录延续，只是来源变为正式 Goal。
        if snapshot.current_task_id is None:
            snapshot.current_task_id = task_id
            snapshot.task_order.append(task_id)
        snapshot.current_origin = "goal"
        snapshot.current_goal_id = data.goal_id
        snapshot.current_goal_revision = data.goal_revision
        snapshot.current_status = "active"
        meta = snapshot.task_meta.setdefault(task_id, {})
        meta.update(
            {
                "origin": "goal",
                "goal_id": data.goal_id,
                "goal_revision": data.goal_revision,
            }
        )
    elif op == "pause":
        if snapshot.current_task_id == task_id:
            snapshot.current_status = "paused"
    elif op in ("resume", "start_resume"):
        if snapshot.current_task_id == task_id:
            snapshot.current_status = "active"
    elif op in ("complete", "cancel", "release", "expire"):
        status = {
            "complete": "completed",
            "cancel": "cancelled",
            "release": "released",
            "expire": "expired",
        }[op]
        snapshot.terminal[task_id] = status
        if op in ("complete", "cancel", "release", "expire"):
            snapshot.released.add(task_id)
        meta = snapshot.task_meta.setdefault(task_id, {})
        meta["terminal"] = status
        meta["reason"] = data.reason
        if snapshot.current_task_id == task_id:
            snapshot.current_status = status
        # 终态（核验完成 / 取消 / 释放 / 过期）释放临时正文、共享标记与关联：
        # 投影里不再保留正文（原始事件仍在审计日志里，可追溯），避免已释放正文经
        # 共享或跨任务路径回流；重启后按同一事件流折叠，结果一致且不会复活任务。
        if op in ("complete", "cancel", "release", "expire"):
            for rid in [rid for rid, rec in snapshot.records.items() if rec.task_id == task_id]:
                snapshot.records[rid] = snapshot.records[rid].model_copy(
                    update={"shared": False, "text": "", "status": "deprecated"}
                )
    elif op == "share":
        for record_id in data.record_ids:
            record = snapshot.records.get(record_id)
            if record is not None and record.task_id not in snapshot.released:
                snapshot.records[record_id] = record.model_copy(update={"shared": True})
    else:
        snapshot.errors += 1


def _apply_memory(snapshot: TaskSnapshot, data: TaskMemoryData) -> None:
    op = data.operation
    target = snapshot.records.get(data.record_id)
    if op == "retire":
        if target is None:
            snapshot.errors += 1
            return
        snapshot.records[data.record_id] = target.model_copy(update={"status": "retired"})
        return
    if op == "share":
        if target is None:
            snapshot.errors += 1
            return
        snapshot.records[data.record_id] = target.model_copy(update={"shared": True})
        return
    if op == "redact":
        # 释放时清空正文（仅保留定位元数据）；事件本身仍在审计日志里。
        if target is not None:
            snapshot.records[data.record_id] = target.model_copy(
                update={"status": "deprecated", "text": ""}
            )
        return
    if op not in ("put", "supersede", "conflict"):
        snapshot.errors += 1
        return

    supersedes = list(data.supersedes)
    records = snapshot.records
    if op == "supersede" and not supersedes:
        # 兼容：supersede 操作必须显式给出被替代记录；缺失时按 put 处理并记错误。
        snapshot.errors += 1
        return
    # 计算新版本：替代链上的最高版本 + 1。
    version = max(1, int(data.version))
    for old_id in supersedes:
        old = records.get(old_id)
        if old is None:
            continue
        version = max(version, old.version + 1)
        records[old_id] = old.model_copy(
            update={"status": "superseded", "superseded_by": data.record_id}
        )
    text = data.text[:_MAX_RECORD_TEXT]
    record = TaskRecord(
        id=data.record_id,
        task_id=data.task_id,
        kind=data.kind,
        text=text,
        author=data.author,
        source=SourceRef.model_validate(data.source) if data.source else SourceRef(),
        status="active",
        version=version,
        supersedes=supersedes,
        depends_on=list(data.depends_on),
        evidence=list(data.evidence),
        conflicts_with=list(data.conflicts_with),
        shared=bool(data.shared),
        verified=bool(data.verified) and data.author in AUTHORITATIVE_AUTHORS,
        created_at=data.created_at,
    )
    records[record.id] = record
    if record.task_id not in snapshot.task_order and record.task_id:
        snapshot.task_order.append(record.task_id)


@dataclass(frozen=True, slots=True)
class TaskBoundary:
    """一次 turn 开始时的任务归属判断结果。"""

    task_id: str | None
    changed: bool = False
    previous_task_id: str | None = None
    origin: str = "lightweight"
    goal_bound: bool = False
    started: bool = False


class TaskMemoryService:
    """任务工作记忆的唯一写入口；读侧通过 `snapshot` 投影。"""

    def __init__(self, log: SessionLog, clock: Clock, *, max_text_chars: int = _MAX_RECORD_TEXT):
        self._log = log
        self._clock = clock
        self._max_text = max(1, max_text_chars)
        self._snapshot = self._fold_from_events()
        self._last_diag_sig: tuple[Any, ...] | None = None

    # —— 投影 ——

    def _fold_from_events(self) -> TaskSnapshot:
        snapshot = TaskSnapshot()
        fold_task_state(self._log.events, snapshot)
        return snapshot

    @property
    def snapshot(self) -> TaskSnapshot:
        # 增量折叠：日志只追加，从上次 seq 之后继续即可。
        events = self._log.events
        if len(events) - 1 > self._snapshot.last_seq:
            fold_task_state(events, self._snapshot)
        return self._snapshot

    @property
    def current_task_id(self) -> str | None:
        snap = self.snapshot
        return snap.current_task_id if snap.current() else None

    # —— 写入辅助 ——

    def _now(self) -> str:
        return self._clock.now().isoformat()

    def _emit_lifecycle(self, **kwargs: Any) -> SessionEvent:
        return self._log.task_lifecycle(TaskLifecycleData(**kwargs))
        # 折叠在下次 snapshot 访问时增量完成。

    def _validate_evidence(self, evidence: list[str]) -> list[str]:
        cleaned: list[str] = []
        snap = self.snapshot
        for ref in evidence:
            ref = str(ref).strip()
            if not ref:
                continue
            if not _EVIDENCE_REF_RE.match(ref):
                raise TaskMemoryError(
                    f"证据引用不合法：{ref!r}（只接受 seq:<编号> / path:<路径> / R<记录号>）"
                )
            if ref.startswith("seq:"):
                try:
                    seq = int(ref[4:])
                except ValueError as exc:
                    raise TaskMemoryError(f"证据引用不合法：{ref!r}") from exc
                if seq < 0 or seq >= self._log.next_seq:
                    raise TaskMemoryError(f"证据引用指向不存在的事件：{ref!r}")
            elif ref.startswith("R") and ref not in snap.records:
                raise TaskMemoryError(f"证据引用指向不存在的记录：{ref!r}")
            elif ref.startswith("path:"):
                # 只接受工作区内的相对路径：拒绝绝对路径、盘符与 .. 上跳，
                # 防止模型凭空写出可越界读取/泄露主机目录的证据地址。
                rel = ref[5:].replace("\\", "/")
                parts = [part for part in rel.split("/") if part]
                if (
                    not rel
                    or rel.startswith("/")
                    or re.match(r"^[A-Za-z]:", rel)
                    or ".." in parts
                    or "\x00" in rel
                ):
                    raise TaskMemoryError(f"证据路径不合法（只接受工作区内相对路径）：{ref!r}")
            cleaned.append(ref)
        return cleaned

    def _write_record(
        self,
        *,
        task_id: str | None,
        kind: str,
        text: str,
        author: str,
        source: dict[str, JsonValue] | None = None,
        evidence: list[str] | None = None,
        depends_on: list[str] | None = None,
        conflicts_with: list[str] | None = None,
        supersedes: list[str] | None = None,
        shared: bool = False,
        verified: bool = False,
        turn: int | None = None,
        step: int | None = None,
        operation: str | None = None,
    ) -> TaskRecord:
        snap = self.snapshot
        task = task_id or snap.current_task_id
        if task is None:
            raise TaskMemoryError("当前没有归属任务，无法写入任务记忆")
        if task in snap.released:
            raise TaskMemoryError(f"任务 {task} 已释放，不再接受新记录")
        if author not in ("user", "program", "model"):
            raise TaskMemoryError(f"未知记录作者：{author!r}")
        if kind not in KINDS:
            raise TaskMemoryError(f"未知记录类别：{kind!r}")
        if author == "model" and kind not in MODEL_KINDS:
            raise TaskMemoryError(
                f"模型笔记不能写 {kind!r} 类记录：用户要求、正式目标与程序核验结果只由权威来源写入"
            )
        cleaned_text = (text or "").strip()
        if not cleaned_text:
            raise TaskMemoryError("记录正文不能为空")
        cleaned_text = cleaned_text[: self._max_text]
        evidence_list = self._validate_evidence(list(evidence or []))
        depends = list(depends_on or [])
        conflicts = list(conflicts_with or [])
        for ref in [*depends, *conflicts]:
            existing = snap.records.get(ref)
            if existing is None:
                raise TaskMemoryError(f"关联记录不存在：{ref!r}")
        if conflicts and author == "model":
            # 模型可以指出冲突，但冲突记录本身仍作为带来源的陈述保留。
            pass
        supersedes_list = [ref for ref in (supersedes or []) if ref]
        for old_id in supersedes_list:
            old = snap.records.get(old_id)
            if old is None:
                raise TaskMemoryError(f"被替代的记录不存在：{old_id!r}")
            if old.task_id != task and not old.shared:
                raise TaskMemoryError(f"不能替代其他任务的记录：{old_id!r}")
            if author == "model" and old.author in AUTHORITATIVE_AUTHORS:
                raise TaskMemoryError(
                    f"模型笔记不能替代权威记录 {old_id}（来源：{old.author}）。"
                    "如需更正，请把分歧写成带来源的陈述并保留原记录，或请用户明确修改。"
                )
            if not old.current:
                raise TaskMemoryError(f"记录 {old_id} 已不是当前版本，无法再次替代")
        if operation is None:
            operation = "supersede" if supersedes_list else ("conflict" if conflicts else "put")
        record_id = f"R{self._log.next_seq}"
        # 同一任务内完全相同的生效记录不重复登记（例如每轮重复抽取到同一句约束）。
        for existing in snap.records.values():
            if (
                existing.task_id == task
                and existing.current
                and existing.kind == kind
                and existing.text == cleaned_text
                and not supersedes_list
            ):
                return existing
        payload = TaskMemoryData(
            record_id=record_id,
            task_id=task,
            kind=kind,
            text=cleaned_text,
            author=author,
            source=dict(source or {}),
            status="active",
            version=1,
            supersedes=supersedes_list,
            depends_on=depends,
            evidence=evidence_list,
            conflicts_with=conflicts,
            shared=shared,
            verified=bool(verified) and author in AUTHORITATIVE_AUTHORS,
            operation=operation,
            turn=turn,
            step=step,
            created_at=self._now(),
        )
        self._log.task_memory(payload)
        return self.snapshot.records[record_id]

    # —— 程序侧登记 ——

    def begin_turn(
        self,
        *,
        turn: int,
        user_seq: int | None,
        user_text: str,
        goal: Any | None,
    ) -> TaskBoundary:
        """判断本轮任务归属并必要时开启新任务（或把轻量任务绑定到正式 Goal）。"""
        snap = self.snapshot
        current = snap.current_task_id
        active = snap.current()
        goal_active = _goal_is_active(goal)

        def _bound_to_goal(goal_id: str) -> bool:
            # 任务归属以绑定关系为准：既可能是 `goal-<id>`，也可能是由轻量任务
            # `bind_goal` 延续下来的原任务标识（任务书要求保留任务标识与已有记录）。
            return bool(
                active and snap.current_goal_id == goal_id and snap.current_origin == "goal"
            )

        if goal is not None and not goal_active:
            # 声明完成但尚未核验/待人工确认：任务归属保留，不因相位变成 complete 就
            # 开启新任务——否则下一轮用户一句“确认一下”会被当成一个无关的新任务。
            goal_id = str(getattr(goal, "id", "") or "")
            if _bound_to_goal(goal_id):
                verification = getattr(goal, "verification", None)
                state = str(getattr(verification, "state", "") or "").lower()
                if state != "verified":
                    self._refresh_goal_revision(goal_id, goal, task=current, turn=turn)
                    return TaskBoundary(task_id=current, origin="goal", goal_bound=True)

        if goal_active:
            goal_id = str(getattr(goal, "id", "") or "")
            goal_task = f"goal-{goal_id}"
            if _bound_to_goal(goal_id):
                self._refresh_goal_revision(goal_id, goal, task=current, turn=turn)
                return TaskBoundary(task_id=current, origin="goal", goal_bound=True)
            if active and snap.current_origin == "lightweight" and snap.current_goal_id is None:
                # 轻量任务转正式 Goal：保留任务标识与已有记录，只绑定目标。
                self._emit_lifecycle(
                    task_id=current or goal_task,
                    operation="bind_goal",
                    goal_id=goal_id,
                    goal_revision=getattr(goal, "revision", None),
                    previous_task_id=current,
                    origin="goal",
                    turn=turn,
                    source_seq=snap.current_source_seq,
                )
                return TaskBoundary(
                    task_id=current or goal_task,
                    previous_task_id=current,
                    origin="goal",
                    goal_bound=True,
                )
            previous = current
            if previous == goal_task:
                return TaskBoundary(task_id=goal_task, origin="goal", goal_bound=True)
            self._emit_lifecycle(
                task_id=goal_task,
                operation="start" if previous is None else "switch",
                reason="goal_active",
                previous_task_id=previous,
                goal_id=goal_id,
                goal_revision=getattr(goal, "revision", None),
                origin="goal",
                source_seq=user_seq,
                turn=turn,
            )
            return TaskBoundary(
                task_id=goal_task,
                changed=previous is not None and previous != goal_task,
                previous_task_id=previous,
                origin="goal",
                goal_bound=True,
                started=True,
            )

        # 无活动 Goal：正式任务已结束/清除，或继续/切换轻量任务。
        if active and snap.current_goal_id is None and snap.current_origin != "goal":
            if _is_new_task_signal(user_text):
                return self._start_lightweight(
                    turn=turn,
                    user_seq=user_seq,
                    previous=current,
                    reason="task_switch_signal",
                )
            return TaskBoundary(
                task_id=current,
                origin="lightweight",
                goal_bound=False,
            )

        # 没有活动任务，或旧任务已终态：开新的轻量任务。
        task_id = f"lt-{user_seq if user_seq is not None else self._log.next_seq}"
        if current == task_id and active:
            return TaskBoundary(task_id=task_id, origin="lightweight")
        return self._start_lightweight(
            turn=turn,
            user_seq=user_seq,
            previous=current,
            reason="previous_task_terminal"
            if current is not None and not active
            else "new_session_task",
        )

    def _refresh_goal_revision(
        self, goal_id: str, goal: Any, *, task: str | None, turn: int
    ) -> None:
        """同一 Goal 修订后（身份不变）：只更新跟踪的修订号，不新开任务、不丢记录。"""
        revision = getattr(goal, "revision", None)
        if revision is None or revision == self.snapshot.current_goal_revision:
            return
        self._emit_lifecycle(
            task_id=task or f"goal-{goal_id}",
            operation="bind_goal",
            goal_id=goal_id,
            goal_revision=revision,
            previous_task_id=task,
            origin="goal",
            turn=turn,
            source_seq=self.snapshot.current_source_seq,
        )

    def _start_lightweight(
        self,
        *,
        turn: int,
        user_seq: int | None,
        previous: str | None,
        reason: str,
    ) -> TaskBoundary:
        task_id = f"lt-{user_seq if user_seq is not None else self._log.next_seq}"
        if previous == task_id:
            return TaskBoundary(task_id=task_id, origin="lightweight")
        self._emit_lifecycle(
            task_id=task_id,
            operation="start" if previous is None else "switch",
            reason=reason,
            previous_task_id=previous,
            origin="lightweight",
            source_seq=user_seq,
            turn=turn,
        )
        snapshot = self.snapshot
        previous_active = (
            previous is not None and previous != task_id and previous not in snapshot.terminal
        )
        return TaskBoundary(
            task_id=task_id,
            changed=previous_active,
            previous_task_id=previous,
            origin="lightweight",
            started=True,
        )

    def archive_previous_messages(
        self,
        *,
        boundary_seq: int,
        previous_task_id: str | None,
        current_task_id: str | None,
        turn: int,
    ) -> bool:
        """任务切换时遮蔽旧任务的近期消息，防止旧指令经近期消息回流。

        只遮蔽当前仍可见（未被压缩/裁剪遮蔽）且 seq 小于边界消息的消息节点；
        写入一条 `context/trimmed`（reason=`task_boundary`）作为可回放的归档记录。
        摘要的隔离由 loop 按 `task_id` 过滤 compaction 事件完成。
        """
        from universal_agent.agent.context.session.events import SurfaceReplace
        from universal_agent.agent.context.session.surface import fold_surface_nodes

        nodes = [
            (seq, message)
            for seq, message in fold_surface_nodes(self._log.events)
            if seq < boundary_seq and message.role != "system"
        ]
        if not nodes:
            return False
        # 端点与 `loop._trimmed_range` 同口径：代替者节点（裁剪/摘要）的身份 seq 在日志末尾，
        # 用它当端点会得到非法区间；按它自己遮蔽的原始区间算。
        by_seq = {event.seq: event for event in self._log.events}
        starts: list[int] = []
        ends: list[int] = []
        for seq, _message in nodes:
            event = by_seq.get(seq)
            surface = event.surface if event is not None else None
            if isinstance(surface, SurfaceReplace):
                starts.append(surface.start_seq)
                ends.append(surface.end_seq)
            else:
                starts.append(seq)
                ends.append(seq)
        start_seq = min(starts)
        end_seq = max(ends)
        before_chars = sum(len(message.text) for _, message in nodes)
        note = (
            f"【任务边界】上一个任务（{previous_task_id}）的对话已归档（{len(nodes)} 条消息，约 "
            f"{before_chars} 字），不再作为当前任务（{current_task_id}）的指令。"
            "只有用户明确指定可共享的事实会继续可用；其余细节请用任务回查工具查看旧任务或重新询问用户。"
        )
        self._log.context_trimmed(
            start_seq=start_seq,
            end_seq=end_seq,
            before_chars=before_chars,
            units=len(nodes),
            reason="task_boundary",
            note=note,
        )
        return True

    def _active_user_constraints(self, task: str) -> list[TaskRecord]:
        return [
            record
            for record in self.snapshot.records.values()
            if record.task_id == task
            and record.current
            and record.kind == "constraint"
            and record.author == "user"
        ]

    def _write_user_constraint(
        self,
        *,
        task: str,
        sentence: str,
        user_seq: int | None,
        turn: int,
        supersedes: list[str] | None = None,
        conflicts_with: list[str] | None = None,
        source_type: str = "user_message",
        source_seq: int | None = None,
        quote: str | None = None,
    ) -> TaskRecord | None:
        try:
            return self._write_record(
                task_id=task,
                kind="constraint",
                text=sentence,
                author="user",
                source={
                    "type": source_type,
                    "seq": source_seq if source_seq is not None else user_seq,
                    "turn": turn,
                    "quote": (quote if quote is not None else sentence)[:200],
                },
                supersedes=list(supersedes or []),
                conflicts_with=list(conflicts_with or []),
                verified=True,
                turn=turn,
            )
        except TaskMemoryError:
            return None

    def register_user_constraints(
        self,
        user_text: str,
        *,
        user_seq: int | None,
        turn: int,
    ) -> list[TaskRecord]:
        """从用户原文抽取需求句并登记版本（逐字保留、不改写、可回查出处）。

        规则（任务书 01）：

        - 一条消息可含多个要求（句号/分号/换行/问号分隔），无固定标记词的需求句也能登记；
          疑问句与过短寒暄不登记为永久约束——完整消息仍在 Session 日志里可查。
        - 明确变更且与唯一旧约束有对象关联时完成替代；对历史复合记录只保留未涉及的
          其余条款并只替代相关部分。
        - 变更指向多条候选或关联不明时**不删除旧约束**，两条都保留并标分歧，同时写
          一条程序待确认记录；禁止按关键词批量删除旧要求。
        - 模型未调用 `task_note` 时也有这项保障；模型提出的语义关联走 `note()` 的
          原文/版本/作者/任务范围校验，不能冒充用户指令。
        """
        task = self.current_task_id
        if task is None:
            return []
        created: list[TaskRecord] = []
        existing = {record.text: record for record in self._active_user_constraints(task)}
        count = 0
        for raw_sentence in _SENTENCE_SPLIT_RE.split(user_text or ""):
            sentence = raw_sentence.strip(" \t\r-•*")
            if len(sentence) < 4 or len(sentence) > 300:
                continue
            if _QUESTION_SENTENCE_RE.search(sentence):
                continue
            # 框架句不是约束本身：以冒号结尾的清单引导句、轮次启动语、"最终目标"标题句。
            # 完整原文仍在 Session 日志可查，目标原文由任务状态单独展示，不占约束块。
            if sentence.endswith(("：", ":")):
                continue
            if _FRAMING_SENTENCE_RE.match(sentence):
                continue
            body = _TURN_LABEL_RE.sub("", sentence, count=1).strip()
            if not body:
                continue
            if not any(cue in body for cue in _REQUIREMENT_CUES):
                continue
            # 一条消息里的例行进度叙述（"第N轮：继续推进…"、"turn2.1 核对…确认没有
            # 越界写入…"）不是永久约束：原文仍在 Session 日志可查。仅在没有硬性要求
            # 信号时跳过，避免误删真正的多句/无固定标记词需求。
            if not any(cue in body for cue in _STRONG_REQUIREMENT_CUES) and (
                _NARRATIVE_START_RE.match(body)
                or any(word in body for word in ("然后", "接着", "随后"))
            ):
                continue
            if sentence in existing:
                continue
            if _DISCUSSION_SENTENCE_RE.search(sentence):
                # 讨论/假设/暂缓不替代旧约束；只转存同句中仍明确要执行的限制子句
                # （不含讨论或变更信号），其余内容仍在完整 Session 日志可查。
                for raw_clause in _CLAUSE_SPLIT_RE.split(sentence):
                    clause = raw_clause.strip(" \t\r-•*")
                    if len(clause) < 4 or len(clause) > 300:
                        continue
                    if _DISCUSSION_SENTENCE_RE.search(clause) or _CHANGE_CUE_RE.search(clause):
                        continue
                    if not any(cue in clause for cue in _STRONG_REQUIREMENT_CUES):
                        continue
                    if clause in existing:
                        continue
                    kept = self._write_user_constraint(
                        task=task, sentence=clause, user_seq=user_seq, turn=turn
                    )
                    if kept is not None:
                        existing[kept.text] = kept
                        created.append(kept)
                continue
            if count >= _MAX_CONSTRAINTS_PER_MESSAGE:
                break
            count += 1
            active = list(existing.values())
            change = _CHANGE_CUE_RE.search(sentence)
            supersedes: list[str] = []
            conflicts: list[str] = []
            basis = sentence
            if change and _RESTATEMENT_CUE_RE.search(sentence):
                change_clauses = [
                    piece.strip()
                    for piece in _CLAUSE_SPLIT_RE.split(sentence)
                    if piece.strip() and _CHANGE_CUE_RE.search(piece)
                ]
                if change_clauses:
                    basis = "，".join(change_clauses)
            if change:
                scored = _score_related_constraints(basis, active)
                if scored:
                    top_score = scored[0][0]
                    tops = [record for score, record in scored if score == top_score]
                    second = scored[1][0] if len(scored) > 1 else 0
                    if len(tops) == 1 and top_score >= 2 and top_score > second:
                        primary = tops[0]
                        if _is_composite_text(primary.text):
                            retained = _unrelated_composite_clauses(primary.text, basis)
                            for clause in retained:
                                kept = self._write_user_constraint(
                                    task=task,
                                    sentence=clause,
                                    user_seq=primary.source.seq,
                                    turn=turn,
                                    source_type="user_message_split",
                                    source_seq=primary.source.seq,
                                    quote=clause,
                                )
                                if kept is not None:
                                    created.append(kept)
                                    existing[kept.text] = kept
                        supersedes = [primary.id]
                    else:
                        conflicts = [record.id for _, record in scored[:4]]
                        pending = self._safe_write(
                            task_id=task,
                            kind="open_question",
                            text=(
                                "用户新要求可能变更了既有约束，但关联对象不唯一，需确认后保留/修订："
                                f"{sentence[:100]}（候选：{', '.join(conflicts)}）"
                            ),
                            author="program",
                            source={
                                "type": "revision_pending",
                                "seq": user_seq,
                                "turn": turn,
                            },
                            depends_on=conflicts,
                            turn=turn,
                        )
                        if pending is not None:
                            created.append(pending)
            record = self._write_user_constraint(
                task=task,
                sentence=sentence,
                user_seq=user_seq,
                turn=turn,
                supersedes=supersedes,
                conflicts_with=conflicts,
            )
            if record is None:
                continue
            for old_id in supersedes:
                stale_text = next(
                    (key for key, value in existing.items() if value.id == old_id), None
                )
                if stale_text is not None:
                    existing.pop(stale_text, None)
            existing[record.text] = record
            created.append(record)
        return created

    def register_turn_outcome(
        self,
        *,
        turn: int,
        reason: str,
        steps: int,
        error_code: str | None = None,
        error_message: str | None = None,
        done_todos: Sequence[str] = (),
        pending_todos: Sequence[str] = (),
        pending_side_effects: Sequence[str] = (),
        source_seq: int | None = None,
    ) -> list[TaskRecord]:
        """记录一次非正常结束（blocked/预算耗尽/异常/取消），供下次合法续跑可见。

        幂等：同一 turn 已登记过 turn_outcome 则不再重复写；取消只作记录，不触发
        自动续跑或重试未决副作用。
        """
        task = self.current_task_id
        if task is None:
            return []
        if reason in ("completed", "cancelled_by_user_soft"):
            return []
        snap = self.snapshot
        for existing in snap.records.values():
            if (
                existing.task_id == task
                and existing.source.type == "turn_outcome"
                and existing.source.turn == turn
            ):
                return []
        detail = f"{error_code}: {error_message}" if error_code or error_message else reason
        parts = [f"上次运行未正常结束（{reason}，第 {max(0, int(steps))} 步）：{detail}"]
        if done_todos:
            parts.append("已完成待办：" + "；".join(item[:60] for item in list(done_todos)[-6:]))
        if pending_todos:
            parts.append("待完成：" + "；".join(item[:60] for item in list(pending_todos)[:8]))
        if pending_side_effects:
            parts.append(
                "未决副作用（中断前无结果，重试前须先核实是否已生效）："
                + "、".join(sorted(set(pending_side_effects))[:8])
            )
        if reason == "aborted":
            parts.append("本次为取消/中止，不会自动续跑。")
        created: list[TaskRecord] = []
        outcome_record = self._safe_write(
            task_id=task,
            kind="progress",
            text="；".join(parts)[: self._max_text],
            author="program",
            source={
                "type": "turn_outcome",
                "seq": source_seq,
                "turn": turn,
            },
            evidence=[f"seq:{source_seq}"] if source_seq is not None else [],
            turn=turn,
        )
        if outcome_record is not None:
            created.append(outcome_record)
        if pending_side_effects:
            pending = self._safe_write(
                task_id=task,
                kind="open_question",
                text=(
                    "可能有未决副作用："
                    + "、".join(sorted(set(pending_side_effects))[:8])
                    + "（上次运行中断前未见对应结果；勿盲目重试，先读文件/状态核实）"
                ),
                author="program",
                source={
                    "type": "unresolved_side_effect",
                    "seq": source_seq,
                    "turn": turn,
                },
                depends_on=[outcome_record.id] if outcome_record is not None else [],
                turn=turn,
            )
            if pending is not None:
                created.append(pending)
        return created

    def sync_goal(self, goal: Any | None, *, turn: int | None = None) -> list[TaskRecord]:
        """把正式 Goal 的目标原文、验收条件与程序核验结果登记为权威记录。"""
        snap = self.snapshot
        task = snap.current_task_id
        if goal is None or task is None:
            return []
        if not _goal_is_active(goal):
            return []
        goal_id = str(getattr(goal, "id", "") or "")
        revision = int(getattr(goal, "revision", 0) or 0)
        if snap.current_goal_id not in (None, goal_id) and snap.current_origin == "lightweight":
            return []
        created: list[TaskRecord] = []
        objective = str(getattr(goal, "objective", "") or "").strip()
        if objective:
            existing = self._active_kind(task, "goal", author="program")
            if not existing:
                created.append(
                    self._write_record(
                        task_id=task,
                        kind="goal",
                        text=objective,
                        author="program",
                        source={
                            "type": "goal",
                            "goal_id": goal_id,
                            "revision": revision,
                            "quote": objective[:200],
                        },
                        verified=True,
                        turn=turn,
                    )
                )
            elif existing[0].text != objective[: self._max_text]:
                created.append(
                    self._write_record(
                        task_id=task,
                        kind="goal",
                        text=objective,
                        author="program",
                        source={
                            "type": "goal",
                            "goal_id": goal_id,
                            "revision": revision,
                            "quote": objective[:200],
                        },
                        supersedes=[existing[0].id],
                        verified=True,
                        turn=turn,
                    )
                )
        acceptance = getattr(goal, "acceptance", None)
        conditions = list(getattr(acceptance, "conditions", []) or []) if acceptance else []
        if conditions:
            rendered = "验收条件：" + "；".join(
                _render_condition(condition) for condition in conditions
            )
            version = int(getattr(acceptance, "version", 1) or 1)
            existing_acc = [
                rec
                for rec in self._active_kind(task, "constraint", author="program")
                if rec.source.type == "acceptance"
            ]
            if not existing_acc or existing_acc[0].text != rendered[: self._max_text]:
                created.append(
                    self._write_record(
                        task_id=task,
                        kind="constraint",
                        text=rendered,
                        author="program",
                        source={
                            "type": "acceptance",
                            "goal_id": goal_id,
                            "revision": version,
                            "turn": turn,
                        },
                        supersedes=[existing_acc[0].id] if existing_acc else [],
                        verified=True,
                        turn=turn,
                    )
                )
        verification = getattr(goal, "verification", None)
        state = str(getattr(verification, "state", "") or "") if verification else ""
        if verification is not None and state.endswith("verified"):
            detail = str(
                getattr(verification, "detail", "") or getattr(verification, "reason", "") or ""
            )
            existing_v = [
                rec
                for rec in self._active_kind(task, "evidence", author="program")
                if rec.source.type == "verification"
            ]
            if not existing_v:
                created.append(
                    self._write_record(
                        task_id=task,
                        kind="evidence",
                        text=f"目标核验通过：{detail or '程序核验'}"[: self._max_text],
                        author="program",
                        source={
                            "type": "verification",
                            "goal_id": goal_id,
                            "revision": revision,
                            "turn": turn,
                        },
                        verified=True,
                        turn=turn,
                    )
                )
        return created

    def register_tool_result(
        self,
        *,
        tool: str,
        tool_call_id: str,
        seq: int,
        is_error: bool,
        code: str | None,
        content: str,
        arguments: dict[str, Any] | None,
        turn: int,
        step: int,
    ) -> TaskRecord | None:
        """登记工具结果里的证据指针（失败记录、写入产物）；正文只留短摘要。"""
        task = self.current_task_id
        if task is None:
            return None
        args = arguments or {}
        if is_error:
            summary = " ".join((content or "").strip().split())[:160] or "工具返回错误"
            return self._safe_write(
                task_id=task,
                kind="failure",
                text=f"{tool} 失败（{code or 'TOOL_FAILED'}）：{summary}",
                author="program",
                source={
                    "type": "tool_result",
                    "seq": seq,
                    "tool": tool,
                    "tool_call_id": tool_call_id,
                    "turn": turn,
                    "step": step,
                },
                turn=turn,
                step=step,
            )
        path = args.get("path")
        if isinstance(path, str) and tool in ("write_file", "edit_file", "file_write", "file_edit"):
            return self._safe_write(
                task_id=task,
                kind="artifact",
                text=f"{tool} 写入/修改产物：{path}",
                author="program",
                source={
                    "type": "artifact",
                    "seq": seq,
                    "tool": tool,
                    "tool_call_id": tool_call_id,
                    "path": path,
                    "turn": turn,
                    "step": step,
                },
                evidence=[f"path:{path}"],
                verified=True,
                turn=turn,
                step=step,
            )
        command = args.get("command")
        if isinstance(command, str) and tool == "shell":
            lowered = command.lower()
            if any(
                marker in lowered
                for marker in ("pytest", "unittest", "python -m unittest", "npm test")
            ):
                first_line = next(
                    (line.strip() for line in (content or "").splitlines() if line.strip()),
                    "",
                )
                return self._safe_write(
                    task_id=task,
                    kind="evidence",
                    text=f"命令执行成功：{command[:100]}（{first_line[:100]}）",
                    author="program",
                    source={
                        "type": "tool_result",
                        "seq": seq,
                        "tool": tool,
                        "tool_call_id": tool_call_id,
                        "turn": turn,
                        "step": step,
                    },
                    evidence=[f"seq:{seq}"],
                    verified=True,
                    turn=turn,
                    step=step,
                )
        return None

    def note(
        self,
        *,
        action: str,
        kind: str = "fact",
        text: str = "",
        record_id: str | None = None,
        supersedes: list[str] | None = None,
        depends_on: list[str] | None = None,
        conflicts_with: list[str] | None = None,
        evidence: list[str] | None = None,
        task_id: str | None = None,
        turn: int | None = None,
        step: int | None = None,
    ) -> TaskRecord:
        """模型补充技术事实、决策理由与失败记录的唯一入口（带来源、不可改权威记录）。"""
        task = task_id or self.current_task_id
        if task is None:
            raise TaskMemoryError("当前没有归属任务，无法登记笔记")
        if action == "retire":
            if not record_id:
                raise TaskMemoryError("retire 需要 record_id")
            snap = self.snapshot
            target = snap.records.get(record_id)
            if target is None:
                raise TaskMemoryError(f"记录不存在：{record_id!r}")
            if target.task_id != task and not target.shared:
                raise TaskMemoryError("不能撤销其他任务的记录")
            if target.author in AUTHORITATIVE_AUTHORS:
                raise TaskMemoryError("模型笔记不能撤销用户原文或程序核验记录")
            if not target.current:
                return target
            self._log.task_memory(
                TaskMemoryData(
                    record_id=record_id,
                    task_id=target.task_id,
                    kind=target.kind,
                    text=target.text,
                    author="model",
                    status="retired",
                    version=target.version,
                    operation="retire",
                    turn=turn,
                    step=step,
                    created_at=self._now(),
                )
            )
            return self.snapshot.records[record_id]
        if action == "share":
            if not record_id:
                raise TaskMemoryError("share 需要 record_id")
            target = self.snapshot.records.get(record_id)
            if target is None:
                raise TaskMemoryError(f"记录不存在：{record_id!r}")
            self._log.task_memory(
                TaskMemoryData(
                    record_id=record_id,
                    task_id=target.task_id,
                    kind=target.kind,
                    text=target.text,
                    author="model",
                    shared=True,
                    version=target.version,
                    operation="share",
                    turn=turn,
                    step=step,
                    created_at=self._now(),
                )
            )
            return self.snapshot.records[record_id]
        if action not in ("put", "supersede", "conflict"):
            raise TaskMemoryError(f"未知笔记操作：{action!r}")
        if action == "supersede" and not supersedes:
            raise TaskMemoryError("supersede 需要 supersedes 列表")
        if action == "conflict" and not conflicts_with:
            raise TaskMemoryError("conflict 需要 conflicts_with 列表")
        if action == "supersede" and supersedes:
            snap = self.snapshot
            targets = [snap.records.get(ref) for ref in supersedes]
            if all(
                target is not None and target.author == "user" and target.kind == "constraint"
                for target in targets
            ):
                # 模型可以**提出**用户需求之间的语义替代关联，但必须由程序按用户
                # 原文事件校验（原文逐字、对象关联、版本更新、作者、任务范围）；
                # 校验通过后写入的仍是 user 权威来源记录，不是模型笔记。
                return self._apply_model_revision_proposal(
                    task=task,
                    text=text,
                    targets=[target for target in targets if target is not None],
                    evidence=list(evidence or []),
                    turn=turn,
                )
            if any(
                target is not None and target.author in AUTHORITATIVE_AUTHORS for target in targets
            ):
                raise TaskMemoryError(
                    "模型笔记不能替代权威记录（用户原文/程序核验）。"
                    "如需修订用户要求，请引用包含新要求的用户消息 seq 作为证据并提出关联；"
                    "不能撤销用户约束或程序核验记录。"
                )
        return self._write_record(
            task_id=task,
            kind=kind,
            text=text,
            author="model",
            source={
                "type": "model_note",
                "turn": turn,
                "step": step,
                "tool_call_id": "task_note" if turn is not None else None,
            },
            evidence=list(evidence or []),
            depends_on=list(depends_on or []),
            conflicts_with=list(conflicts_with or []),
            supersedes=list(supersedes or []),
            verified=False,
            turn=turn,
            step=step,
            operation=action,
        )

    # —— 模型提出、程序校验的用户需求修订 ——

    def _apply_model_revision_proposal(
        self,
        *,
        task: str,
        text: str,
        targets: list[TaskRecord],
        evidence: list[str],
        turn: int | None,
    ) -> TaskRecord:
        proposal = (text or "").strip()
        if not proposal:
            raise TaskMemoryError("修订提议必须写出要替代的用户要求原文")
        if len(proposal) < 4 or len(proposal) > 300:
            raise TaskMemoryError("修订提议正文长度不合法（应为用户原文中的一个要求句）")
        if any(not target.current for target in targets):
            raise TaskMemoryError("被替代的用户约束已不是当前版本，无法再次替代")
        if any(target.task_id != task for target in targets):
            raise TaskMemoryError("不能替代其他任务的用户约束")
        newer_seq: int | None = None
        newer_text = ""
        evidence_texts: list[str] = []
        for ref in evidence:
            raw = str(ref).strip()
            if not raw.startswith("seq:"):
                continue
            try:
                seq = int(raw[4:])
            except ValueError:
                continue
            event = next((item for item in self._log.events if item.seq == seq), None)
            if event is None or event.type is not SessionEventType.USER_MESSAGE:
                continue
            try:
                message_text = event.message().text or ""
            except Exception:
                continue
            if proposal not in message_text and _normalized(proposal) not in _normalized(
                message_text
            ):
                continue
            evidence_texts.append(message_text)
            if newer_seq is None or seq > newer_seq:
                newer_seq = seq
                newer_text = message_text
        if newer_seq is None:
            raise TaskMemoryError(
                "模型不能直接替代用户权威记录：需要 evidence 引用一条包含该要求原文、"
                "且晚于被替代记录的 user_message 事件（seq:<编号>）；"
                "或把分歧写成带来源的陈述保留原记录。"
            )
        new_text = proposal + "\n" + newer_text
        for target in targets:
            old_seq = target.source.seq
            if old_seq is not None and newer_seq <= old_seq:
                raise TaskMemoryError(
                    f"证据事件 seq:{newer_seq} 不晚于被替代记录 {target.id} 的出处 seq:{old_seq}"
                )
            related = any(
                _related_score(proposal, target.text) > 0 or _related_score(text, target.text) > 0
                for text in evidence_texts
            )
            if not related:
                raise TaskMemoryError(
                    f"修订要求与被替代记录 {target.id} 的对象无明确关联，不能按替代删除"
                )
        created_targets = [target.id for target in targets]
        if all(_is_composite_text(target.text) for target in targets):
            for target in targets:
                for clause in _unrelated_composite_clauses(target.text, new_text):
                    self._write_user_constraint(
                        task=task,
                        sentence=clause,
                        user_seq=target.source.seq,
                        turn=turn or 0,
                        source_type="user_message_split",
                        source_seq=target.source.seq,
                        quote=clause,
                    )
        record = self._write_record(
            task_id=task,
            kind="constraint",
            text=proposal,
            author="user",
            source={
                "type": "user_message",
                "seq": newer_seq,
                "turn": turn,
                "quote": proposal[:200],
            },
            supersedes=created_targets,
            verified=True,
            turn=turn,
        )
        return record

    def register_requirements_change(
        self,
        *,
        task_id: str,
        version: int,
        source_seq: int | None,
        normalized: str,
        reason: str = "",
        turn: int | None = None,
    ) -> TaskRecord | None:
        """正式任务书版本提升的程序投影：旧要求标作废、新版本可回查。

        由 loop 在观测到 requirements_version 上升时调用；author=program，
        不冒充用户原文，也不触碰长期记忆。旧约束保留为 superseded 记录。
        """
        snap = self.snapshot
        supersedes = [
            record.id
            for record in snap.records.values()
            if record.task_id == task_id
            and record.current
            and record.kind == "constraint"
            and record.author == "user"
        ]
        text = f"要求版本 v{version}（正式任务书变更）：{normalized[:240]}"
        try:
            return self._write_record(
                task_id=task_id,
                kind="constraint",
                text=text,
                author="program",
                source={
                    "type": "unified_task_amend",
                    "seq": source_seq,
                    "turn": turn,
                    "revision": version,
                    "quote": (reason or "brief amended")[:200],
                },
                supersedes=supersedes,
                verified=True,
                turn=turn,
            )
        except TaskMemoryError:
            return None

    # —— 生命周期 ——

    def bind_goal(self, goal: Any, *, turn: int | None = None) -> bool:
        snap = self.snapshot
        task = snap.current_task_id
        if task is None or goal is None or not _goal_is_active(goal):
            return False
        goal_id = str(getattr(goal, "id", "") or "")
        if snap.current_goal_id == goal_id and snap.current_origin == "goal":
            return False
        self._emit_lifecycle(
            task_id=task,
            operation="bind_goal",
            goal_id=goal_id,
            goal_revision=getattr(goal, "revision", None),
            previous_task_id=task,
            origin="goal",
            turn=turn,
        )
        return True

    def pause(self, reason: str = "user_pause", *, turn: int | None = None) -> bool:
        snap = self.snapshot
        if not snap.current():
            return False
        self._emit_lifecycle(
            task_id=snap.current_task_id or "",
            operation="pause",
            reason=reason,
            turn=turn,
        )
        return True

    def resume(self, *, turn: int | None = None) -> bool:
        snap = self.snapshot
        if snap.current_task_id is None or snap.current_status != "paused":
            return False
        self._emit_lifecycle(task_id=snap.current_task_id, operation="resume", turn=turn)
        return True

    def share_records(self, record_ids: list[str], *, task_id: str | None = None) -> int:
        """用户明确指定可共享事实：把这些记录标为可被其他任务引用。"""
        snap = self.snapshot
        task = task_id or snap.current_task_id
        if task is None:
            return 0
        valid = [rid for rid in record_ids if rid in snap.records]
        if not valid:
            return 0
        self._emit_lifecycle(
            task_id=task,
            operation="share",
            reason="user_shared_facts",
            record_ids=valid,
        )
        return len(valid)

    def finish(
        self,
        operation: str,
        *,
        reason: str | None = None,
        goal_verified: bool | None = None,
        turn: int | None = None,
    ) -> bool:
        """结束当前任务：complete / cancel / release / expire。"""
        snap = self.snapshot
        task = snap.current_task_id
        if task is None or task in snap.terminal:
            return False
        self._emit_lifecycle(
            task_id=task,
            operation=operation,
            reason=reason,
            goal_verified=goal_verified,
            turn=turn,
            origin=snap.current_origin,
            goal_id=snap.current_goal_id,
        )
        return True

    def expire_silent_lightweight(self, *, current_turn: int, ttl_turns: int) -> str | None:
        """清理长期静默的无 Goal 轻量任务（可解释的过期策略，不把单轮回复当结束）。

        连续 `ttl_turns` 轮没有新消息归属该任务时写 `expire`；返回值是被清理的任务 id。
        原始会话日志与用户文件保持不变，只是不再注入与默认可召回。
        """
        snap = self.snapshot
        task = snap.current_task_id
        if task is None or snap.current_origin != "lightweight" or not snap.current():
            return None
        meta = snap.task_meta.get(task, {})
        last_turn = meta.get("last_turn")
        if last_turn is None:
            meta["last_turn"] = current_turn
            return None
        if current_turn - int(last_turn) < ttl_turns:
            meta["last_turn"] = current_turn
            return None
        self._emit_lifecycle(
            task_id=task,
            operation="expire",
            reason=f"silent_lightweight_ttl_{ttl_turns}_turns",
            turn=current_turn,
        )
        return task

    def mark_turn_seen(self, turn: int) -> None:
        snap = self.snapshot
        task = snap.current_task_id
        if task is not None:
            snap.task_meta.setdefault(task, {})["last_turn"] = turn

    # —— 内部 ——

    def _active_kind(self, task: str, kind: str, *, author: str) -> list[TaskRecord]:
        return [
            record
            for record in self.snapshot.records.values()
            if record.task_id == task
            and record.current
            and record.kind == kind
            and record.author == author
        ]

    def _safe_write(self, **kwargs: Any) -> TaskRecord | None:
        try:
            return self._write_record(**kwargs)
        except TaskMemoryError:
            return None


def _goal_is_active(goal: Any | None) -> bool:
    if goal is None:
        return False
    finished = getattr(goal, "finished", None)
    if callable(finished):
        try:
            if finished():
                return False
        except Exception:
            pass
    phase = str(getattr(goal, "phase", "") or "")
    if phase.upper().endswith("COMPLETE"):
        return False
    if finished is True:
        return False
    return True


def _is_new_task_signal(user_text: str) -> bool:
    text = (user_text or "").strip()
    if not text:
        return False
    head = text[:60]
    return bool(_NEW_TASK_RE.search(head)) or head.startswith(("新任务", "换个任务", "另一个任务"))


def _normalized(text: str) -> str:
    return "".join((text or "").split())


def _object_tokens(text: str) -> set[str]:
    """需求对象词：ASCII 标识符/路径片段 + 去掉变更虚词后的中文二元组。

    只用于判断两条要求是否指向同一对象（辅助程序校验/歧义判定），不用于按关键词
    删除旧要求——删除只在“明确变更 + 唯一关联对象”或模型提议通过程序校验时发生。
    """
    tokens: set[str] = set()
    lowered = (text or "").lower()
    for match in _ASCII_TOKEN_RE.finditer(lowered):
        tokens.add(match.group(0))
    for run in _CJK_RUN_RE.findall(text or ""):
        if len(run) < 2:
            continue
        for index in range(len(run) - 1):
            bigram = run[index : index + 2]
            if bigram not in _CHANGE_STOP_BIGRAMS:
                tokens.add(bigram)
    return tokens


def _related_score(left: str, right: str) -> int:
    """对象关联强度：ASCII 标识符/路径片段权重 2，中文二元组权重 1。

    单个泛中文二元组（如"数据"）不足以让程序自动替代旧约束；至少要有具体标识符
    或两个以上共享二元组，才视为"明确指向同一对象"。
    """
    if _normalized(left) == _normalized(right):
        return 0
    shared = _object_tokens(left) & _object_tokens(right)
    return sum(2 if token.isascii() else 1 for token in shared)


def _score_related_constraints(
    sentence: str, constraints: Sequence[TaskRecord]
) -> list[tuple[int, TaskRecord]]:
    scored = [
        (score, record)
        for record in constraints
        if (score := _related_score(sentence, record.text)) > 0
    ]
    scored.sort(key=lambda item: (-item[0], item[1].id))
    return scored


def _is_composite_text(text: str) -> bool:
    return len([piece for piece in _COMPOSITE_SPLIT_RE.split(text or "") if piece.strip()]) > 1


def _unrelated_composite_clauses(old_text: str, new_sentence: str) -> list[str]:
    """历史复合记录中与本次变更无关的条款（保留，不随相关部分一起被替代）。"""
    clauses: list[str] = []
    for raw in _COMPOSITE_SPLIT_RE.split(old_text or ""):
        clause = raw.strip(" \t\r-•*")
        if len(clause) < 4 or len(clause) > 300:
            continue
        if _related_score(clause, new_sentence) >= 2:
            continue
        clauses.append(clause)
    return clauses


def _render_condition(condition: Any) -> str:
    kind = str(getattr(condition, "kind", "") or "")
    path = str(getattr(condition, "path", "") or "")
    if kind.upper().endswith("FILE_EXISTS"):
        return f"{path} 存在"
    if kind.upper().endswith("FILE_EQUALS"):
        return f"{path} 等于指定内容"
    if kind.upper().endswith("FILE_CONTAINS"):
        value = str(getattr(condition, "value", "") or "")[:40]
        return f"{path} 包含 {value!r}"
    return f"{kind} {path}"


__all__ = [
    "AUTHORITATIVE_AUTHORS",
    "KINDS",
    "MODEL_KINDS",
    "SourceRef",
    "TaskBoundary",
    "TaskMemoryError",
    "TaskMemoryService",
    "TaskRecord",
    "TaskSnapshot",
    "fold_task_state",
]
