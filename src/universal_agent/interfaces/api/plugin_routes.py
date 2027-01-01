"""Generic local-plugin management. No knowledge-base formats or dependencies here."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse
from pydantic import ValidationError

from universal_agent.bootstrap.application import Runtime
from universal_agent.interfaces.api.requests import (
    LocalPluginCall,
    LocalPluginInstall,
    LocalPluginSource,
)
from universal_agent.kernel.errors import AgentError


def plugin_router(runtime: Callable[[], Runtime]) -> APIRouter:
    router = APIRouter(prefix="/plugins", tags=["local-plugins"])

    @router.get("")
    async def installed() -> list[dict[str, Any]]:
        try:
            return runtime().local_plugins()
        except (ValueError, OSError) as exc:
            raise HTTPException(409, str(exc)) from exc

    @router.post("/preview")
    async def preview(payload: LocalPluginSource) -> dict[str, Any]:
        try:
            return runtime().preview_local_plugin(payload.path)
        except (ValueError, OSError) as exc:
            raise HTTPException(400, str(exc)) from exc

    @router.post("/install")
    async def install(payload: LocalPluginInstall) -> dict[str, Any]:
        try:
            return await runtime().install_local_plugin(payload.path, trusted=payload.trusted)
        except (ValueError, OSError) as exc:
            raise HTTPException(409, str(exc)) from exc

    @router.delete("/{plugin_id}")
    async def uninstall(plugin_id: str) -> dict[str, Any]:
        try:
            return await runtime().uninstall_local_plugin(plugin_id)
        except KeyError as exc:
            raise HTTPException(404, str(exc)) from exc
        except (ValueError, OSError) as exc:
            raise HTTPException(409, str(exc)) from exc

    @router.get("/{plugin_id}/panel", response_class=HTMLResponse)
    async def panel(plugin_id: str) -> HTMLResponse:
        try:
            html = runtime().local_plugin_panel(plugin_id)
        except KeyError as exc:
            raise HTTPException(404, str(exc)) from exc
        except (ValueError, OSError) as exc:
            raise HTTPException(409, str(exc)) from exc
        return HTMLResponse(
            html,
            headers={
                "Content-Security-Policy": "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; img-src data:; connect-src 'none'; form-action 'none'; base-uri 'none'; frame-ancestors 'self'; sandbox allow-scripts",
                "X-Content-Type-Options": "nosniff",
                "Cache-Control": "no-store",
                "Referrer-Policy": "no-referrer",
            },
        )

    @router.post("/{plugin_id}/call")
    async def call(plugin_id: str, request: Request) -> dict[str, Any]:
        # Base64 uploads share this transport, bounded before JSON allocation.
        size, parts = 0, []
        async for chunk in request.stream():
            size += len(chunk)
            if size > 30 * 1024 * 1024:
                raise HTTPException(413, "插件请求超过 30 MB；请拆分文件")
            parts.append(chunk)
        try:
            payload = LocalPluginCall.model_validate_json(b"".join(parts))
            return await runtime().call_local_plugin_panel(
                plugin_id, payload.tool, payload.arguments
            )
        except KeyError as exc:
            raise HTTPException(404, str(exc)) from exc
        except ValidationError as exc:
            # No input values: uploaded content must not be echoed into diagnostics.
            raise HTTPException(400, "插件操作参数不符合契约") from exc
        except (AgentError, ValueError, OSError) as exc:
            raise HTTPException(409, str(exc)) from exc

    return router
