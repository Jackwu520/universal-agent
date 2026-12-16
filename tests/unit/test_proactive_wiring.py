"""TASK-05 单元测试：Settings 配置解析与装配辅助（共享/独立模型、只读 provider 边界）。

覆盖验收项：T05-09（主模型共享与独立配置）、T05-10（本地模型无自动云端回退的装配前提）、
T05-11（记忆/工作区作用域隔离）、T05-12（环境变量边界）。
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from fakes.fake_llm import FakeLlm
from universal_agent.agent.context.memory.providers.scope import MemoryScope
from universal_agent.agent.context.memory.providers.store import MemoryStore
from universal_agent.agent.intelligence.routing.registry import LlmRegistry, ModelSelection
from universal_agent.agent.kernel.exceptions.errors import ConfigError
from universal_agent.agent.runtime.proactive.model import ProactiveModelClient
from universal_agent.agent.runtime.proactive.queries import ProactiveQueryProviders
from universal_agent.extensions.worlds.home import MockHomeStore
from universal_agent.platform.bootstrap.proactive_wiring import (
    build_proactive_model_client,
    build_proactive_query_providers,
    proactive_config_from_settings,
    proactive_llm_env,
)
from universal_agent.platform.configuration.config import Settings

T0 = datetime(2026, 12, 16, 8, 0, tzinfo=UTC)


def _settings(tmp_path: Path, **overrides: object) -> Settings:
    base: dict[str, object] = {
        "workspace": tmp_path / "workspace",
        "env_file": tmp_path / ".env",
        "data_dir": tmp_path / "data",
        "skills_dir": tmp_path / "data" / "skills",
        "memory_file": tmp_path / "data" / "memory.jsonl",
    }
    base.update(overrides)
    return Settings(**base)  # type: ignore[arg-type]


# ---------------------------------------------------------------- Settings.load


def test_settings_load_proactive_defaults(tmp_path: Path) -> None:
    settings = Settings.load(workspace=tmp_path, env={}, dotenv=False)
    assert settings.proactive_enabled is True
    assert settings.proactive_max_model_requests == 2
    assert settings.proactive_max_read_queries == 2
    assert settings.proactive_total_timeout_s == 30.0
    assert settings.proactive_input_token_budget == 4096
    assert settings.proactive_max_output_tokens == 512
    assert settings.proactive_daily_suggestion_limit == 3
    assert settings.proactive_cooldown_s == 86400.0
    assert settings.proactive_rejection_cooldown_s == 604800.0
    assert settings.proactive_resolved_retention_s == 604800.0
    assert settings.proactive_dnd_start is None and settings.proactive_dnd_end is None
    assert settings.proactive_timezone == "UTC"
    assert settings.proactive_decision_ttl_s == 3600.0
    assert settings.proactive_trigger_max_age_s == 300.0
    assert settings.proactive_max_decisions == 500
    assert settings.proactive_max_budget_entries == 200
    assert settings.proactive_authorized_refs == ()
    assert settings.proactive_llm == {}


def test_settings_load_parses_proactive_env(tmp_path: Path) -> None:
    settings = Settings.load(
        workspace=tmp_path,
        dotenv=False,
        env={
            "UA_PROACTIVE_ENABLED": "off",
            "UA_PROACTIVE_MAX_MODEL_REQUESTS": "3",
            "UA_PROACTIVE_MAX_READ_QUERIES": "0",
            "UA_PROACTIVE_TOTAL_TIMEOUT_S": "12.5",
            "UA_PROACTIVE_INPUT_TOKEN_BUDGET": "2048",
            "UA_PROACTIVE_MAX_OUTPUT_TOKENS": "256",
            "UA_PROACTIVE_DAILY_SUGGESTION_LIMIT": "0",
            "UA_PROACTIVE_COOLDOWN_S": "0",
            "UA_PROACTIVE_REJECTION_COOLDOWN_S": "60",
            "UA_PROACTIVE_RESOLVED_RETENTION_S": "120",
            "UA_PROACTIVE_DND_START": "22:00",
            "UA_PROACTIVE_DND_END": "07:00",
            "UA_PROACTIVE_TIMEZONE": "Asia/Shanghai",
            "UA_PROACTIVE_DECISION_TTL_S": "600",
            "UA_PROACTIVE_TRIGGER_MAX_AGE_S": "30",
            "UA_PROACTIVE_MAX_DECISIONS": "12",
            "UA_PROACTIVE_MAX_BUDGET_ENTRIES": "9",
            "UA_PROACTIVE_AUTHORIZED_REFS": " auth:a, auth:b ,auth:a,,",
            "UA_PROACTIVE_LLM_MODEL": "qwen-local",
            "UA_PROACTIVE_LLM_PROVIDER": "ollama",
        },
    )
    assert settings.proactive_enabled is False
    assert settings.proactive_max_model_requests == 3
    assert settings.proactive_max_read_queries == 0
    assert settings.proactive_total_timeout_s == 12.5
    assert settings.proactive_input_token_budget == 2048
    assert settings.proactive_max_output_tokens == 256
    assert settings.proactive_daily_suggestion_limit == 0
    assert settings.proactive_cooldown_s == 0.0
    assert settings.proactive_rejection_cooldown_s == 60.0
    assert settings.proactive_resolved_retention_s == 120.0
    assert settings.proactive_dnd_start == "22:00"
    assert settings.proactive_dnd_end == "07:00"
    assert settings.proactive_timezone == "Asia/Shanghai"
    assert settings.proactive_decision_ttl_s == 600.0
    assert settings.proactive_trigger_max_age_s == 30.0
    assert settings.proactive_max_decisions == 12
    assert settings.proactive_max_budget_entries == 9
    assert settings.proactive_authorized_refs == ("auth:a", "auth:b")
    assert settings.proactive_llm == {
        "UA_PROACTIVE_LLM_MODEL": "qwen-local",
        "UA_PROACTIVE_LLM_PROVIDER": "ollama",
    }


def test_settings_load_accepts_enabled_toggle(tmp_path: Path) -> None:
    assert (
        Settings.load(
            workspace=tmp_path, env={"UA_PROACTIVE_ENABLED": "0"}, dotenv=False
        ).proactive_enabled
        is False
    )


@pytest.mark.parametrize(
    "env",
    [
        {"UA_PROACTIVE_MAX_MODEL_REQUESTS": "0"},
        {"UA_PROACTIVE_MAX_MODEL_REQUESTS": "abc"},
        {"UA_PROACTIVE_MAX_READ_QUERIES": "-1"},
        {"UA_PROACTIVE_TOTAL_TIMEOUT_S": "0"},
        {"UA_PROACTIVE_TOTAL_TIMEOUT_S": "nan"},
        {"UA_PROACTIVE_INPUT_TOKEN_BUDGET": "-5"},
        {"UA_PROACTIVE_MAX_OUTPUT_TOKENS": "0"},
        {"UA_PROACTIVE_DAILY_SUGGESTION_LIMIT": "-1"},
        {"UA_PROACTIVE_COOLDOWN_S": "-0.1"},
        {"UA_PROACTIVE_REJECTION_COOLDOWN_S": "inf"},
        {"UA_PROACTIVE_RESOLVED_RETENTION_S": "abc"},
        {"UA_PROACTIVE_DND_START": "22:00"},  # 缺少 END
        {"UA_PROACTIVE_DND_END": "07:00"},  # 缺少 START
        {"UA_PROACTIVE_DND_START": "25:00", "UA_PROACTIVE_DND_END": "07:00"},
        {"UA_PROACTIVE_DND_START": "22:00", "UA_PROACTIVE_DND_END": "0700"},
        {"UA_PROACTIVE_TIMEZONE": "Not/AZone"},
        {"UA_PROACTIVE_DECISION_TTL_S": "0"},
        {"UA_PROACTIVE_TRIGGER_MAX_AGE_S": "0"},
        {"UA_PROACTIVE_MAX_DECISIONS": "0"},
        {"UA_PROACTIVE_MAX_BUDGET_ENTRIES": "0"},
        {"UA_PROACTIVE_AUTHORIZED_REFS": "a" * 129},
    ],
)
def test_settings_load_rejects_invalid_proactive_env(tmp_path: Path, env: dict[str, str]) -> None:
    with pytest.raises(ConfigError):
        Settings.load(workspace=tmp_path, env=env, dotenv=False)


def test_proactive_config_from_settings_and_config_error(tmp_path: Path) -> None:
    settings = _settings(
        tmp_path,
        proactive_max_model_requests=3,
        proactive_dnd_start="22:00",
        proactive_dnd_end="07:00",
        proactive_cooldown_s=120.0,
    )
    config = proactive_config_from_settings(settings)
    assert config.max_model_requests == 3
    assert config.cooldown_seconds == 120.0
    assert config.dnd_start == "22:00" and config.dnd_end == "07:00"

    # Settings 可被直接构造出非法组合：装配函数必须转成 ConfigError 而不是裸 pydantic 错误
    with pytest.raises(ConfigError):
        proactive_config_from_settings(_settings(tmp_path, proactive_dnd_start="22:00"))
    with pytest.raises(ConfigError):
        proactive_config_from_settings(_settings(tmp_path, proactive_total_timeout_s=0.0))
    with pytest.raises(ConfigError):
        proactive_config_from_settings(_settings(tmp_path, proactive_timezone="Bad/Zone"))


# ---------------------------------------------------------------- 模型客户端装配


def test_proactive_llm_env_overrides_suffixes_only(tmp_path: Path) -> None:
    base = {
        "UA_LLM_BASE_URL": "https://gateway.example/v1",
        "UA_LLM_API_KEY": "key",
        "UA_LLM_MODEL": "main-model",
        "UA_LLM_SESSION_HEADER": "x-session",
    }
    settings = _settings(tmp_path, llm=base)
    assert proactive_llm_env(settings) is None

    independent = _settings(
        tmp_path,
        llm=base,
        proactive_llm={
            "UA_PROACTIVE_LLM_MODEL": "small-model",
            "UA_PROACTIVE_LLM_TIMEOUT": "5",
        },
    )
    env = proactive_llm_env(independent)
    assert env is not None
    assert env["UA_LLM_BASE_URL"] == base["UA_LLM_BASE_URL"]
    assert env["UA_LLM_API_KEY"] == "key"
    assert env["UA_LLM_SESSION_HEADER"] == "x-session"
    assert env["UA_LLM_MODEL"] == "small-model"
    assert env["UA_LLM_TIMEOUT"] == "5"
    # 原始 Settings 不被修改
    assert independent.llm["UA_LLM_MODEL"] == "main-model"


def test_model_client_defaults_to_shared_main_registry(tmp_path: Path) -> None:
    registry = LlmRegistry()
    registry.register(
        FakeLlm([]),
        name="main-provider",
        make_default=ModelSelection(provider="main-provider", model="main-model"),
    )
    settings = _settings(tmp_path)
    client = build_proactive_model_client(settings, registry)
    assert isinstance(client, ProactiveModelClient)
    assert client.provider == "main-provider"
    assert client.model == "main-model"
    assert client.is_local is False
    # 共享主模型不拥有主 registry：close 后主 registry 仍可用
    import asyncio

    asyncio.run(client.aclose())
    assert registry.default_selection.model == "main-model"


def test_model_client_independent_config_and_no_implicit_fallback(tmp_path: Path) -> None:
    main_registry = LlmRegistry()
    main_registry.register(
        FakeLlm([]),
        name="main-provider",
        make_default=ModelSelection(provider="main-provider", model="main-model"),
    )
    settings = _settings(
        tmp_path,
        llm={
            "UA_LLM_BASE_URL": "http://127.0.0.1:11434/v1",
            "UA_LLM_API_KEY": "local-key",
            "UA_LLM_MODEL": "main-model",
        },
        proactive_llm={
            "UA_PROACTIVE_LLM_PROVIDER": "ollama",
            "UA_PROACTIVE_LLM_MODEL": "qwen3-local",
        },
    )
    client = build_proactive_model_client(settings, main_registry)
    assert client.provider == "ollama"
    assert client.model == "qwen3-local"
    assert client.is_local is True  # provider 名含 ollama → 判定本地，无云端回退记录

    # 独立配置缺少必要 key 时启动即失败，不得偷偷回退到主模型
    broken = _settings(tmp_path, proactive_llm={"UA_PROACTIVE_LLM_MODEL": "only-model"})
    with pytest.raises(ConfigError):
        build_proactive_model_client(broken, main_registry)


# ---------------------------------------------------------------- 只读查询 provider 边界


def _write_goal_session(
    root: Path, session_id: str, *, created: datetime, goal: dict | None, clear: bool = False
) -> None:
    session_dir = root / session_id
    session_dir.mkdir(parents=True, exist_ok=True)
    (session_dir / "meta.json").write_text(
        json.dumps(
            {
                "session_id": session_id,
                "title": f"会话 {session_id}",
                "created": created.isoformat(),
                "cwd": None,
                "parent_session": None,
                "format_version": 1,
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    lines: list[str] = [json.dumps({"type": "message/user", "text": "不应进入目标摘要"})]
    if goal is not None:
        lines.append(
            json.dumps(
                {"type": "goal/change", "data": {"operation": "set", "goal": goal}},
                ensure_ascii=False,
            )
        )
    if clear:
        lines.append(json.dumps({"type": "goal/change", "data": {"operation": "clear"}}))
    (session_dir / "session.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")


def test_query_providers_respect_memory_scope_and_goal_boundaries(tmp_path: Path) -> None:
    memory = MemoryStore(tmp_path / "memory.jsonl")
    memory.remember("部署使用 uvicorn", kind="fact", scope="workspace")
    memory.remember("私密设备上的偏好", kind="fact", scope="device:other-device")
    memory.remember("另一个 profile 的事实", kind="fact", scope="profile:private")

    session_root = tmp_path / "sessions"
    goal = {
        "id": "goal_1",
        "objective": "完成 TASK-05 测试",
        "phase": "active",
        "rounds_started": 2,
        "max_rounds": 8,
        "blocker": None,
        "verification": {"state": "declared"},
    }
    _write_goal_session(session_root, "s_old", created=T0 - timedelta(hours=2), goal=None)
    _write_goal_session(session_root, "s_new", created=T0, goal=goal)
    _write_goal_session(
        session_root, "s_cleared", created=T0 - timedelta(minutes=5), goal=goal, clear=True
    )

    home = MockHomeStore()
    providers = build_proactive_query_providers(
        memory=memory,
        memory_scope=MemoryScope(device="local", profile="default"),
        session_root=session_root,
        home_observer=home.observe,
        exec_jobs=None,
    )
    assert isinstance(providers, ProactiveQueryProviders)

    # 记忆检索只返回当前工作区/设备/profile 可见记录
    assert providers.memory_search is not None
    visible = providers.memory_search("部署", None, 5)
    assert [item["text"] for item in visible] == ["部署使用 uvicorn"]
    assert providers.memory_search("私密", None, 5) == []
    assert providers.memory_search("profile", None, 5) == []

    # 目标/任务进度：只读有界摘要；clear 后不残留；不返回消息正文
    assert providers.goal_state is not None
    goals = providers.goal_state()
    assert goals["count"] == 1
    entry = goals["goals"][0]
    assert entry["session_id"] == "s_new"
    assert entry["objective"] == "完成 TASK-05 测试"
    assert "不应进入目标摘要" not in json.dumps(goals, ensure_ascii=False)

    assert providers.task_progress is not None
    tasks = providers.task_progress()
    assert tasks["count"] == 1
    assert tasks["tasks"][0]["rounds_started"] == 2
    assert tasks["running_shell_jobs"] == 0

    # 世界状态：仅支持的 home world，且只返回当前观察快照
    assert providers.world_state is not None
    home_state = providers.world_state("home", "light.living_room_main")
    assert home_state["available"] is True
    assert home_state["requested_entity_found"] is True
    assert all(item["entity_id"] == "light.living_room_main" for item in home_state["entities"])
    assert providers.world_state("cloud", None)["reason"] == "unsupported_world"

    no_observer = build_proactive_query_providers(
        memory=memory,
        memory_scope=MemoryScope(),
        session_root=session_root,
        home_observer=None,
    )
    assert no_observer.world_state is not None
    assert no_observer.world_state("home", None)["reason"] == "world_not_configured"

    def broken() -> object:
        raise RuntimeError("device unreachable")

    failing = build_proactive_query_providers(
        memory=memory,
        memory_scope=MemoryScope(),
        session_root=session_root,
        home_observer=broken,
    )
    assert failing.world_state is not None
    failed = failing.world_state("home", None)
    assert failed["available"] is False
    assert failed["reason"] == "observe_failed:RuntimeError"
