"""Proactive Engine 的装配辅助：把 Settings 与运行时依赖转成引擎构造参数。

分层理由：`platform/bootstrap` 位于最高坐标，能同时看见配置（`platform/configuration`）、
调度/事件存储（`platform/infrastructure` / `platform/events`）、上下文存储
（`agent/context`）与运行时决策引擎（`agent/runtime/proactive`）。把装配代码放进
独立小模块而不是继续堆进 `application.py`，既避免组合根无边界膨胀，也让每个只读
provider 的边界（能看到哪些数据、是否绑定工作区/设备）集中可审。

**只读 provider 的边界**（TASK-05 §5.3 / §5.5）：

- `memory` / `experience`：只读当前 `MemoryScope.visible` 内的当前工作区记忆文件，
  且 `memory` 排除 `experience`（经历走独立入口，只返回已确认经历）；
- `goal` / `task`：只读本工作区 `data_dir/sessions` 下**最近有界的若干会话**日志里
  的 `goal/change` 快照（只抽目标摘要，不加载完整历史会话、不返回消息内容）；
- `world`：只读已装配的 home world 当前观察快照（同步观察在查询线程执行）；
- 所有 provider 只返回值摘要，真正的截断/大小上限由 `ReadOnlyQueryExecutor._bound_json`
  统一兜底；本模块不提供任何写/执行入口。
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from pathlib import Path
from typing import Any, cast

from pydantic import ValidationError

from universal_agent.agent.context.memory.providers.scope import MemoryScope
from universal_agent.agent.context.memory.providers.store import (
    MemoryKind,
    MemoryRecord,
    MemoryStore,
)
from universal_agent.agent.context.session.store import LOG_FILE, META_FILE, SessionMeta
from universal_agent.agent.intelligence.routing.registry import LlmRegistry
from universal_agent.agent.kernel.exceptions.errors import ConfigError
from universal_agent.agent.kernel.types.clock import Clock, SystemClock
from universal_agent.agent.runtime.proactive.contracts import (
    DecisionRecord,
    ProactiveConfig,
)
from universal_agent.agent.runtime.proactive.model import ProactiveModelClient
from universal_agent.agent.runtime.proactive.queries import (
    ProactiveQueryProviders,
    ReadOnlyQueryExecutor,
)
from universal_agent.agent.runtime.proactive.service import ProactiveEngine
from universal_agent.agent.runtime.proactive.store import ProactiveStore
from universal_agent.platform.configuration.config import Settings
from universal_agent.platform.events.contracts import TriggerRule
from universal_agent.platform.infrastructure.execution.handles import ExecRegistry
from universal_agent.platform.infrastructure.scheduler.store import SchedulerStore
from universal_agent.security.policy.proactive import ProactiveAuthorizer

_LOGGER = logging.getLogger(__name__)

# 只读目标摘要最多看最近几个会话，且每个会话最多扫多少行日志：避免一次查询
# 把整个 data_dir 的历史会话读进内存（TASK-05 §5.3 禁止无条件加载完整历史会话）。
_GOAL_MAX_SESSIONS = 5
_GOAL_MAX_LINES_PER_SESSION = 20_000


def proactive_config_from_settings(settings: Settings) -> ProactiveConfig:
    """把扁平的 Settings 字段收拢成 `ProactiveConfig`；范围非法时启动即失败。"""
    try:
        return ProactiveConfig(
            max_model_requests=settings.proactive_max_model_requests,
            max_read_queries=settings.proactive_max_read_queries,
            total_timeout_s=settings.proactive_total_timeout_s,
            input_token_budget=settings.proactive_input_token_budget,
            max_output_tokens=settings.proactive_max_output_tokens,
            daily_suggestion_limit=settings.proactive_daily_suggestion_limit,
            cooldown_seconds=settings.proactive_cooldown_s,
            rejection_cooldown_seconds=settings.proactive_rejection_cooldown_s,
            resolved_retention_seconds=settings.proactive_resolved_retention_s,
            dnd_start=settings.proactive_dnd_start,
            dnd_end=settings.proactive_dnd_end,
            timezone=settings.proactive_timezone,
            decision_ttl_seconds=settings.proactive_decision_ttl_s,
            trigger_max_age_seconds=settings.proactive_trigger_max_age_s,
            max_decisions=settings.proactive_max_decisions,
            max_budget_entries=settings.proactive_max_budget_entries,
        )
    except (ValidationError, ValueError) as exc:
        raise ConfigError(f"invalid proactive configuration: {exc}") from exc


def proactive_llm_env(settings: Settings) -> dict[str, str] | None:
    """独立的认知模型环境；未配置 `UA_PROACTIVE_LLM_*` 时返回 None（共享主模型）。

    独立配置以主 `UA_LLM_*` 为底，再叠加 `UA_PROACTIVE_LLM_*`（同名后缀覆盖）；
    因此可以只换模型，也可以整套指向另一个 Provider / 本地模型。
    """
    if not settings.proactive_llm:
        return None
    env = dict(settings.llm)
    for key, value in settings.proactive_llm.items():
        suffix = key[len("UA_PROACTIVE_LLM_") :]
        if suffix:
            env[f"UA_LLM_{suffix}"] = value
    return env


def build_proactive_model_client(
    settings: Settings,
    main_registry: LlmRegistry,
) -> ProactiveModelClient:
    """共享主模型（默认）或按 `UA_PROACTIVE_LLM_*` 建独立客户端（不自动回退主模型）。

    FIX-06：独立配置的 Proactive Registry 也必须挂到主 Runtime 的共享并发额度
    （`UA_LLM_MAX_PARALLEL`）上——`LlmRegistry.from_env` 默认自建一个独立
    `LlmConcurrency`，不接管的话主动认知会在 Runtime 总额度之外另开一路模型请求。
    attach 的是同一个额度对象：模型热更新（reload_llm 转交额度）后主链与主动链
    仍然共用一把闸门；关闭独立 Registry 只关闭它自己的适配器，不影响共享额度。
    vision 等本就独立的外部模型能力不在本轮改造范围。
    """
    independent = proactive_llm_env(settings)
    if independent is None:
        return ProactiveModelClient.for_main_registry(main_registry)
    registry = LlmRegistry.from_env(independent)
    registry.attach_concurrency(main_registry.concurrency)
    return ProactiveModelClient(registry, owns_registry=True)


def _record_view(record: MemoryRecord) -> dict[str, Any]:
    view: dict[str, Any] = {
        "id": record.id,
        "text": record.text,
        "kind": str(record.kind),
        "tags": list(record.tags),
    }
    if record.experience is not None:
        view["experience_type"] = str(record.experience.type)
    return view


def _session_goals(session_root: Path) -> list[dict[str, Any]]:
    """抽取最近若干会话的当前目标摘要（只读、有界、不返回对话内容）。"""
    if not session_root.exists():
        return []
    metas: list[SessionMeta] = []
    try:
        children = list(session_root.iterdir())
    except OSError:
        return []
    for child in children:
        meta_path = child / META_FILE
        if not child.is_dir() or not meta_path.exists():
            continue
        try:
            metas.append(SessionMeta.model_validate_json(meta_path.read_text(encoding="utf-8")))
        except (OSError, ValidationError, ValueError):
            continue
    metas.sort(key=lambda meta: meta.created, reverse=True)
    goals: list[dict[str, Any]] = []
    for meta in metas[:_GOAL_MAX_SESSIONS]:
        goal = _latest_goal_snapshot(session_root / meta.session_id / LOG_FILE)
        if goal is None:
            continue
        verification = goal.get("verification")
        state = verification.get("state") if isinstance(verification, dict) else None
        goals.append(
            {
                "session_id": meta.session_id,
                "title": meta.title,
                "goal_id": goal.get("id"),
                "objective": str(goal.get("objective") or "")[:300],
                "phase": goal.get("phase"),
                "rounds_started": goal.get("rounds_started"),
                "max_rounds": goal.get("max_rounds"),
                "blocker": goal.get("blocker"),
                "verification_state": state,
            }
        )
    return goals


def _latest_goal_snapshot(log_path: Path) -> dict[str, Any] | None:
    """读一条会话日志里最后一个 `goal/change` 快照；清空操作返回 None。"""
    if not log_path.exists():
        return None
    current: dict[str, Any] | None = None
    lines = 0
    try:
        with log_path.open("r", encoding="utf-8", errors="replace") as handle:
            for line in handle:
                lines += 1
                if lines > _GOAL_MAX_LINES_PER_SESSION:
                    break
                if '"goal/change"' not in line:
                    continue
                try:
                    event = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(event, dict):
                    continue
                data = event.get("data")
                if not isinstance(data, dict):
                    continue
                if data.get("operation") == "clear":
                    current = None
                    continue
                goal = data.get("goal")
                if isinstance(goal, dict):
                    current = goal
    except OSError:
        return None
    return current


def _home_snapshot_view(
    snapshot: object,
    *,
    entity_id: str | None,
) -> dict[str, Any]:
    dumped: Any
    if hasattr(snapshot, "model_dump"):
        dumped = snapshot.model_dump(mode="json")
    elif isinstance(snapshot, dict):
        dumped = snapshot
    else:
        return {"available": False, "reason": "unsupported_snapshot"}
    if not isinstance(dumped, dict):
        return {"available": False, "reason": "unsupported_snapshot"}
    raw_entities = dumped.get("entities")
    entities = raw_entities if isinstance(raw_entities, list) else []
    entity_count = len(entities)
    if entity_id is not None:
        selected = [
            item
            for item in entities
            if isinstance(item, dict) and item.get("entity_id") == entity_id
        ]
    else:
        selected = [item for item in entities if isinstance(item, dict)]
    result: dict[str, Any] = {
        "available": True,
        "revision": dumped.get("revision", 0),
        "entity_count": entity_count,
        "entities": selected[:5],
    }
    if entity_id is not None:
        result["requested_entity_found"] = bool(selected)
    return result


def build_proactive_query_providers(
    *,
    memory: MemoryStore,
    memory_scope: MemoryScope,
    session_root: Path,
    home_observer: Callable[[], Any] | None = None,
    exec_jobs: ExecRegistry | None = None,
) -> ProactiveQueryProviders:
    """构造受限只读查询的数据源闭包（全部绑定当前工作区/设备作用域）。"""

    def memory_search(query: str, kind: str | None, limit: int) -> list[dict[str, Any]]:
        records = memory.search(
            query,
            limit,
            kind=cast("MemoryKind | None", kind),
            scopes=memory_scope.visible,
            exclude=("experience",),
        )
        return [_record_view(record) for record in records]

    def experience_search(query: str, limit: int) -> list[dict[str, Any]]:
        records = memory.search_experiences(query, limit, scopes=memory_scope.visible)
        return [_record_view(record) for record in records]

    def goal_state() -> dict[str, Any]:
        goals = _session_goals(session_root)
        return {
            "goals": [
                {
                    "session_id": item["session_id"],
                    "title": item["title"],
                    "goal_id": item["goal_id"],
                    "objective": item["objective"],
                    "phase": item["phase"],
                    "blocker": item["blocker"],
                }
                for item in goals
            ],
            "count": len(goals),
        }

    def task_progress() -> dict[str, Any]:
        goals = _session_goals(session_root)
        running_jobs = len(exec_jobs.running()) if exec_jobs is not None else 0
        return {
            "tasks": [
                {
                    "session_id": item["session_id"],
                    "goal_id": item["goal_id"],
                    "phase": item["phase"],
                    "rounds_started": item["rounds_started"],
                    "max_rounds": item["max_rounds"],
                    "blocker": item["blocker"],
                    "verification_state": item["verification_state"],
                }
                for item in goals
            ],
            "count": len(goals),
            "running_shell_jobs": running_jobs,
        }

    def world_state(world: str, entity_id: str | None) -> dict[str, Any]:
        if world != "home":
            return {"world": world, "available": False, "reason": "unsupported_world"}
        if home_observer is None:
            return {"world": "home", "available": False, "reason": "world_not_configured"}
        try:
            snapshot = home_observer()
        except Exception as exc:
            return {
                "world": "home",
                "available": False,
                "reason": f"observe_failed:{type(exc).__name__}",
            }
        view = _home_snapshot_view(snapshot, entity_id=entity_id)
        view["world"] = "home"
        return view

    return ProactiveQueryProviders(
        memory_search=memory_search,
        experience_search=experience_search,
        goal_state=goal_state,
        task_progress=task_progress,
        world_state=world_state,
    )


def build_proactive_engine(
    *,
    settings: Settings,
    clock: Clock | None,
    registry: LlmRegistry,
    scheduler_store: SchedulerStore,
    rule_lookup: Callable[[str], TriggerRule | None] | None,
    memory: MemoryStore,
    memory_scope: MemoryScope,
    session_root: Path,
    home_observer: Callable[[], Any] | None = None,
    exec_jobs: ExecRegistry | None = None,
    fault_hook: Callable[[DecisionRecord], None] | None = None,
) -> ProactiveEngine | None:
    """按 Settings 装配 Proactive Engine；`proactive_enabled=False` 返回 None。"""
    if not settings.proactive_enabled:
        return None
    config = proactive_config_from_settings(settings)
    store = ProactiveStore(
        settings.data_dir / "proactive",
        max_decisions=config.max_decisions,
        max_budget_entries=config.max_budget_entries,
    )
    authorizer = ProactiveAuthorizer(settings.proactive_authorized_refs)
    providers = build_proactive_query_providers(
        memory=memory,
        memory_scope=memory_scope,
        session_root=session_root,
        home_observer=home_observer,
        exec_jobs=exec_jobs,
    )
    engine = ProactiveEngine(
        config=config,
        clock=clock or SystemClock(),
        store=store,
        trigger_store=scheduler_store,
        authorizer=authorizer,
        query_executor=ReadOnlyQueryExecutor(providers),
        model=build_proactive_model_client(settings, registry),
        rule_lookup=rule_lookup,
        schedule_lookup=scheduler_store.get_schedule,
        scope="local",
        workspace=str(settings.workspace),
        device_id=settings.device_id,
        fault_hook=fault_hook,
    )
    _LOGGER.info(
        "proactive engine configured: store=%s model=%s/%s",
        settings.data_dir / "proactive",
        engine.model.provider if engine.model is not None else "",
        engine.model.model if engine.model is not None else "",
    )
    return engine


__all__ = [
    "build_proactive_engine",
    "build_proactive_model_client",
    "build_proactive_query_providers",
    "proactive_config_from_settings",
    "proactive_llm_env",
]
