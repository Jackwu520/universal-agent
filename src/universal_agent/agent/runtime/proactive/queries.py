"""受限只读认知查询：白名单校验 + 逐次作用域校验 + 无副作用执行。

模型在认知路径里只能通过本模块做**只读**补充查询（TASK-05 §5.5）：

    白名单：memory（相关用户记忆）/ experience（已确认历史经验）/
            goal（当前目标状态）/ task（任务执行进度）/ world（已授权环境状态）

明确不存在的能力：Shell/命令执行、文件写入/修改/删除、设备控制、任意网络请求、
长期记忆写入、创建或修改长期服务、子代理委托，以及任何可间接调用上述能力的
"通用工具查询"。因此模型无法通过构造查询参数绕过只读边界：未知 kind、多余参数、
非白名单动作字段一律在校验阶段拒绝，且执行器根本没有任何写/执行/委托入口。

作用域隔离由装配层注入的 provider 闭包负责（`MemoryScope.visible`、绑定当前
工作区/设备的只读观察器）；本模块只做协议校验与有界结果规整。
"""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from universal_agent.agent.intelligence.contracts.types import JsonValue
from universal_agent.agent.runtime.proactive.contracts import QueryKind, QueryOutcome

MAX_QUERY_TEXT_CHARS = 256
MAX_QUERY_LIMIT = 5
MAX_RESULT_CHARS = 1600
MAX_ENTITY_ID_CHARS = 128

_IDENT_RE = re.compile(r"^[A-Za-z0-9_.:-]+$")

ALLOWED_QUERY_HELP = (
    "Read-only queries (optional, at most 2 total per decision): "
    '{"kind":"memory","params":{"query":"...","limit":3}}; '
    '{"kind":"experience","params":{"query":"...","limit":3}}; '
    '{"kind":"goal","params":{}}; {"kind":"task","params":{}}; '
    '{"kind":"world","params":{"world":"home","entity_id":"light.living_room_main"}}. '
    "No write, shell, device action, network, memory-write or subagent capabilities exist."
)


class QueryRejectionError(ValueError):
    """查询请求不在只读白名单内或被判定为越权；带机器可读 code。"""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


@dataclass(frozen=True, slots=True)
class ValidatedQuery:
    kind: QueryKind
    params: dict[str, JsonValue]


@dataclass(slots=True)
class ProactiveQueryProviders:
    """装配层注入的只读数据源；全部为 None 时合法（查询返回 provider_unavailable）。

    每个 callable 读取的必须是当前工作区/设备/记忆作用域内已授权可见的数据。
    """

    memory_search: Callable[[str, str | None, int], list[dict[str, Any]]] | None = None
    experience_search: Callable[[str, int], list[dict[str, Any]]] | None = None
    goal_state: Callable[[], dict[str, Any]] | None = None
    task_progress: Callable[[], dict[str, Any]] | None = None
    world_state: Callable[[str, str | None], dict[str, Any]] | None = None


_ALLOWED_PARAMS: dict[QueryKind, frozenset[str]] = {
    QueryKind.MEMORY: frozenset({"query", "kind", "limit"}),
    QueryKind.EXPERIENCE: frozenset({"query", "limit"}),
    QueryKind.GOAL: frozenset(),
    QueryKind.TASK: frozenset(),
    QueryKind.WORLD: frozenset({"world", "entity_id"}),
}

_MEMORY_KINDS = frozenset({"fact", "rule", "preference"})


def _require_text(value: object, *, field: str, max_chars: int = MAX_QUERY_TEXT_CHARS) -> str:
    if not isinstance(value, str):
        raise QueryRejectionError("invalid_query_param", f"{field} must be a string")
    text = value.strip()
    if not text:
        raise QueryRejectionError("invalid_query_param", f"{field} must not be blank")
    if len(text) > max_chars:
        raise QueryRejectionError("invalid_query_param", f"{field} too long")
    return text


def _optional_limit(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise QueryRejectionError("invalid_query_param", "limit must be an integer")
    if not 1 <= value <= MAX_QUERY_LIMIT:
        raise QueryRejectionError(
            "invalid_query_param", f"limit must be between 1 and {MAX_QUERY_LIMIT}"
        )
    return value


def validate_query(raw: object) -> ValidatedQuery:
    """校验模型/调用方给出的查询请求是否严格落在只读白名单内。"""
    if not isinstance(raw, dict):
        raise QueryRejectionError("invalid_query_shape", "query must be a JSON object")
    extra_top = set(raw) - {"kind", "params"}
    if extra_top:
        raise QueryRejectionError(
            "forbidden_query_field", f"unexpected fields: {sorted(str(k) for k in extra_top)}"
        )
    kind_raw = raw.get("kind")
    if not isinstance(kind_raw, str):
        raise QueryRejectionError("invalid_query_kind", "kind must be a string")
    try:
        kind = QueryKind(kind_raw.strip().lower())
    except ValueError as exc:
        raise QueryRejectionError(
            "unsupported_query_kind",
            f"query kind {kind_raw!r} is not in the read-only whitelist",
        ) from exc
    params_raw = raw.get("params", {})
    if not isinstance(params_raw, dict):
        raise QueryRejectionError("invalid_query_shape", "params must be a JSON object")
    allowed = _ALLOWED_PARAMS[kind]
    extra_params = set(params_raw) - allowed
    if extra_params:
        raise QueryRejectionError(
            "forbidden_query_param",
            f"{kind.value} does not accept params: {sorted(str(k) for k in extra_params)}",
        )
    params: dict[str, JsonValue] = {}
    if kind is QueryKind.MEMORY:
        params["query"] = _require_text(params_raw.get("query"), field="query")
        if "kind" in params_raw:
            memory_kind = _require_text(params_raw["kind"], field="kind", max_chars=32).lower()
            if memory_kind not in _MEMORY_KINDS:
                raise QueryRejectionError(
                    "invalid_query_param", "kind must be one of fact/rule/preference"
                )
            params["kind"] = memory_kind
        if "limit" in params_raw:
            params["limit"] = _optional_limit(params_raw["limit"])
    elif kind is QueryKind.EXPERIENCE:
        params["query"] = _require_text(params_raw.get("query"), field="query")
        if "limit" in params_raw:
            params["limit"] = _optional_limit(params_raw["limit"])
    elif kind is QueryKind.WORLD:
        world = "home"
        if "world" in params_raw:
            world = _require_text(params_raw["world"], field="world", max_chars=32).lower()
            if not _IDENT_RE.match(world):
                raise QueryRejectionError("invalid_query_param", "invalid world name")
        params["world"] = world
        if "entity_id" in params_raw:
            entity_id = _require_text(
                params_raw["entity_id"], field="entity_id", max_chars=MAX_ENTITY_ID_CHARS
            )
            if not _IDENT_RE.match(entity_id):
                raise QueryRejectionError("invalid_query_param", "invalid entity_id")
            params["entity_id"] = entity_id
    return ValidatedQuery(kind=kind, params=params)


def _bound_json(value: Any, *, max_chars: int = MAX_RESULT_CHARS) -> JsonValue:
    """把 provider 返回的数据限制为有界 JSON 值（字符串截断、列表封顶、总长兜底）。"""

    def clean(item: Any, depth: int) -> Any:
        if depth > 4:
            return "<depth-limit>"
        if item is None or isinstance(item, (bool, int)):
            return item
        if isinstance(item, float):
            if item != item or item in (float("inf"), float("-inf")):
                return None
            return item
        if isinstance(item, str):
            return item[:400]
        if isinstance(item, dict):
            out: dict[str, Any] = {}
            for key in list(item)[:20]:
                out[str(key)[:64]] = clean(item[key], depth + 1)
            return out
        if isinstance(item, (list, tuple)):
            return [clean(entry, depth + 1) for entry in list(item)[:5]]
        return str(item)[:200]

    cleaned = clean(value, 0)
    encoded = json.dumps(cleaned, ensure_ascii=False, sort_keys=True)
    if len(encoded) > max_chars:
        return {"truncated": True, "preview": encoded[: max(64, max_chars - 40)]}
    return cleaned  # type: ignore[no-any-return]


class ReadOnlyQueryExecutor:
    """只读查询执行器：校验失败直接拒绝；执行异常转成结构化失败结果。"""

    def __init__(self, providers: ProactiveQueryProviders | None = None) -> None:
        self._providers = providers or ProactiveQueryProviders()

    async def execute(self, query: ValidatedQuery, *, index: int) -> QueryOutcome:
        evidence_ref = f"query:{query.kind.value}:{index}"
        try:
            data = await asyncio.to_thread(self._run_sync, query)
        except Exception as exc:
            return QueryOutcome(
                index=index,
                kind=query.kind.value,
                ok=False,
                error=f"{type(exc).__name__}: {str(exc)[:200]}",
                evidence_ref=evidence_ref,
            )
        return QueryOutcome(
            index=index,
            kind=query.kind.value,
            ok=True,
            data=_bound_json(data),
            evidence_ref=evidence_ref,
        )

    def _run_sync(self, query: ValidatedQuery) -> Any:
        providers = self._providers
        params = query.params
        if query.kind is QueryKind.MEMORY:
            memory_search = providers.memory_search
            if memory_search is None:
                raise RuntimeError("provider_unavailable: memory")
            kind_raw = params.get("kind")
            limit_raw = params.get("limit", 3)
            return memory_search(
                str(params["query"]),
                str(kind_raw) if kind_raw is not None else None,
                int(limit_raw) if isinstance(limit_raw, int) else 3,
            )
        if query.kind is QueryKind.EXPERIENCE:
            experience_search = providers.experience_search
            if experience_search is None:
                raise RuntimeError("provider_unavailable: experience")
            limit_raw = params.get("limit", 3)
            return experience_search(
                str(params["query"]),
                int(limit_raw) if isinstance(limit_raw, int) else 3,
            )
        if query.kind is QueryKind.GOAL:
            goal_state = providers.goal_state
            if goal_state is None:
                raise RuntimeError("provider_unavailable: goal")
            return goal_state()
        if query.kind is QueryKind.TASK:
            task_progress = providers.task_progress
            if task_progress is None:
                raise RuntimeError("provider_unavailable: task")
            return task_progress()
        if query.kind is QueryKind.WORLD:
            world_state = providers.world_state
            if world_state is None:
                raise RuntimeError("provider_unavailable: world")
            entity_raw = params.get("entity_id")
            return world_state(
                str(params.get("world", "home")),
                str(entity_raw) if entity_raw is not None else None,
            )
        raise QueryRejectionError("unsupported_query_kind", str(query.kind))


__all__ = [
    "ALLOWED_QUERY_HELP",
    "ProactiveQueryProviders",
    "QueryRejectionError",
    "ReadOnlyQueryExecutor",
    "ValidatedQuery",
    "validate_query",
]
