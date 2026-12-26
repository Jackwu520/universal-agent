"""环境变量管理接口（`GET/POST/PUT/DELETE /env`）：值只写不读，永不回显。

- 列表 / 创建只返回名称、描述、是否已填值与时间字段，响应里永远没有 value；
- `PUT /env/{name}` 只写值（值可以被覆盖，但不会出现在响应、日志或错误信息里）；
- 写操作沿用管理面守卫（本机回环 + 管理凭据）+ 可信来源校验（`_require_trusted_origin`，
  `_ADMIN_WITH_ORIGIN` 语义）：跨源一律 403；无 Origin/Referer 且带有效凭据的本地
  CLI / 桌面调用照常放行（Q-01）；读列表保持原管理面守卫不变；
- 全部逻辑复用 `security/env_store.py::EnvVarStore`，这里只做 HTTP 映射与错误码。
"""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Path
from pydantic import BaseModel, Field

from universal_agent.interfaces.api.product_support import ApiDeps, feature_unavailable
from universal_agent.interfaces.api.support import _require_trusted_origin
from universal_agent.security.env_store import (
    MAX_DESCRIPTION_CHARS,
    MAX_NAME_CHARS,
    MAX_VALUE_CHARS,
    EnvVarError,
    EnvVarExists,
    EnvVarInvalid,
    EnvVarNotFound,
    EnvVarStore,
)

_NamePath = Annotated[str, Path(min_length=1, max_length=MAX_NAME_CHARS)]


class EnvCreateRequest(BaseModel):
    name: str = Field(min_length=1, max_length=MAX_NAME_CHARS)
    description: str = Field(min_length=1, max_length=MAX_DESCRIPTION_CHARS)


class EnvValueRequest(BaseModel):
    value: str = Field(min_length=1, max_length=MAX_VALUE_CHARS)


def _env_error(exc: EnvVarError) -> HTTPException:
    if isinstance(exc, EnvVarExists):
        return HTTPException(
            status_code=409,
            detail={"code": "ENV_VAR_EXISTS", "message": exc.message},
        )
    if isinstance(exc, EnvVarNotFound):
        return HTTPException(
            status_code=404,
            detail={"code": "ENV_VAR_NOT_FOUND", "message": exc.message},
        )
    if isinstance(exc, EnvVarInvalid):
        return HTTPException(
            status_code=400,
            detail={"code": "INVALID_ENV_VAR", "message": exc.message},
        )
    return HTTPException(
        status_code=500,
        detail={"code": "ENV_VAR_ERROR", "message": exc.message},
    )


def register_env_routes(api: Any, deps: ApiDeps, admin_dependencies: list[Any]) -> None:
    """把环境变量管理路由挂到 FastAPI 应用（管理面守卫由 app.py 注入）。"""
    router = APIRouter()
    # 写路由：可信来源（跨源 403，无 Origin/Referer 放行）+ 既有管理面守卫（回环 + 凭据）。
    write_dependencies = [Depends(_require_trusted_origin), *admin_dependencies]

    def _store() -> EnvVarStore:
        store = getattr(deps.get_runtime(), "env_store", None)
        if not isinstance(store, EnvVarStore):
            raise feature_unavailable("env", "环境变量存储不可用（当前运行时未装配）。")
        return store

    @router.get("/env", dependencies=admin_dependencies)
    async def list_env() -> dict[str, Any]:
        """列出已登记的环境变量（只含名称/描述/是否已填值，永不返回值）。"""
        try:
            variables = _store().list_public()
        except EnvVarError as exc:
            raise _env_error(exc) from exc
        return {"count": len(variables), "variables": variables}

    @router.post("/env", status_code=201, dependencies=write_dependencies)
    async def create_env(payload: EnvCreateRequest) -> dict[str, Any]:
        """登记一个环境变量（只收名称 + 描述，初始未填值）。"""
        try:
            variable = _store().create(payload.name, payload.description)
        except EnvVarError as exc:
            raise _env_error(exc) from exc
        return {"variable": variable}

    @router.put("/env/{name}", dependencies=write_dependencies)
    async def set_env_value(name: _NamePath, payload: EnvValueRequest) -> dict[str, Any]:
        """写入或覆盖环境变量的值；响应只回公开视图，永不回显值。"""
        try:
            variable = _store().set_value(name, payload.value)
        except EnvVarError as exc:
            raise _env_error(exc) from exc
        return {"variable": variable, "value_written": True}

    @router.delete("/env/{name}", dependencies=write_dependencies)
    async def delete_env(name: _NamePath) -> dict[str, Any]:
        """删除环境变量登记（连同已填的值）。"""
        try:
            deleted = _store().delete(name)
        except EnvVarError as exc:
            raise _env_error(exc) from exc
        if not deleted:
            raise HTTPException(
                status_code=404,
                detail={"code": "ENV_VAR_NOT_FOUND", "message": f"环境变量 {name} 不存在。"},
            )
        return {"deleted": True, "name": name}

    api.include_router(router)


__all__ = [
    "EnvCreateRequest",
    "EnvValueRequest",
    "register_env_routes",
]
