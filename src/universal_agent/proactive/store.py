"""Proactive 决策与注意力状态的持久化（原子写、有界保留、按触发幂等）。

权威布局（都在 `data_dir/proactive/` 下）：

- `decisions.json`：`DecisionRecord` 数组。`trigger_id` 是逻辑唯一键——同一触发
  重复消费不会追加第二条记录（见 `commit_decision`）。
- `state.json`：注意力/打扰控制状态（冷却时间、每日计数、用户拒绝/已解决键、
  每个触发的跨重启资源预算用量）。它与决策记录分开落盘：预算在模型调用**前**
  就要先扣减并落盘，这样崩溃重试/重启不会把单次预算无限重置。

**恢复语义**：引擎先提交决策记录（幂等），再由调度器把触发记录迁移到终态。
两者之间崩溃时触发仍为 `PENDING`；重启后重新消费同一触发会命中 `trigger_id`
已有决策，直接返回既有结果，不重复调模型、不重复占用每日额度。
"""

from __future__ import annotations

import json
import threading
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, TypeVar

from pydantic import Field, field_validator

from universal_agent.kernel.fs import atomic_write_text as _atomic_write_text
from universal_agent.model.types import StrictModel
from universal_agent.proactive.contracts import (
    BudgetUsage,
    DecisionClaim,
    DecisionClaimStatus,
    DecisionRecord,
    DecisionStatus,
)
from universal_agent.scheduler.contracts import to_utc

T = TypeVar("T")


class ProactiveStateError(RuntimeError):
    """持久化状态损坏（fail-closed：不静默丢弃用户决策历史）。"""


class ProactiveAttentionState(StrictModel):
    """注意力/冷却/每日额度/预算累计状态（可跨重启恢复）。"""

    cooldowns: dict[str, datetime] = Field(default_factory=dict)
    daily_suggestions: dict[str, int] = Field(default_factory=dict)
    daily_delegated: dict[str, int] = Field(default_factory=dict)
    daily_alerts: dict[str, int] = Field(default_factory=dict)
    rejected: dict[str, datetime] = Field(default_factory=dict)
    resolved: dict[str, datetime] = Field(default_factory=dict)
    budgets: dict[str, BudgetUsage] = Field(default_factory=dict)

    @field_validator(
        "cooldowns",
        "rejected",
        "resolved",
        mode="after",
    )
    @classmethod
    def _aware_maps(cls, value: dict[str, datetime]) -> dict[str, datetime]:
        return {key: to_utc(moment) for key, moment in value.items()}


class ProactiveStore:
    """决策记录 + 注意力状态的单进程单写者存储。"""

    def __init__(
        self,
        data_dir: Path,
        *,
        max_decisions: int = 500,
        max_budget_entries: int = 200,
        max_claims: int = 500,
    ) -> None:
        self._dir = Path(data_dir)
        self._decisions_path = self._dir / "decisions.json"
        self._state_path = self._dir / "state.json"
        self._claims_path = self._dir / "claims.json"
        self._max_decisions = max(1, max_decisions)
        self._max_budget_entries = max(1, max_budget_entries)
        self._max_claims = max(1, max_claims)
        self._lock = threading.RLock()
        self._loaded = False
        self._decisions: list[DecisionRecord] = []
        self._claims: list[DecisionClaim] = []
        self._state = ProactiveAttentionState()
        self.load_errors = 0

    @property
    def decisions_path(self) -> Path:
        return self._decisions_path

    @property
    def state_path(self) -> Path:
        return self._state_path

    @property
    def claims_path(self) -> Path:
        return self._claims_path

    # ------------------------------------------------------------ 读写

    def load(self) -> None:
        """强制从磁盘重读（新进程首次操作会自动调用；测试可显式模拟重启）。"""
        with self._lock:
            self._load_unlocked()

    def _ensure_loaded_unlocked(self) -> None:
        if not self._loaded:
            self._load_unlocked()

    def _load_unlocked(self) -> None:
        decisions: list[DecisionRecord] = []
        if self._decisions_path.exists():
            try:
                raw = json.loads(self._decisions_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError, UnicodeDecodeError) as exc:
                raise ProactiveStateError(f"invalid proactive decisions file: {exc}") from exc
            if not isinstance(raw, list):
                raise ProactiveStateError("proactive decisions file must contain a JSON array")
            for item in raw:
                try:
                    decisions.append(DecisionRecord.model_validate(item))
                except Exception:
                    # 单条损坏记录跳过并计数，不连带丢弃其余合法历史。
                    self.load_errors += 1
        claims: list[DecisionClaim] = []
        if self._claims_path.exists():
            try:
                raw_claims = json.loads(self._claims_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError, UnicodeDecodeError) as exc:
                raise ProactiveStateError(f"invalid proactive claims file: {exc}") from exc
            if not isinstance(raw_claims, list):
                raise ProactiveStateError("proactive claims file must contain a JSON array")
            for item in raw_claims:
                try:
                    claims.append(DecisionClaim.model_validate(item))
                except Exception:
                    # 单条损坏的认领记录跳过并计数，不连带丢弃其余历史。
                    self.load_errors += 1
        state = ProactiveAttentionState()
        if self._state_path.exists():
            try:
                raw_state = json.loads(self._state_path.read_text(encoding="utf-8"))
                state = ProactiveAttentionState.model_validate(raw_state)
            except Exception as exc:
                raise ProactiveStateError(f"invalid proactive state file: {exc}") from exc
        self._decisions = decisions
        self._claims = claims
        self._state = state
        self._loaded = True

    def _save_decisions_unlocked(self) -> None:
        payload = [record.model_dump(mode="json") for record in self._decisions]
        _atomic_write_text(
            self._decisions_path,
            json.dumps(payload, ensure_ascii=False, indent=2),
        )

    def _save_state_unlocked(self) -> None:
        _atomic_write_text(
            self._state_path,
            json.dumps(self._state.model_dump(mode="json"), ensure_ascii=False, indent=2),
        )

    def _save_claims_unlocked(self) -> None:
        payload = [claim.model_dump(mode="json") for claim in self._claims]
        _atomic_write_text(
            self._claims_path,
            json.dumps(payload, ensure_ascii=False, indent=2),
        )

    def _prune_claims_unlocked(self) -> None:
        """有界清理认领记录（FINAL-01：两级淘汰，不丢未完成任务的授权约束）。

        旧实现直接 `del self._claims[:overflow]` 盲删最旧记录，会让仍在运行的
        主动任务失去认领证明。改为两级：

        1. 优先淘汰**非 BOUND** 记录（BLOCKED 审计、已让渡/未提交的认领）——
           它们不对应可派发的活动授权；
        2. 仍超限才按最旧淘汰（可能含活跃 BOUND）。

        淘汰本身是安全的：任务自身持有归属标记（`UnifiedTask.links.
        proactive_claim_id`，随任务持久化、重启保持），记录只承载"当前证明"——
        证明被淘汰的任务再触发时，认领门会以明确原因保守拒绝（并按 task_id
        命中历史记录时自愈恢复归属），绝不会降级为无约束普通任务。存储仍
        有界（max_claims），不引入无限增长的历史。
        """
        overflow = len(self._claims) - self._max_claims
        if overflow <= 0:
            return
        passive_ids = {
            claim.claim_id
            for claim in self._claims
            if claim.status is not DecisionClaimStatus.BOUND
        }
        if passive_ids:
            drop = [c for c in self._claims if c.claim_id in passive_ids][:overflow]
            dropped = {c.claim_id for c in drop}
            self._claims = [c for c in self._claims if c.claim_id not in dropped]
            overflow -= len(drop)
        if overflow > 0:
            del self._claims[:overflow]

    def _prune_decisions_unlocked(self) -> None:
        overflow = len(self._decisions) - self._max_decisions
        if overflow > 0:
            del self._decisions[:overflow]

    def _prune_state_unlocked(self) -> None:
        # 每日计数只保留最近 14 天：只影响"今天是否超限"的判断，不会丢当前日账目。
        if len(self._state.daily_suggestions) > 14:
            keep = sorted(self._state.daily_suggestions)[-14:]
            self._state.daily_suggestions = {
                key: self._state.daily_suggestions[key] for key in keep
            }
        for name in ("daily_delegated", "daily_alerts"):
            mapping: dict[str, int] = getattr(self._state, name)
            if len(mapping) > 14:
                keep = sorted(mapping)[-14:]
                setattr(self._state, name, {key: mapping[key] for key in keep})
        # 时间戳映射：按时间保留最近 500 条（超出淘汰最旧）。
        for name in ("cooldowns", "rejected", "resolved"):
            mapping_ts: dict[str, datetime] = getattr(self._state, name)
            if len(mapping_ts) > 500:
                keep_ts = sorted(mapping_ts, key=lambda key: mapping_ts[key])[-500:]
                setattr(self._state, name, {key: mapping_ts[key] for key in keep_ts})
        budgets = self._state.budgets
        while len(budgets) > self._max_budget_entries:
            oldest = next(iter(budgets))
            del budgets[oldest]

    # ------------------------------------------------------------ 决策查询/提交

    def get_by_trigger(self, trigger_id: str) -> DecisionRecord | None:
        with self._lock:
            self._ensure_loaded_unlocked()
            for record in self._decisions:
                if record.trigger_id == trigger_id:
                    return record
            return None

    def get_decision(self, decision_id: str) -> DecisionRecord | None:
        with self._lock:
            self._ensure_loaded_unlocked()
            for record in self._decisions:
                if record.decision_id == decision_id:
                    return record
            return None

    def list_decisions(
        self,
        *,
        trigger_id: str | None = None,
        decision_of: str | None = None,
        status: DecisionStatus | None = None,
    ) -> list[DecisionRecord]:
        with self._lock:
            self._ensure_loaded_unlocked()
            result = list(self._decisions)
        if trigger_id is not None:
            result = [record for record in result if record.trigger_id == trigger_id]
        if decision_of is not None:
            result = [record for record in result if record.decision.value == decision_of]
        if status is not None:
            result = [record for record in result if record.status is status]
        return result

    def commit_decision(
        self,
        record: DecisionRecord,
        *,
        attention: Callable[[ProactiveAttentionState], None] | None = None,
    ) -> tuple[DecisionRecord, bool]:
        """幂等提交决策：`trigger_id` 已存在则返回既有记录（`created=False`）。

        `attention` 在同一把锁内更新冷却/每日计数，然后先落决策、再落状态。
        """
        with self._lock:
            self._ensure_loaded_unlocked()
            for existing in self._decisions:
                if existing.trigger_id == record.trigger_id:
                    return existing, False
            self._decisions.append(record)
            if attention is not None:
                attention(self._state)
                self._prune_state_unlocked()
            self._prune_decisions_unlocked()
            self._save_decisions_unlocked()
            if attention is not None:
                self._save_state_unlocked()
            return record, True

    def invalidate(
        self,
        decision_id: str,
        *,
        reason: str,
        at: datetime,
    ) -> DecisionRecord | None:
        """把决策标为 `STALE`（授权撤销/规则版本变化/过期）。已经是 STALE 则原样返回。"""
        with self._lock:
            self._ensure_loaded_unlocked()
            for index, record in enumerate(self._decisions):
                if record.decision_id != decision_id:
                    continue
                if record.status is DecisionStatus.STALE:
                    return record
                updated = record.model_copy(
                    update={
                        "status": DecisionStatus.STALE,
                        "stale_reason": reason[:256],
                        "stale_at": to_utc(at),
                    }
                )
                self._decisions[index] = updated
                self._save_decisions_unlocked()
                return updated
            return None

    # ------------------------------------------------------------ 决策认领关系（先落盘再建会话）

    def get_claim(self, trigger_id: str) -> DecisionClaim | None:
        with self._lock:
            self._ensure_loaded_unlocked()
            return next((c for c in self._claims if c.trigger_id == trigger_id), None)

    def get_claim_by_task(self, task_id: str) -> DecisionClaim | None:
        with self._lock:
            self._ensure_loaded_unlocked()
            return next((c for c in self._claims if c.task_id == task_id), None)

    def list_claims(self) -> list[DecisionClaim]:
        with self._lock:
            self._ensure_loaded_unlocked()
            return [claim.model_copy(deep=True) for claim in self._claims]

    def commit_claim(self, claim: DecisionClaim) -> tuple[DecisionClaim, bool]:
        """按 trigger_id 幂等认领：同一次触发只映射一个任务，不覆盖既有绑定。"""
        with self._lock:
            self._ensure_loaded_unlocked()
            for existing in self._claims:
                if existing.trigger_id == claim.trigger_id:
                    return existing, False
            self._claims.append(claim)
            self._prune_claims_unlocked()
            self._save_claims_unlocked()
            return claim, True

    def update_claim(
        self,
        trigger_id: str,
        *,
        status: DecisionClaimStatus | None = None,
        session_id: str | None = None,
        block_reason: str | None = None,
        required_version: str | None = None,
        at: datetime | None = None,
    ) -> DecisionClaim | None:
        """更新认领检查点；`BLOCKED` 只写原因，绝不删除任务或决策。"""
        with self._lock:
            self._ensure_loaded_unlocked()
            for index, claim in enumerate(self._claims):
                if claim.trigger_id != trigger_id:
                    continue
                patch: dict[str, Any] = {
                    "updated_at": to_utc(at) if at is not None else utc_now()
                }
                if status is not None:
                    patch["status"] = status
                if session_id is not None:
                    patch["session_id"] = session_id
                if block_reason is not None:
                    # 空串显式清空旧的阻断原因（从 BLOCKED 恢复为可执行认领时用）。
                    patch["block_reason"] = block_reason[:256] or None
                if required_version is not None:
                    patch["required_version"] = required_version
                updated = claim.model_copy(update=patch)
                self._claims[index] = updated
                self._save_claims_unlocked()
                return updated
            return None

    # ------------------------------------------------------------ 预算与注意力状态

    def get_budget(self, trigger_id: str) -> BudgetUsage:
        with self._lock:
            self._ensure_loaded_unlocked()
            existing = self._state.budgets.get(trigger_id)
            return existing if existing is not None else BudgetUsage(trigger_id=trigger_id)

    def add_budget(
        self,
        trigger_id: str,
        *,
        model_requests: int = 0,
        read_queries: int = 0,
        input_tokens: int = 0,
        output_tokens: int = 0,
        failure: str | None = None,
    ) -> BudgetUsage:
        """累计一次用量并立即落盘（崩溃/重启后预算不会重置）。"""
        with self._lock:
            self._ensure_loaded_unlocked()
            current = self._state.budgets.get(trigger_id) or BudgetUsage(trigger_id=trigger_id)
            failures = current.failures
            if failure is not None:
                failures = (*failures, failure[:300])[-5:]
            updated = current.model_copy(
                update={
                    "model_requests": current.model_requests + model_requests,
                    "read_queries": current.read_queries + read_queries,
                    "input_tokens": current.input_tokens + input_tokens,
                    "output_tokens": current.output_tokens + output_tokens,
                    "failures": failures,
                }
            )
            self._state.budgets[trigger_id] = updated
            self._prune_state_unlocked()
            self._save_state_unlocked()
            return updated

    def mutate_state(self, fn: Callable[[ProactiveAttentionState], T]) -> T:
        """在锁内读取/修改注意力状态并落盘；`fn` 抛错则不写盘。"""
        with self._lock:
            self._ensure_loaded_unlocked()
            result = fn(self._state)
            self._prune_state_unlocked()
            self._save_state_unlocked()
            return result

    def state_snapshot(self) -> ProactiveAttentionState:
        with self._lock:
            self._ensure_loaded_unlocked()
            return self._state.model_copy(deep=True)


def utc_now() -> datetime:
    return datetime.now(UTC)


__all__ = [
    "ProactiveAttentionState",
    "ProactiveStateError",
    "ProactiveStore",
    "utc_now",
]
