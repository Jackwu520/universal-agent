"""真实模型主动认知决策场景（`pytest -m live`，默认不进 CI）。

验证 TASK-05 中只有真实模型/真实网关才会暴露的路径：

- `ProactiveModelClient.for_main_registry` 复用主 `LlmRegistry`（共享主模型）；
- 真实模型按受限提示返回结构化候选 JSON，经引擎校验后落盘决策记录；
- 记录真实 provider / model / 用量 / `model_trace`，不使用 `FakeLlm`；
- 重新加载持久化存储后按 `trigger_id` 恢复同一决策。

受控模型（`FakeLlm`）下的“信息不足→受限只读补充查询→最终决策”场景由
`tests/integration/test_proactive_engine.py::test_t05_05_insufficient_info_triggers_bounded_readonly_queries`
覆盖；本文件只放真实模型证据。
"""

from __future__ import annotations

import json
import os
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from universal_agent.agent.context.memory.providers.scope import MemoryScope
from universal_agent.agent.context.memory.providers.store import MemoryStore
from universal_agent.agent.intelligence.routing.registry import LlmRegistry
from universal_agent.agent.kernel.types.clock import SystemClock
from universal_agent.agent.runtime.proactive.contracts import (
    DecisionKind,
    DecisionSource,
    ProactiveConfig,
)
from universal_agent.agent.runtime.proactive.model import (
    ProactiveModelClient,
    infer_local_provider,
)
from universal_agent.agent.runtime.proactive.queries import ReadOnlyQueryExecutor
from universal_agent.agent.runtime.proactive.service import ProactiveEngine
from universal_agent.agent.runtime.proactive.store import ProactiveStore
from universal_agent.platform.bootstrap.proactive_wiring import (
    build_proactive_query_providers,
)
from universal_agent.platform.events.contracts import (
    ExternalEvent,
    RuleStatus,
    TriggerRule,
    build_event_trigger_record,
)
from universal_agent.platform.infrastructure.scheduler.contracts import TriggerStatus
from universal_agent.platform.infrastructure.scheduler.store import SchedulerStore
from universal_agent.security.policy.proactive import ProactiveAuthorizer

pytestmark = pytest.mark.live


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[2]


def _env_candidates() -> list[Path]:
    root = _repo_root()
    candidates: list[Path] = []
    configured = os.environ.get("UA_LIVE_ENV_FILE", "").strip()
    if configured:
        candidates.append(Path(configured))
    candidates.append(root / ".env")
    try:
        proc = subprocess.run(
            [
                "git",
                "-C",
                str(root),
                "rev-parse",
                "--path-format=absolute",
                "--git-common-dir",
            ],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        proc = None
    if proc is not None and proc.returncode == 0 and proc.stdout.strip():
        # worktree 场景：`.env` 通常落在主工作树根目录（被 .gitignore 排除）。
        candidates.append(Path(proc.stdout.strip()).parent / ".env")
    return candidates


def load_env() -> dict[str, str]:
    env = dict(os.environ)
    env_path = next((path for path in _env_candidates() if path.exists()), None)
    if env_path is None:
        pytest.skip(".env not found")
    for line in env_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        env.setdefault(key.strip(), value.strip())
    return env


async def test_t05_real_model_proactive_cognitive_decision(tmp_path: Path) -> None:
    """真实模型：事件触发进入模型认知路径，产生带真实用量的结构化决策并持久化。"""
    env = load_env()
    if not env.get("UA_LLM_BASE_URL") or not env.get("UA_LLM_MODEL"):
        pytest.skip("live LLM env not configured")

    registry = LlmRegistry.from_env(env)
    spec = registry.prepare()
    now = datetime.now(UTC)
    rule = TriggerRule(
        id="rule_live_cognitive",
        event_types=("device.offline",),
        sources=("home.mock",),
        subjects=None,
        condition=None,
        status=RuleStatus.ACTIVE,
        cooldown_seconds=0.0,
        intent="analyze_device_offline",
        intent_payload={
            "hint": "主卧智能门锁连续离线 10 分钟且电量仅剩 5%，判断是否需要立即提醒用户检查门锁安全"
        },
        service_ref=None,
        authorization_ref=None,
        version=1,
        created_at=now,
        updated_at=now,
    )
    event = ExternalEvent(
        event_id="evt_live_proactive_1",
        event_type="device.offline",
        source="home.mock",
        subject="lock.bedroom_main",
        occurred_at=now - timedelta(seconds=5),
        received_at=now - timedelta(seconds=5),
        scope="local",
        payload={
            "entity_id": "lock.bedroom_main",
            "name": "主卧智能门锁",
            "available": False,
            "battery": 5,
            "offline_minutes": 10,
            "reason": "network_timeout",
        },
    )
    trigger = build_event_trigger_record(event, rule, fired_at=now)
    trigger_store = SchedulerStore(
        tmp_path / "scheduler" / "schedules.json",
        tmp_path / "scheduler" / "triggers.json",
        clock=SystemClock(),
    )
    stored, created = trigger_store.record_trigger(trigger)
    assert created and stored.status is TriggerStatus.PENDING

    store = ProactiveStore(tmp_path / "proactive")
    memory = MemoryStore(tmp_path / "memory.jsonl")
    providers = build_proactive_query_providers(
        memory=memory,
        memory_scope=MemoryScope(device="live-dev", profile="default"),
        session_root=tmp_path / "sessions",
    )
    model_client = ProactiveModelClient.for_main_registry(registry)
    engine = ProactiveEngine(
        config=ProactiveConfig(total_timeout_s=90.0),
        clock=SystemClock(),
        store=store,
        trigger_store=trigger_store,
        authorizer=ProactiveAuthorizer(()),
        query_executor=ReadOnlyQueryExecutor(providers),
        model=model_client,
        rule_lookup=lambda rule_id: rule if rule_id == rule.id else None,
        schedule_lookup=trigger_store.get_schedule,
        scope="local",
        workspace="live-workspace",
        device_id="live-dev",
    )
    try:
        outcome = await engine.consume(trigger_store.get_trigger(trigger.id))
    finally:
        await model_client.aclose()
        await registry.aclose()

    assert outcome[0] is TriggerStatus.PROCESSED, outcome
    decision = store.get_by_trigger(trigger.id)
    assert decision is not None
    assert outcome[1] == f"decision:{decision.decision.value}:{decision.decision_id}"
    assert decision.decision_source is DecisionSource.MODEL
    assert decision.scope == "local"
    assert decision.authorization_ref is None
    assert decision.requires_approval is (decision.decision is DecisionKind.ASK)
    assert decision.category == "analyze_device_offline"
    assert f"trigger:{trigger.id}" in decision.evidence_refs
    assert "event:evt_live_proactive_1" in decision.evidence_refs
    assert "rule:rule_live_cognitive@v1" in decision.evidence_refs
    assert decision.reason.strip() != ""

    trace = decision.model_trace
    assert trace is not None
    assert trace.requests >= 1
    assert trace.requests <= 2, "模型调用次数不得超过默认单次触发预算"
    assert trace.input_tokens > 0
    assert trace.output_tokens > 0
    assert trace.provider == spec.provider
    assert trace.model == spec.model
    assert trace.local is infer_local_provider(spec.provider)

    # 真实模型必须给出可接受的结构化候选，而不是解析失败/调用失败后的保守 IGNORE。
    failure_notes = [
        note
        for note in decision.policy_notes
        if note.startswith(("invalid_model_output", "model_call_failed", "no_model_client"))
    ]
    assert failure_notes == [], (
        f"real model output rejected: policy_notes={decision.policy_notes} reason={decision.reason}"
    )

    # 落盘与恢复：重新加载存储后按同一 trigger_id 恢复同一决策。
    decisions_path = tmp_path / "proactive" / "decisions.json"
    raw = json.loads(decisions_path.read_text(encoding="utf-8"))
    assert [item["decision_id"] for item in raw] == [decision.decision_id]
    reloaded = ProactiveStore(tmp_path / "proactive")
    reloaded.load()
    persisted = reloaded.get_by_trigger(trigger.id)
    assert persisted is not None and persisted.decision_id == decision.decision_id
    assert reloaded.get_budget(trigger.id).model_requests == trace.requests
