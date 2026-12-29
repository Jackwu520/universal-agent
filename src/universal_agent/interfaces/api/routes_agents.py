"""智能体发现接口（Agent Hub，M0）。

只做本机 CLI 的只读探测与启用/自定义登记；不启动外部智能体、不读取凭据。
读接口沿用管理面守卫；写接口额外要求可信来源（与 `/env` 同口径）。
"""

from __future__ import annotations

from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from universal_agent.agenthub.adapters import SUPPORTED_CHAT_AGENTS
from universal_agent.agenthub.store import (
    AgentHubError,
    AgentHubStore,
    AgentInvalid,
    AgentNotCustom,
    AgentNotFound,
    AgentUnavailable,
)
from universal_agent.interfaces.api.product_support import (
    ApiDeps,
    error_status,
    feature_unavailable,
)
from universal_agent.interfaces.api.support import _require_trusted_origin


class AgentToggleRequest(BaseModel):
    enabled: bool


class CustomAgentRequest(BaseModel):
    name: str = Field(min_length=1, max_length=40)
    command: str = Field(min_length=1, max_length=300)
    description: str = Field(default="", max_length=200)
    protocol: Literal["pty", "stream-json", "json"] = "pty"


class AgentCommandRequest(BaseModel):
    """内置智能体的启动命令覆盖；`command` 为空/`null` 表示恢复自动探测。"""

    command: str | None = Field(default=None, max_length=300)


def _agent_error(exc: AgentHubError) -> HTTPException:
    if isinstance(exc, AgentNotFound):
        return error_status(404, "AGENT_NOT_FOUND", exc.message)
    if isinstance(exc, AgentUnavailable):
        return error_status(409, "AGENT_UNAVAILABLE", exc.message)
    if isinstance(exc, AgentNotCustom):
        return error_status(400, "AGENT_NOT_CUSTOM", exc.message)
    if isinstance(exc, AgentInvalid):
        return error_status(400, "AGENT_INVALID", exc.message)
    return error_status(500, "AGENT_HUB_ERROR", exc.message)


def register_agent_routes(api: Any, deps: ApiDeps, admin_dependencies: list[Any]) -> None:
    """挂载 `/agenthub/*` 路由。"""
    router = APIRouter()
    write_dependencies = [Depends(_require_trusted_origin), *admin_dependencies]

    def _store() -> AgentHubStore:
        runtime = deps.get_runtime()
        settings = getattr(runtime, "settings", None)
        data_dir = getattr(settings, "data_dir", None)
        if data_dir is None:
            raise feature_unavailable("agenthub", "智能体发现不可用（当前运行时未提供数据目录）。")
        return AgentHubStore(data_dir)

    def _chat_ready(view: dict[str, Any]) -> dict[str, Any]:
        # 只有已适配的智能体才能作为会话单聊对象（M1：Claude Code / Codex）。
        for item in view.get("items", []):
            item["chat_supported"] = item.get("id") in SUPPORTED_CHAT_AGENTS
        return view

    @router.get("/agenthub/agents", dependencies=admin_dependencies)
    def list_agents() -> dict[str, Any]:
        try:
            return _chat_ready(_store().view())
        except AgentHubError as exc:
            raise _agent_error(exc) from exc

    @router.post("/agenthub/scan", dependencies=write_dependencies)
    def scan_agents() -> dict[str, Any]:
        try:
            return _chat_ready(_store().view(rescan=True))
        except AgentHubError as exc:
            raise _agent_error(exc) from exc

    @router.patch("/agenthub/agents/{agent_id}", dependencies=write_dependencies)
    def toggle_agent(agent_id: str, payload: AgentToggleRequest) -> dict[str, Any]:
        try:
            return _chat_ready(_store().set_enabled(agent_id, payload.enabled))
        except AgentHubError as exc:
            raise _agent_error(exc) from exc

    @router.put("/agenthub/agents/{agent_id}/command", dependencies=write_dependencies)
    def set_agent_command(agent_id: str, payload: AgentCommandRequest) -> dict[str, Any]:
        try:
            return _chat_ready(_store().set_command_override(agent_id, payload.command))
        except AgentHubError as exc:
            raise _agent_error(exc) from exc

    @router.post("/agenthub/agents/custom", status_code=201, dependencies=write_dependencies)
    def create_custom_agent(payload: CustomAgentRequest) -> dict[str, Any]:
        try:
            return _chat_ready(
                _store().add_custom(
                    payload.name,
                    payload.command,
                    payload.description,
                    payload.protocol,
                )
            )
        except AgentHubError as exc:
            raise _agent_error(exc) from exc

    @router.delete("/agenthub/agents/{agent_id}", dependencies=write_dependencies)
    def delete_custom_agent(agent_id: str) -> dict[str, Any]:
        try:
            return _chat_ready(_store().remove_custom(agent_id))
        except AgentHubError as exc:
            raise _agent_error(exc) from exc

    api.include_router(router)


__all__ = [
    "AgentCommandRequest",
    "AgentToggleRequest",
    "CustomAgentRequest",
    "register_agent_routes",
]
