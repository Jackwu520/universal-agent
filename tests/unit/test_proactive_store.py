"""TASK-05 单元测试：Proactive 决策与注意力状态持久化（幂等/重启/损坏/有界）。"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from universal_agent.agent.runtime.proactive.contracts import (
    DecisionKind,
    DecisionRecord,
    DecisionSource,
    DecisionStatus,
)
from universal_agent.agent.runtime.proactive.store import (
    ProactiveAttentionState,
    ProactiveStateError,
    ProactiveStore,
)

T0 = datetime(2026, 12, 16, 8, 0, tzinfo=UTC)


def _record(
    trigger_id: str, *, decision_id: str | None = None, **overrides: object
) -> DecisionRecord:
    base: dict[str, object] = {
        "decision_id": decision_id or f"dec_{trigger_id}",
        "trigger_id": trigger_id,
        "decision": DecisionKind.NOTIFY,
        "reason": "rule_intent_notify:test",
        "created_at": T0,
        "expires_at": T0 + timedelta(hours=1),
        "decision_source": DecisionSource.RULE,
        "cooldown_key": "local:device:0:notify",
        "category": "notify",
    }
    base.update(overrides)
    return DecisionRecord.model_validate(base)


def test_commit_is_idempotent_per_trigger_and_persists_across_reload(tmp_path: Path) -> None:
    store = ProactiveStore(tmp_path / "proactive", max_decisions=10)
    attention_runs: list[str] = []

    def attention(state: ProactiveAttentionState) -> None:
        attention_runs.append("run")
        state.cooldowns["local:device:0:notify"] = T0
        state.daily_suggestions["2026-12-16"] = state.daily_suggestions.get("2026-12-16", 0) + 1

    first, created = store.commit_decision(_record("trg_1"), attention=attention)
    assert created is True and first.trigger_id == "trg_1"
    # 同一触发第二次提交：返回既有记录，attention 回调不重复执行（不重复占额度/冷却）
    second, created_again = store.commit_decision(
        _record("trg_1", decision_id="dec_other"), attention=attention
    )
    assert created_again is False
    assert second.decision_id == first.decision_id
    assert attention_runs == ["run"]
    assert len(store.list_decisions(trigger_id="trg_1")) == 1

    # 模拟重启：新实例从磁盘重读
    restarted = ProactiveStore(tmp_path / "proactive", max_decisions=10)
    reloaded = restarted.get_by_trigger("trg_1")
    assert reloaded is not None and reloaded.decision_id == first.decision_id
    assert restarted.get_decision(first.decision_id) is not None
    assert restarted.list_decisions(decision_of="NOTIFY") == [reloaded]
    state = restarted.state_snapshot()
    assert state.cooldowns["local:device:0:notify"] == T0
    assert state.daily_suggestions["2026-12-16"] == 1


def test_decision_files_layout_and_atomic_temp_cleanup(tmp_path: Path) -> None:
    base = tmp_path / "proactive"
    store = ProactiveStore(base)
    store.commit_decision(
        _record("trg_layout"),
        attention=lambda state: state.cooldowns.__setitem__("k", T0),
    )
    assert (base / "decisions.json").exists()
    assert (base / "state.json").exists()
    assert list(base.glob("*.tmp")) == []
    raw = json.loads((base / "decisions.json").read_text(encoding="utf-8"))
    assert isinstance(raw, list) and len(raw) == 1
    assert raw[0]["trigger_id"] == "trg_layout"
    assert raw[0]["status"] == "active"


def test_invalidate_marks_stale_and_is_idempotent(tmp_path: Path) -> None:
    path = tmp_path / "proactive"
    store = ProactiveStore(path)
    record = _record("trg_stale", decision=DecisionKind.EXECUTE, authorization_ref="auth:exec")
    store.commit_decision(record)

    updated = store.invalidate(
        record.decision_id, reason="authorization_revoked", at=T0 + timedelta(seconds=5)
    )
    assert updated is not None
    assert updated.status is DecisionStatus.STALE
    assert updated.stale_reason == "authorization_revoked"
    assert updated.stale_at == T0 + timedelta(seconds=5)
    # 已失效记录再次失效：保留第一次原因
    again = store.invalidate(record.decision_id, reason="expired", at=T0 + timedelta(seconds=9))
    assert again is not None and again.stale_reason == "authorization_revoked"
    assert store.invalidate("dec_missing", reason="x", at=T0) is None

    reloaded = ProactiveStore(path).get_decision(record.decision_id)
    assert reloaded is not None and reloaded.status is DecisionStatus.STALE
    assert ProactiveStore(path).list_decisions(status=DecisionStatus.STALE) == [reloaded]


def test_budget_accumulates_and_survives_restart(tmp_path: Path) -> None:
    path = tmp_path / "proactive"
    store = ProactiveStore(path)
    assert store.get_budget("trg_budget").model_requests == 0

    store.add_budget("trg_budget", model_requests=1, input_tokens=120)
    store.add_budget("trg_budget", read_queries=1)
    store.add_budget(
        "trg_budget", model_requests=1, input_tokens=30, output_tokens=40, failure="timeout"
    )
    usage = store.get_budget("trg_budget")
    assert usage.model_requests == 2
    assert usage.read_queries == 1
    assert usage.input_tokens == 150
    assert usage.output_tokens == 40
    assert usage.failures == ("timeout",)

    # 重启后预算不重置（不能靠重启刷新单次触发预算）
    restarted = ProactiveStore(path).get_budget("trg_budget")
    assert restarted.model_requests == 2
    assert restarted.read_queries == 1
    assert restarted.failures == ("timeout",)
    # 失败列表有界保留最近 5 条
    for i in range(8):
        store.add_budget("trg_budget", failure=f"f{i}")
    assert len(store.get_budget("trg_budget").failures) == 5


def test_bounded_retention_prunes_oldest_decisions_and_budgets(tmp_path: Path) -> None:
    path = tmp_path / "proactive"
    store = ProactiveStore(path, max_decisions=2, max_budget_entries=2)
    for index in range(3):
        store.commit_decision(_record(f"trg_{index}"))
    kept = [item.trigger_id for item in store.list_decisions()]
    assert kept == ["trg_1", "trg_2"], "超出上限时淘汰最旧决策，保留最近记录"

    for trigger_id in ("b1", "b2", "b3"):
        store.add_budget(trigger_id, model_requests=1)
    budgets = store.state_snapshot().budgets
    assert list(budgets) == ["b2", "b3"]


def test_corrupted_top_level_state_fails_closed(tmp_path: Path) -> None:
    base = tmp_path / "proactive"
    base.mkdir(parents=True)
    (base / "decisions.json").write_text("{not json", encoding="utf-8")
    with pytest.raises(ProactiveStateError):
        ProactiveStore(base).load()

    (base / "decisions.json").write_text('{"not": "a list"}', encoding="utf-8")
    with pytest.raises(ProactiveStateError):
        ProactiveStore(base).load()

    (base / "decisions.json").write_text("[]", encoding="utf-8")
    (base / "state.json").write_text('{"cooldowns": "broken"}', encoding="utf-8")
    with pytest.raises(ProactiveStateError):
        ProactiveStore(base).load()


def test_single_corrupted_decision_is_skipped_and_counted(tmp_path: Path) -> None:
    base = tmp_path / "proactive"
    base.mkdir(parents=True)
    valid = _record("trg_valid").model_dump(mode="json")
    (base / "decisions.json").write_text(
        json.dumps([valid, {"broken": True}], ensure_ascii=False),
        encoding="utf-8",
    )
    store = ProactiveStore(base)
    store.load()
    assert store.load_errors == 1
    assert [item.trigger_id for item in store.list_decisions()] == ["trg_valid"]
    assert store.get_by_trigger("trg_valid") is not None


def test_mutate_state_does_not_write_when_callback_raises(tmp_path: Path) -> None:
    path = tmp_path / "proactive"
    store = ProactiveStore(path)
    store.mutate_state(lambda state: state.cooldowns.__setitem__("initial", T0))

    def boom(_state: ProactiveAttentionState) -> None:
        raise RuntimeError("boom")

    with pytest.raises(RuntimeError):
        store.mutate_state(boom)
    state = ProactiveStore(path).state_snapshot()
    assert "initial" in state.cooldowns


def test_state_snapshot_returns_copy(tmp_path: Path) -> None:
    store = ProactiveStore(tmp_path / "proactive")
    store.mutate_state(lambda state: state.cooldowns.__setitem__("k", T0))
    snapshot = store.state_snapshot()
    snapshot.cooldowns.clear()
    assert "k" in store.state_snapshot().cooldowns
