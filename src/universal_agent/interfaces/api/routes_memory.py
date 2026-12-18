"""FE-04 记忆与经历产品化接口（只读查询 + 受控写入）。

全部复用 `MemoryStore`（同一份文件、同一套作用域/退役/经历状态机），不新建存储、
不改存储格式：

- 列表/详情/搜索一律按 `MemoryScope.visible` 过滤（工作区/私人作用域隔离）；
- 写操作只接受本机回环请求（与既有可信入口同口径，不等于身份鉴权）；
- 经历状态只能走 `confirm_experience` / `reject_experience`，新建一律为 candidate；
- 写回到指定 scope 时只允许写进当前可见集合，防止借 API 扩权。
"""

from __future__ import annotations

from typing import Any, Literal

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel, Field

from universal_agent.agent.context.memory.providers.scope import normalize_scope
from universal_agent.agent.context.memory.providers.store import (
    AppliesTo,
    Evidence,
    ExperienceMeta,
    MemoryForbidden,
    MemoryInactive,
    MemoryNotFound,
    MemoryRecord,
    MemoryScopeMismatch,
    MemoryStore,
    norm_list,
)
from universal_agent.interfaces.api.product_support import (
    ApiDeps,
    error_bad_request,
    feature_unavailable,
    require_loopback,
)
from universal_agent.interfaces.api.product_views import serialize_experience, serialize_memory

_MEMORY_KINDS = ("fact", "rule", "preference")
_EXPERIENCE_TYPES = ("solution", "procedure", "pitfall")
_EXPERIENCE_STATUSES = ("candidate", "confirmed", "rejected")


class MemoryCreate(BaseModel):
    text: str = Field(min_length=1, max_length=4_000)
    tags: list[str] = Field(default_factory=list, max_length=20)
    kind: Literal["fact", "rule", "preference"] = "fact"
    scope: str | None = Field(default=None, max_length=120)
    supersedes: str | None = Field(default=None, max_length=64)


class MemoryPatch(BaseModel):
    text: str | None = Field(default=None, max_length=4_000)
    tags: list[str] | None = Field(default=None, max_length=20)
    kind: Literal["fact", "rule", "preference"] | None = None


class AppliesToInput(BaseModel):
    tools: list[str] = Field(default_factory=list, max_length=30)
    worlds: list[str] = Field(default_factory=list, max_length=30)
    os: list[str] = Field(default_factory=list, max_length=30)
    paths: list[str] = Field(default_factory=list, max_length=30)


class ExperienceCreate(BaseModel):
    text: str = Field(min_length=1, max_length=4_000)
    type: Literal["solution", "procedure", "pitfall"]
    conditions: list[str] = Field(default_factory=list, max_length=20)
    applies_to: AppliesToInput | None = None
    observed: str = Field(default="", max_length=4_000)
    inference: str = Field(default="", max_length=4_000)
    tags: list[str] = Field(default_factory=list, max_length=20)
    scope: str | None = Field(default=None, max_length=120)


class ExperiencePatch(BaseModel):
    text: str | None = Field(default=None, max_length=4_000)
    type: Literal["solution", "procedure", "pitfall"] | None = None
    conditions: list[str] | None = Field(default=None, max_length=20)
    applies_to: AppliesToInput | None = None


def _apply_applies_to(raw: AppliesToInput) -> AppliesTo:
    return AppliesTo(
        tools=norm_list(raw.tools),
        worlds=norm_list(raw.worlds),
        os=norm_list(raw.os),
        paths=norm_list(raw.paths),
    )


def _memory_error(exc: Exception) -> HTTPException:
    if isinstance(exc, MemoryInactive):
        return HTTPException(
            status_code=409,
            detail={"code": "MEMORY_INACTIVE", "message": f"记录已退役或已被替代：{exc}"},
        )
    if isinstance(exc, MemoryForbidden):
        return HTTPException(
            status_code=403,
            detail={"code": "MEMORY_FORBIDDEN", "message": "记录不在当前可见作用域内"},
        )
    if isinstance(exc, MemoryNotFound):
        return HTTPException(
            status_code=404,
            detail={"code": "MEMORY_NOT_FOUND", "message": f"记录不存在：{exc}"},
        )
    if isinstance(exc, MemoryScopeMismatch):
        return HTTPException(
            status_code=409,
            detail={"code": "MEMORY_SCOPE_MISMATCH", "message": str(exc)},
        )
    if isinstance(exc, ValueError):
        return error_bad_request("MEMORY_INVALID", str(exc))
    if isinstance(exc, OSError):
        return HTTPException(
            status_code=500,
            detail={"code": "MEMORY_WRITE_FAILED", "message": f"记忆存储写入失败：{exc}"},
        )
    return error_bad_request("MEMORY_INVALID", str(exc))


def _visible_scopes(rt: Any) -> frozenset[str]:
    scope = getattr(rt, "_memory_scope", None)
    visible = getattr(scope, "visible", None)
    if isinstance(visible, (frozenset, set)):
        return frozenset(str(item) for item in visible)
    # 兜底：装配里没有 MemoryScope 时只暴露工作区/全局（不越权、不崩溃）。
    return frozenset({"global", "workspace"})


def _require_scope_visible(visible: frozenset[str], raw_scope: str) -> str:
    try:
        normalized = normalize_scope(raw_scope)
    except ValueError as exc:
        raise error_bad_request("MEMORY_INVALID_SCOPE", str(exc)) from exc
    if normalized not in visible:
        raise HTTPException(
            status_code=403,
            detail={
                "code": "MEMORY_SCOPE_FORBIDDEN",
                "message": f"作用域 {normalized!r} 不在当前可见集合内",
                "visible_scopes": sorted(visible),
            },
        )
    return normalized


def _with_updated(data: dict[str, Any]) -> dict[str, Any]:
    """补 `updated_at`：经历取 experience.updated_at，其余取 created（不改记录本身）。"""
    experience = data.get("experience")
    if isinstance(experience, dict) and experience.get("updated_at"):
        data["updated_at"] = experience["updated_at"]
    else:
        data["updated_at"] = data.get("created")
    return data


def _paginate(
    items: list[dict[str, Any]], *, limit: int, cursor: str | None
) -> tuple[list[dict[str, Any]], str | None]:
    offset = 0
    if cursor is not None and cursor != "":
        try:
            offset = int(cursor)
        except ValueError as exc:
            raise error_bad_request("INVALID_CURSOR", "cursor 必须是整数偏移量") from exc
        if offset < 0:
            raise error_bad_request("INVALID_CURSOR", "cursor 不能为负")
    page = items[offset : offset + limit]
    next_cursor = str(offset + limit) if offset + limit < len(items) else None
    return page, next_cursor


async def _async_trace(rt: Any, record: MemoryRecord) -> list[dict[str, Any]]:
    """经历出处追溯：把 `origin(session_id, seqs)` 核对成来源会话里真实存在的引用。

    只回事件序号/类型/时间（存在性可核验），不回事件正文：正文可能包含会话原始内容，
    其中该展示的部分已经以 `observed` 逐字摘录留在记录里。来源会话不存在/已删除时
    保留 `exists: false`，不报错也不编造。
    """
    meta = record.experience
    if meta is None:
        return []
    logs: dict[str, Any] = {}
    trace: list[dict[str, Any]] = []
    for origin in meta.origin:
        sid = origin.session_id
        if sid not in logs:
            try:
                logs[sid] = await rt.open_session(sid)
            except Exception:
                logs[sid] = None
        for seq in origin.seqs:
            entry: dict[str, Any] = {
                "session_id": sid,
                "seq": seq,
                "turn": origin.turn,
                "exists": False,
                "type": None,
                "ts": None,
            }
            log = logs.get(sid)
            if log is not None:
                for event in getattr(log, "events", ()):
                    if event.seq == seq:
                        entry["exists"] = True
                        entry["type"] = str(event.type)
                        ts = getattr(event, "ts", None)
                        iso = getattr(ts, "isoformat", None)
                        entry["ts"] = (
                            iso() if callable(iso) else (str(ts) if ts is not None else None)
                        )
                        break
            trace.append(entry)
    return trace


def _store_or_503(rt: Any) -> MemoryStore:
    store = getattr(rt, "memory", None)
    if store is None:
        raise feature_unavailable("memory", "当前装配没有记忆存储")
    return store  # type: ignore[no-any-return]


def _listing(store: MemoryStore, rt: Any) -> tuple[frozenset[str], set[str]]:
    return _visible_scopes(rt), set(store.retired())


def _matches_scope(record: MemoryRecord, scope: str | None, visible: frozenset[str]) -> bool:
    if record.scope not in visible:
        return False
    if scope is not None and record.scope != scope:
        return False
    return True


def register_memory_routes(api: Any, deps: ApiDeps) -> None:
    router = APIRouter()

    def _item(store: MemoryStore, record: MemoryRecord) -> dict[str, Any]:
        data = serialize_memory(record, retired=store.retired())
        return _with_updated(data)

    # —— 记忆（fact / rule / preference） ——

    @router.get("/memories")
    async def list_memories(
        kind: str | None = Query(default=None),
        scope: str | None = Query(default=None),
        q: str | None = Query(default=None, max_length=500),
        include_inactive: bool = Query(default=False),
        limit: int = Query(default=100, ge=1, le=500),
        cursor: str | None = Query(default=None),
    ) -> dict[str, Any]:
        rt = deps.get_runtime()
        store = _store_or_503(rt)
        visible = _visible_scopes(rt)
        wanted_scope: str | None = None
        if scope is not None and scope != "":
            wanted_scope = _require_scope_visible(visible, scope)
        if kind is not None and kind not in (*_MEMORY_KINDS, "experience"):
            raise error_bad_request(
                "INVALID_KIND",
                f"未知记忆类型 {kind!r}；可选：{', '.join(_MEMORY_KINDS)}",
            )
        retired = set(store.retired())
        if q is not None and q.strip():
            if kind == "experience":
                candidates = store.search_experiences(q, limit=500, scopes=visible, exp_type=None)
            else:
                candidates = store.search(q, limit=500, kind=kind, scopes=visible)  # type: ignore[arg-type]
        else:
            candidates = store.all()
        items: list[dict[str, Any]] = []
        for record in candidates:
            if kind is None:
                if record.kind == "experience":
                    continue
            elif record.kind != kind:
                continue
            if not _matches_scope(record, wanted_scope, visible):
                continue
            if record.id in retired and not include_inactive:
                continue
            data = serialize_memory(record, retired=retired)
            items.append(_with_updated(data))
        items.sort(
            key=lambda item: (str(item.get("updated_at") or ""), str(item.get("id"))), reverse=True
        )
        total = len(items)
        page, next_cursor = _paginate(items, limit=limit, cursor=cursor)
        return {
            "items": page,
            "total": total,
            "limit": limit,
            "next_cursor": next_cursor,
            "scopes": sorted(visible),
            "persistent": True,
            "storage": "memory_file",
            # 已删除的记忆在 MemoryStore 里是墓碑（退役后移出活动集合），列表不会再
            # 返回；按 id 直查得到 409 MEMORY_INACTIVE。`include_inactive` 保留以兼容
            # 前端筛选参数，但不会把墓碑原文吐回列表。
            "include_inactive_applies": False,
        }

    @router.post("/memories", status_code=201)
    async def create_memory(payload: MemoryCreate, request: Request) -> dict[str, Any]:
        require_loopback(request, what="写入记忆")
        rt = deps.get_runtime()
        store = _store_or_503(rt)
        visible = _visible_scopes(rt)
        target_scope = (
            _require_scope_visible(visible, payload.scope)
            if payload.scope is not None and payload.scope != ""
            else None
        )
        try:
            record = store.remember(
                payload.text,
                tuple(payload.tags),
                kind=payload.kind,
                scope=target_scope,
                source="user",
                supersedes=payload.supersedes,
                scopes=visible,
            )
        except Exception as exc:
            raise _memory_error(exc) from exc
        return {"memory": _item(store, record)}

    @router.get("/memories/{memory_id}")
    async def get_memory(memory_id: str) -> dict[str, Any]:
        rt = deps.get_runtime()
        store = _store_or_503(rt)
        visible = _visible_scopes(rt)
        try:
            record = store.get(memory_id, scopes=visible)
        except Exception as exc:
            raise _memory_error(exc) from exc
        data = _item(store, record)
        data["active"] = memory_id not in store.retired()
        return {"memory": data}

    @router.patch("/memories/{memory_id}")
    async def patch_memory(
        memory_id: str, payload: MemoryPatch, request: Request
    ) -> dict[str, Any]:
        require_loopback(request, what="修改记忆")
        rt = deps.get_runtime()
        store = _store_or_503(rt)
        visible = _visible_scopes(rt)
        try:
            record = store.get(memory_id, scopes=visible)
            if record.kind == "experience":
                raise error_bad_request(
                    "MEMORY_KIND_CONFLICT",
                    "经历记录请通过 /experiences 接口修改",
                )
            record = store.update(
                memory_id,
                text=payload.text,
                tags=tuple(payload.tags) if payload.tags is not None else None,
                kind=payload.kind,
                scopes=visible,
            )
        except HTTPException:
            raise
        except Exception as exc:
            raise _memory_error(exc) from exc
        return {"memory": _item(store, record)}

    @router.delete("/memories/{memory_id}")
    async def delete_memory(memory_id: str, request: Request) -> dict[str, Any]:
        require_loopback(request, what="删除记忆")
        rt = deps.get_runtime()
        store = _store_or_503(rt)
        visible = _visible_scopes(rt)
        try:
            record = store.get(memory_id, scopes=visible)
            if record.kind == "experience":
                raise error_bad_request(
                    "MEMORY_KIND_CONFLICT",
                    "经历记录请通过 /experiences 接口删除",
                )
            store.forget(memory_id, scopes=visible)
        except HTTPException:
            raise
        except Exception as exc:
            raise _memory_error(exc) from exc
        return {"deleted": True, "memory_id": memory_id, "tombstone": True}

    # —— 经历（experience） ——

    def _experience_item(store: MemoryStore, record: MemoryRecord) -> dict[str, Any]:
        data = serialize_experience(record, retired=store.retired())
        return _with_updated(data)

    @router.get("/experiences")
    async def list_experiences(
        status: str | None = Query(default=None),
        exp_type: str | None = Query(default=None),
        scope: str | None = Query(default=None),
        limit: int = Query(default=100, ge=1, le=500),
        cursor: str | None = Query(default=None),
    ) -> dict[str, Any]:
        rt = deps.get_runtime()
        store = _store_or_503(rt)
        visible = _visible_scopes(rt)
        wanted_scope: str | None = None
        if scope is not None and scope != "":
            wanted_scope = _require_scope_visible(visible, scope)
        if status is not None and status not in _EXPERIENCE_STATUSES:
            raise error_bad_request(
                "INVALID_STATUS",
                f"未知经历状态 {status!r}；可选：{', '.join(_EXPERIENCE_STATUSES)}",
            )
        if exp_type is not None and exp_type not in _EXPERIENCE_TYPES:
            raise error_bad_request(
                "INVALID_TYPE",
                f"未知经历类型 {exp_type!r}；可选：{', '.join(_EXPERIENCE_TYPES)}",
            )
        records = store.experiences(
            status=status,  # type: ignore[arg-type]
            exp_type=exp_type,  # type: ignore[arg-type]
            scopes=visible,
        )
        items: list[dict[str, Any]] = []
        for record in records:
            if not _matches_scope(record, wanted_scope, visible):
                continue
            items.append(_experience_item(store, record))
        items.sort(
            key=lambda item: (str(item.get("updated_at") or ""), str(item.get("id"))),
            reverse=True,
        )
        total = len(items)
        page, next_cursor = _paginate(items, limit=limit, cursor=cursor)
        return {
            "items": page,
            "total": total,
            "limit": limit,
            "next_cursor": next_cursor,
            "scopes": sorted(visible),
        }

    @router.post("/experiences", status_code=201)
    async def create_experience(payload: ExperienceCreate, request: Request) -> dict[str, Any]:
        require_loopback(request, what="写入经历")
        rt = deps.get_runtime()
        store = _store_or_503(rt)
        visible = _visible_scopes(rt)
        target_scope = (
            _require_scope_visible(visible, payload.scope)
            if payload.scope is not None and payload.scope != ""
            else None
        )
        applies = (
            _apply_applies_to(payload.applies_to) if payload.applies_to is not None else AppliesTo()
        )
        meta = ExperienceMeta(
            type=payload.type,
            conditions=tuple(payload.conditions),
            applies_to=applies,
            evidence=Evidence(),
            observed=payload.observed,
            inference=payload.inference,
        )
        try:
            record = store.remember(
                payload.text,
                tuple(payload.tags),
                kind="experience",
                scope=target_scope,
                source="user",
                scopes=visible,
                experience=meta,
            )
        except Exception as exc:
            raise _memory_error(exc) from exc
        return {"experience": _experience_item(store, record), "status": "candidate"}

    @router.get("/experiences/{memory_id}")
    async def get_experience(memory_id: str, trace: bool = Query(default=True)) -> dict[str, Any]:
        rt = deps.get_runtime()
        store = _store_or_503(rt)
        visible = _visible_scopes(rt)
        try:
            record = store.get(memory_id, scopes=visible)
        except Exception as exc:
            raise _memory_error(exc) from exc
        if record.kind != "experience":
            raise error_bad_request("NOT_AN_EXPERIENCE", f"{memory_id} 不是经历记录")
        data = _experience_item(store, record)
        data["trace"] = await _async_trace(rt, record) if trace else []
        data["origin_sessions"] = sorted(
            {
                origin.session_id
                for origin in (record.experience.origin if record.experience else ())
            }
        )
        return {"experience": data}

    @router.patch("/experiences/{memory_id}")
    async def patch_experience(
        memory_id: str, payload: ExperiencePatch, request: Request
    ) -> dict[str, Any]:
        require_loopback(request, what="修改经历")
        rt = deps.get_runtime()
        store = _store_or_503(rt)
        visible = _visible_scopes(rt)
        applies = _apply_applies_to(payload.applies_to) if payload.applies_to is not None else None
        try:
            record = store.update_experience(
                memory_id,
                text=payload.text,
                exp_type=payload.type,
                conditions=tuple(payload.conditions) if payload.conditions is not None else None,
                applies_to=applies,
                scopes=visible,
            )
        except Exception as exc:
            raise _memory_error(exc) from exc
        return {"experience": _experience_item(store, record)}

    @router.post("/experiences/{memory_id}/confirm")
    async def confirm_experience(memory_id: str, request: Request) -> dict[str, Any]:
        require_loopback(request, what="确认经历")
        rt = deps.get_runtime()
        store = _store_or_503(rt)
        visible = _visible_scopes(rt)
        try:
            record = store.get(memory_id, scopes=visible)
            if record.kind != "experience":
                raise error_bad_request("NOT_AN_EXPERIENCE", f"{memory_id} 不是经历记录")
            record = store.confirm_experience(memory_id, scopes=visible)
        except HTTPException:
            raise
        except Exception as exc:
            raise _memory_error(exc) from exc
        return {"experience": _experience_item(store, record), "status": "confirmed"}

    @router.post("/experiences/{memory_id}/reject")
    async def reject_experience(memory_id: str, request: Request) -> dict[str, Any]:
        require_loopback(request, what="否决经历")
        rt = deps.get_runtime()
        store = _store_or_503(rt)
        visible = _visible_scopes(rt)
        try:
            record = store.get(memory_id, scopes=visible)
            if record.kind != "experience":
                raise error_bad_request("NOT_AN_EXPERIENCE", f"{memory_id} 不是经历记录")
            record = store.reject_experience(memory_id, scopes=visible)
        except HTTPException:
            raise
        except Exception as exc:
            raise _memory_error(exc) from exc
        return {"experience": _experience_item(store, record), "status": "rejected"}

    @router.delete("/experiences/{memory_id}")
    async def delete_experience(memory_id: str, request: Request) -> dict[str, Any]:
        require_loopback(request, what="删除经历")
        rt = deps.get_runtime()
        store = _store_or_503(rt)
        visible = _visible_scopes(rt)
        try:
            record = store.get(memory_id, scopes=visible)
            if record.kind != "experience":
                raise error_bad_request("NOT_AN_EXPERIENCE", f"{memory_id} 不是经历记录")
            store.forget(memory_id, scopes=visible)
        except HTTPException:
            raise
        except Exception as exc:
            raise _memory_error(exc) from exc
        return {"deleted": True, "memory_id": memory_id, "tombstone": True}

    api.include_router(router)


__all__ = ["register_memory_routes"]
