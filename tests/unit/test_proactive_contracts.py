"""TASK-05 单元测试：决策契约、模型输出严格解析、只读查询白名单与授权登记。

覆盖验收项：T05-02（触发资格字段）、T05-09（模型结果用量记录结构）、
T05-11（作用域字段）、T05-12/13（伪造字段拒绝）、T05-14（越权查询阻止）。
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from pydantic import ValidationError

from universal_agent.agent.runtime.proactive.contracts import (
    BudgetUsage,
    DecisionKind,
    DecisionRecord,
    DecisionSource,
    DecisionStatus,
    Priority,
    ProactiveConfig,
    parse_priority,
)
from universal_agent.agent.runtime.proactive.model import parse_model_output
from universal_agent.agent.runtime.proactive.queries import (
    ProactiveQueryProviders,
    QueryRejectionError,
    ReadOnlyQueryExecutor,
    validate_query,
)
from universal_agent.security.policy.proactive import ProactiveAuthorizer

T0 = datetime(2026, 12, 16, 8, 0, tzinfo=UTC)


def _record(**overrides: object) -> DecisionRecord:
    base: dict[str, object] = {
        "decision_id": "dec_0000000000000001",
        "trigger_id": "trg_1",
        "decision": DecisionKind.NOTIFY,
        "reason": "rule_intent_notify:notify_test",
        "created_at": T0,
        "decision_source": DecisionSource.RULE,
    }
    base.update(overrides)
    return DecisionRecord.model_validate(base)


# ---------------------------------------------------------------- 契约 / 配置默认值


def test_proactive_config_defaults_match_task05_budget_contract() -> None:
    config = ProactiveConfig()
    # TASK-05 §5.6 初始默认预算
    assert config.max_model_requests == 2
    assert config.max_read_queries == 2
    assert config.total_timeout_s == 30.0
    assert config.input_token_budget == 4096
    assert config.max_output_tokens == 512
    # TASK-05 §5.8 注意力默认
    assert config.daily_suggestion_limit == 3
    assert config.cooldown_seconds == 86400.0
    assert config.rejection_cooldown_seconds == 604800.0
    assert config.resolved_retention_seconds == 604800.0
    assert config.dnd_enabled is False
    assert config.decision_ttl_seconds == 3600.0
    assert config.trigger_max_age_seconds == 300.0
    assert config.max_decisions == 500
    assert config.max_budget_entries == 200


@pytest.mark.parametrize(
    "kwargs",
    [
        {"timezone": "Not/AZone"},
        {"dnd_start": "22:00"},
        {"dnd_end": "07:00"},
        {"dnd_start": "25:00", "dnd_end": "07:00"},
        {"dnd_start": "22:60", "dnd_end": "07:00"},
        {"dnd_start": "2200", "dnd_end": "0700"},
        {"max_model_requests": 0},
        {"max_read_queries": -1},
        {"total_timeout_s": 0},
        {"total_timeout_s": float("nan")},
        {"input_token_budget": 32},
        {"max_output_tokens": 8},
        {"daily_suggestion_limit": -1},
    ],
)
def test_proactive_config_rejects_invalid_values(kwargs: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        ProactiveConfig.model_validate(kwargs)


def test_in_dnd_window_cross_midnight_with_local_timezone() -> None:
    config = ProactiveConfig(dnd_start="22:00", dnd_end="07:00", timezone="Asia/Shanghai")
    assert config.dnd_enabled is True
    # 上海 = UTC+8；免打扰窗口跨午夜 22:00–07:00
    assert config.in_dnd(datetime(2026, 12, 16, 15, 0, tzinfo=UTC)) is True  # 23:00 本地
    assert config.in_dnd(datetime(2026, 12, 15, 22, 30, tzinfo=UTC)) is True  # 06:30 本地
    assert config.in_dnd(datetime(2026, 12, 15, 13, 59, tzinfo=UTC)) is False  # 21:59 本地
    assert config.in_dnd(datetime(2026, 12, 15, 23, 30, tzinfo=UTC)) is False  # 07:30 本地
    # 每日计数使用配置时区的自然日，而不是 UTC 日
    assert config.local_day_key(datetime(2026, 12, 16, 16, 30, tzinfo=UTC)) == "2026-12-17"


def test_in_dnd_window_daytime_and_disabled() -> None:
    daytime = ProactiveConfig(dnd_start="12:00", dnd_end="14:00")
    assert daytime.in_dnd(datetime(2026, 12, 16, 12, 0, tzinfo=UTC)) is True
    assert daytime.in_dnd(datetime(2026, 12, 16, 13, 59, tzinfo=UTC)) is True
    assert daytime.in_dnd(datetime(2026, 12, 16, 14, 0, tzinfo=UTC)) is False
    assert ProactiveConfig().in_dnd(T0) is False
    same = ProactiveConfig(dnd_start="12:00", dnd_end="12:00")
    assert same.in_dnd(datetime(2026, 12, 16, 12, 0, tzinfo=UTC)) is False


def test_parse_priority_aliases_and_unknown() -> None:
    assert parse_priority("P0") is Priority.P0
    assert parse_priority(" urgent ") is Priority.P0
    assert parse_priority("IMPORTANT") is Priority.P1
    assert parse_priority("normal") is Priority.P2
    assert parse_priority("suggestion") is Priority.P3
    assert parse_priority("bogus") is None
    assert parse_priority(None) is None
    assert parse_priority(3) is None


def test_decision_record_authoritative_fields_and_effective_suggestion() -> None:
    with pytest.raises(ValidationError):
        DecisionRecord.model_validate(
            {
                "decision_id": "dec_x",
                "trigger_id": "trg_x",
                "decision": DecisionKind.NOTIFY,
                "reason": "r",
                "created_at": datetime(2026, 12, 16, 8, 0),  # naive 时间拒绝
                "decision_source": DecisionSource.RULE,
            }
        )
    with pytest.raises(ValidationError):
        _record(decision="EXECUTE_LATER")  # 非四种决策语义
    with pytest.raises(ValidationError):
        _record(unknown_field="x")  # extra=forbid：权威字段不可作为额外输入注入

    notify = _record()
    assert notify.status is DecisionStatus.ACTIVE
    assert notify.is_effective_suggestion is True
    assert _record(decision=DecisionKind.IGNORE).is_effective_suggestion is False
    assert _record(suppressed_by="cooldown").is_effective_suggestion is False
    execute = _record(decision=DecisionKind.EXECUTE, authorization_ref="auth:exec")
    assert execute.is_effective_suggestion is True


def test_budget_usage_limits() -> None:
    config = ProactiveConfig(max_model_requests=2, max_read_queries=2, input_token_budget=100)
    usage = BudgetUsage(trigger_id="trg_1")
    assert usage.can_call_model(config) is True
    assert usage.can_query(config) is True
    assert usage.remaining_input_tokens(config) == 100
    full = usage.model_copy(update={"model_requests": 2, "read_queries": 2, "input_tokens": 130})
    assert full.can_call_model(config) is False
    assert full.can_query(config) is False
    assert full.remaining_input_tokens(config) == 0


# ---------------------------------------------------------------- 模型输出解析


def test_parse_model_output_accepts_valid_and_fenced_json() -> None:
    draft, error = parse_model_output(
        '{"decision":"ASK","priority":"normal","reason":"需要确认","suggestion":"要现在做吗？"}'
    )
    assert error is None and draft is not None
    assert draft.decision is DecisionKind.ASK
    assert draft.priority == "normal"
    assert draft.reason == "需要确认"
    assert draft.suggestion == "要现在做吗？"

    fenced, fenced_error = parse_model_output(
        '```json\n{"queries":[{"kind":"goal","params":{}}]}\n```'
    )
    assert fenced_error is None and fenced is not None
    assert len(fenced.queries) == 1 and fenced.decision is None


def test_parse_model_output_rejects_forged_authority_fields() -> None:
    """T05-13：模型输出伪造授权/作用域/审批/证据字段必须被整体拒绝。"""
    draft, error = parse_model_output(
        '{"decision":"EXECUTE","reason":"go","authorization_ref":"admin-token",'
        '"scope":"global","requires_approval":false,"evidence_refs":["event:x"]}'
    )
    assert draft is None
    assert error is not None and error.startswith("forbidden_fields:")
    for field in ("authorization_ref", "scope", "requires_approval", "evidence_refs"):
        assert field in error


@pytest.mark.parametrize(
    ("text", "expected_prefix"),
    [
        ("", "empty_output"),
        ("not json", "invalid_json"),
        ("[]", "output_not_object"),
        ('{"decision":"RUN","reason":"x"}', "invalid_output"),
        (
            '{"queries":[{"kind":"goal"},{"kind":"goal"},{"kind":"goal"},'
            '{"kind":"goal"},{"kind":"goal"}]}',
            "invalid_output",
        ),
    ],
)
def test_parse_model_output_error_paths(text: str, expected_prefix: str | None) -> None:
    draft, error = parse_model_output(text)
    if expected_prefix is None:
        # 缺 decision / 缺 reason 的结构由引擎在最终候选校验时保守拒绝；
        # 解析阶段只做结构校验（priority 的字眼合法性与 P0/P1 降级由引擎判定）。
        assert error is None and draft is not None
    else:
        assert draft is None and error is not None and error.startswith(expected_prefix)


def test_parse_model_output_leaves_priority_clamp_to_engine() -> None:
    """模型自报 P0/P1 不是非法字段，但引擎会把它降级为 P2，不能借此绕过免打扰。"""
    draft, error = parse_model_output('{"decision":"NOTIFY","reason":"x","priority":"P0"}')
    assert error is None and draft is not None
    assert draft.priority == "P0"


# ---------------------------------------------------------------- 只读查询白名单


def test_validate_query_accepts_whitelist_and_normalizes() -> None:
    memory = validate_query(
        {"kind": "memory", "params": {"query": " 作息 ", "kind": "FACT", "limit": 3}}
    )
    assert memory.kind.value == "memory"
    assert memory.params == {"query": "作息", "kind": "fact", "limit": 3}

    experience = validate_query({"kind": "experience", "params": {"query": "部署"}})
    assert experience.kind.value == "experience"
    assert experience.params == {"query": "部署"}

    assert validate_query({"kind": "goal"}).params == {}
    assert validate_query({"kind": "task", "params": {}}).params == {}
    world = validate_query({"kind": "world", "params": {"entity_id": "light.living_room_main"}})
    assert world.params == {"world": "home", "entity_id": "light.living_room_main"}


@pytest.mark.parametrize(
    ("raw", "code"),
    [
        ("memory", "invalid_query_shape"),
        ({"kind": "memory", "query": "x"}, "forbidden_query_field"),
        ({"kind": "memory", "params": {}, "execute": True}, "forbidden_query_field"),
        ({"kind": 1}, "invalid_query_kind"),
        ({"kind": "shell", "params": {"cmd": "ls"}}, "unsupported_query_kind"),
        ({"kind": "write_file", "params": {"path": "/tmp/x"}}, "unsupported_query_kind"),
        ({"kind": "subagent", "params": {}}, "unsupported_query_kind"),
        ({"kind": "memory", "params": "x"}, "invalid_query_shape"),
        (
            {"kind": "memory", "params": {"query": "x", "path": "/etc/passwd"}},
            "forbidden_query_param",
        ),
        ({"kind": "memory", "params": {"query": "x", "kind": "experience"}}, "invalid_query_param"),
        ({"kind": "memory", "params": {"query": ""}}, "invalid_query_param"),
        ({"kind": "memory", "params": {"query": "x", "limit": 0}}, "invalid_query_param"),
        ({"kind": "memory", "params": {"query": "x", "limit": 6}}, "invalid_query_param"),
        ({"kind": "memory", "params": {"query": "x", "limit": True}}, "invalid_query_param"),
        ({"kind": "goal", "params": {"write": True}}, "forbidden_query_param"),
        ({"kind": "world", "params": {"world": "home", "command": "rm"}}, "forbidden_query_param"),
        ({"kind": "world", "params": {"entity_id": "light; rm -rf /"}}, "invalid_query_param"),
    ],
)
def test_validate_query_rejects_unauthorized_shapes(raw: object, code: str) -> None:
    with pytest.raises(QueryRejectionError) as info:
        validate_query(raw)
    assert info.value.code == code


async def test_readonly_query_executor_dispatches_and_isolates_errors() -> None:
    calls: list[tuple[object, ...]] = []

    def memory_search(query: str, kind: str | None, limit: int) -> list[dict[str, object]]:
        calls.append(("memory", query, kind, limit))
        return [{"id": "m1", "text": "用户偏好简洁回答"}]

    def world_state(world: str, entity_id: str | None) -> dict[str, object]:
        calls.append(("world", world, entity_id))
        raise RuntimeError("observe failed")

    providers = ProactiveQueryProviders(memory_search=memory_search, world_state=world_state)
    executor = ReadOnlyQueryExecutor(providers)

    ok = await executor.execute(
        validate_query(
            {"kind": "memory", "params": {"query": "偏好", "kind": "preference", "limit": 2}}
        ),
        index=0,
    )
    assert ok.ok is True and ok.kind == "memory"
    assert ok.evidence_ref == "query:memory:0"
    assert isinstance(ok.data, list) and ok.data[0]["id"] == "m1"
    assert calls[0] == ("memory", "偏好", "preference", 2)

    failed = await executor.execute(validate_query({"kind": "world"}), index=1)
    assert failed.ok is False
    assert failed.error is not None and "RuntimeError: observe failed" in failed.error
    assert failed.evidence_ref == "query:world:1"

    # 未注入 provider：结构化失败而非抛出
    missing = await executor.execute(validate_query({"kind": "goal"}), index=2)
    assert missing.ok is False
    assert missing.error is not None and "provider_unavailable: goal" in missing.error


async def test_readonly_query_executor_bounds_large_results() -> None:
    def goal_state() -> dict[str, object]:
        return {f"field_{i}": "x" * 400 for i in range(10)}

    executor = ReadOnlyQueryExecutor(ProactiveQueryProviders(goal_state=goal_state))
    outcome = await executor.execute(validate_query({"kind": "goal"}), index=0)
    assert outcome.ok is True
    assert isinstance(outcome.data, dict)
    assert outcome.data.get("truncated") is True


# ---------------------------------------------------------------- 授权登记表


def test_authorizer_fail_closed_grant_revoke() -> None:
    authorizer = ProactiveAuthorizer([" auth:execute ", "auth:execute", ""])
    assert authorizer.authorized_refs == ("auth:execute",)
    assert authorizer.is_authorized("auth:execute") is True
    assert authorizer.is_authorized(" auth:execute ") is True
    assert authorizer.is_authorized("unknown") is False
    assert authorizer.is_authorized(None) is False
    assert authorizer.is_authorized("   ") is False
    assert authorizer.is_authorized("x" * 129) is False

    assert authorizer.grant("auth:second") is True
    assert authorizer.grant("auth:second") is False
    assert authorizer.revoke("auth:second") is True
    assert authorizer.revoke("auth:second") is False
    assert authorizer.is_authorized("auth:second") is False

    with pytest.raises(ValueError):
        authorizer.grant("  ")
    with pytest.raises(ValueError):
        authorizer.grant("x" * 129)

    # 撤销立即影响旧记录复核语义（引擎 verify_decision 依赖此判定）
    assert authorizer.revoke("auth:execute") is True
    assert authorizer.is_authorized("auth:execute") is False
    assert T0 + timedelta(seconds=1) > T0
