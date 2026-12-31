"""Device-operation admission is method + matched route, never an identity substitute."""

from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import HTTPException
from starlette.requests import HTTPConnection

from universal_agent.interfaces.api.auth import ObjectAccess, require_device_operation


def connection(
    method: str,
    route: str | None,
    *,
    client: str | None = "192.0.2.23",
    live: bool | None = True,
    path: str = "/untrusted-raw-path",
    query: bytes = b"",
    headers: list[tuple[bytes, bytes]] | None = None,
    params: dict[str, str] | None = None,
) -> HTTPConnection:
    state: dict[str, Any] = {"ua_device_id": "paired-device"}
    if live is not None:
        state["ua_live"] = lambda: live
    scope: dict[str, Any] = {
        "type": "websocket" if method == "WS" else "http",
        "method": method,
        "scheme": "http",
        "server": ("localhost", 80),
        "client": (client, 50400) if client is not None else None,
        "path": path,
        "query_string": query,
        "headers": headers or [],
        "state": state,
        "path_params": params or {},
    }
    if route is not None:
        scope["route"] = SimpleNamespace(path=route)
    return HTTPConnection(scope)


@pytest.mark.parametrize(
    ("method", "route"),
    [
        ("GET", "/api/auth/session"),
        ("POST", "/api/auth/session"),
        ("DELETE", "/api/auth/session"),
        ("GET", "/sessions"),
        ("GET", "/sessions/{session_id}"),
        ("GET", "/sessions/{session_id}/status"),
        ("GET", "/sessions/{session_id}/subagents"),
        ("GET", "/sessions/{session_id}/recovery"),
        ("GET", "/sessions/{session_id}/events"),
        ("GET", "/sessions/{session_id}/events/stream"),
        ("GET", "/task-views"),
        ("GET", "/task-views/{identifier}"),
        ("GET", "/notices"),
        ("GET", "/notifications"),
        ("GET", "/notifications/stream"),
        ("GET", "/notifications/{note_id}"),
        ("GET", "/settings/effective"),
    ],
)
def test_remote_device_exact_read_and_lifecycle_operations(method: str, route: str) -> None:
    require_device_operation(connection(method, route))


@pytest.mark.parametrize(
    ("method", "route"),
    [
        ("POST", "/api/auth/pair-codes"),
        ("GET", "/api/auth/devices"),
        ("POST", "/api/auth/devices/{device_id}/revoke"),
        ("GET", "/settings"),
        ("PATCH", "/settings"),
        ("POST", "/sessions"),
        ("POST", "/sessions/{session_id}/messages"),
        ("POST", "/sessions/{session_id}/stream"),
        ("DELETE", "/sessions/{session_id}"),
        ("POST", "/sessions/{session_id}/workspace"),
        ("POST", "/tasks"),
        ("POST", "/tasks/{task_id}/control/{action}"),
        ("POST", "/authz/approvals/{approval_id}/decide"),
        ("POST", "/notifications/{note_id}/feedback"),
        ("GET", "/notifications/config"),
        ("GET", "/workspace/file"),
        ("WS", "/sessions/{session_id}/terminal"),
        ("GET", "/new-admin-route"),
        ("POST", "/sessions/{session_id}/events"),
        ("PATCH", "/sessions/{session_id}/status"),
        ("HEAD", "/sessions"),
        ("GET", "/sessions/{session_id}/future-admin"),
        ("GET", None),
    ],
)
def test_remote_device_unknown_or_unimplemented_operation_is_denied(
    method: str, route: str | None
) -> None:
    with pytest.raises(HTTPException) as error:
        require_device_operation(connection(method, route, path="/sessions"))
    assert error.value.status_code == 403
    assert error.value.detail["code"] == "DEVICE_OPERATION_FORBIDDEN"


@pytest.mark.parametrize("client", ["127.0.0.1", "127.0.0.2", "::1"])
def test_live_local_devices_keep_existing_operation_access(client: str) -> None:
    require_device_operation(connection("POST", "/api/auth/pair-codes", client=client))


@pytest.mark.parametrize("client", ["192.0.2.23", "127.0.0.1", None])
@pytest.mark.parametrize("live", [False, None])
def test_expired_or_unresolved_liveness_never_uses_operation_allowlist(
    client: str | None, live: bool | None
) -> None:
    with pytest.raises(HTTPException) as error:
        require_device_operation(connection("GET", "/sessions", client=client, live=live))
    assert error.value.detail["code"] == "ADMIN_TOKEN_INVALID"


def test_host_forwarding_headers_and_raw_url_cannot_grant_operation() -> None:
    request = connection(
        "POST",
        "/api/auth/pair-codes",
        path="/sessions",
        headers=[(b"host", b"localhost"), (b"x-forwarded-for", b"127.0.0.1")],
    )
    with pytest.raises(HTTPException) as error:
        require_device_operation(request)
    assert error.value.detail["code"] == "DEVICE_OPERATION_FORBIDDEN"


async def test_operation_gate_runs_before_any_object_lookup() -> None:
    def unavailable() -> Any:
        pytest.fail("forbidden operation must not reach runtime/object lookup")

    with pytest.raises(HTTPException) as error:
        await ObjectAccess(unavailable).check_object(
            connection("GET", "/tasks/{task_id}", params={"task_id": "owned-task"})
        )
    assert error.value.detail["code"] == "DEVICE_OPERATION_FORBIDDEN"


@pytest.mark.parametrize("query", [False, True])
async def test_allowed_operation_does_not_replace_object_binding(query: bool) -> None:
    request = connection(
        "GET",
        "/sessions/{session_id}" if not query else "/sessions",
        params={"session_id": "hidden"} if not query else {},
        query=b"session_id=owned&session_id=hidden" if query else b"",
    )
    request.state.ua_access = SimpleNamespace(owns_session=lambda sid: sid == "owned")
    with pytest.raises(HTTPException) as error:
        await ObjectAccess(lambda: None).check_object(request)
    assert error.value.status_code == 404
