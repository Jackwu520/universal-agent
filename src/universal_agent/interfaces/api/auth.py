"""单一所有者的设备入口。认证和来源检查不替代路由的对象、目录和执行权限。"""

from __future__ import annotations

import asyncio
import contextlib
import re
from collections.abc import Callable
from typing import Any
from urllib.parse import urlsplit

from fastapi import FastAPI, HTTPException, Request
from fastapi import routing as fastapi_routing
from fastapi.responses import JSONResponse, Response
from starlette.requests import HTTPConnection
from starlette.routing import Match
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from universal_agent.interfaces.api.common import (
    ADMIN_COOKIE_NAME,
    ADMIN_TOKEN_HEADER,
    admin_token_matches,
    is_loopback_host,
    require_loopback,
)
from universal_agent.interfaces.api.requests import PairDeviceRequest
from universal_agent.interfaces.api.support import _set_admin_cookie
from universal_agent.security.service import (
    AuthorizationService,
    BindingUnavailable,
    InactiveDevice,
)

# 只有下列控制面/worker 自行检查专用 header；不是按 internal 或 api 前缀放行。
_MACHINE = {
    "GET": re.compile(r"/internal/orchestration/(?:questions/[^/]+|dispatches/[^/]+/inbox)"),
    "POST": re.compile(
        r"/internal/orchestration/(?:dispatches/[^/]+/(?:report|ask|messages)|messages/[^/]+/ack)"
    ),
}
_SESSION = "/api/auth/session"
_PUBLIC = {("GET", "/"), ("GET", "/healthz"), ("GET", "/favicon.svg"), ("GET", "/index.html")}
_NO_STORE = {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"}


# 远端设备操作白名单只按匹配路由模板与方法登记；对象归属继续独立收窄。
# 任务/审批/项目写入在各自提交点补齐复检前默认拒绝，不按 URL 前缀开放。
_REMOTE_DEVICE_OPERATIONS = frozenset(
    {
        ("GET", _SESSION),
        ("POST", _SESSION),
        ("DELETE", _SESSION),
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
    }
)


def _local_connection(connection: HTTPConnection) -> bool:
    client = connection.client
    return client is not None and is_loopback_host(client.host)


def require_device_operation(connection: HTTPConnection) -> None:
    """身份解析后、对象检查前准入；本机也须存活，未知远端操作默认拒绝。"""
    if not getattr(connection.state, "ua_device_id", None):
        # 公共/一次性兑换/本机控制头由统一 IdentityGuard 和原入口自行验证。
        return
    live = getattr(connection.state, "ua_live", None)
    if not callable(live) or not live():
        raise HTTPException(
            403, detail={"code": "ADMIN_TOKEN_INVALID", "message": "设备授权已失效"}
        )
    if _local_connection(connection):
        return
    route = connection.scope.get("route")
    if route is None:
        # New FastAPI releases retain included routers; its public iterator
        # exposes effective prefixed routes. Older versions flatten them already.
        # Use the registered matcher/template, never raw URL permission guesses.
        routes = getattr(connection.scope.get("app"), "routes", ())
        contexts = getattr(fastapi_routing, "iter_route_contexts", iter)(routes)
        for candidate in contexts:
            match, _ = candidate.matches(connection.scope)
            if match is Match.FULL:
                route = candidate
                break
    operation = (connection.scope.get("method", "WS"), getattr(route, "path", None))
    if operation not in _REMOTE_DEVICE_OPERATIONS:
        raise HTTPException(
            403,
            detail={"code": "DEVICE_OPERATION_FORBIDDEN", "message": "此操作不允许从远端设备执行"},
        )


def session_visible(connection: HTTPConnection, session_id: str) -> bool:
    """控制头保留本机历史记录管理；设备只看显式绑定，不按 loopback 或标题推断。"""
    if getattr(connection.state, "ua_control", False):
        return True
    auth: AuthorizationService | None = getattr(connection.state, "ua_access", None)
    return auth is not None and auth.owns_session(session_id)


def require_session(connection: HTTPConnection, session_id: str) -> None:
    if not session_visible(connection, session_id):
        raise HTTPException(404, detail="会话不存在或未授权")


def task_visible(connection: HTTPConnection, task: Any) -> bool:
    if getattr(connection.state, "ua_control", False):
        return True
    auth: AuthorizationService | None = getattr(connection.state, "ua_access", None)
    return (
        auth is not None
        and task is not None
        and auth.owns_task(task.id, task.links.primary_session_id)
    )


class ObjectAccess:
    """同一对象策略供路径依赖、聚合投影和请求体引用使用，不替代设备认证。"""

    def __init__(self, get_runtime: Callable[[], Any]) -> None:
        self._get_runtime = get_runtime

    async def check_object(self, connection: HTTPConnection) -> None:
        require_device_operation(connection)
        # 路由匹配后统一检查，包含仅查缓存的 status、events、工具、审批与子路由。
        params = connection.path_params
        if "session_id" in params:
            require_session(connection, params["session_id"])
        if "session_id" in connection.query_params and hasattr(connection.state, "ua_access"):
            for sid in connection.query_params.getlist("session_id"):
                if sid:
                    require_session(connection, sid)
        if "task_id" not in params:
            return
        # 依据匹配到的路由而非代理可能附加的 URL 前缀；群聊任务另由会话内链路校验。
        route = connection.scope["route"].path
        if route.startswith("/tasks/"):
            if not task_visible(
                connection, self._get_runtime().unified_tasks.get(params["task_id"])
            ):
                raise HTTPException(404, detail={"code": "TASK_NOT_FOUND"})
        elif route.startswith("/heartbeat/tasks/") and not self.heartbeat_visible(
            connection, params["task_id"]
        ):
            raise HTTPException(404, detail={"code": "task_not_found"})

    def heartbeat_visible(self, connection: HTTPConnection, task_id: str) -> bool:
        # 与心跳控制链使用同一查找方式，绝不按任务名或前缀猜测所属关系。
        if getattr(connection.state, "ua_control", False):
            return True
        return task_visible(
            connection, self._get_runtime().unified_tasks.find_by_heartbeat(task_id)
        )

    def visible_refs(self, request: Request, session_id: str | None, task_id: str | None) -> bool:
        if session_id and not session_visible(request, session_id):
            return False
        return not task_id or task_visible(request, self._get_runtime().unified_tasks.get(task_id))

    def notification_visible(self, request: Request, note: Any) -> bool:
        """持久通知按原件的全部关联重新鉴权，不能靠设备登录认领存量通知。"""
        if getattr(request.state, "ua_control", False):
            return True
        session_id, task_id = note.session_id, note.task_id
        if note.approval_id:
            record = self._get_runtime().approvals.get(note.approval_id)
            if record is None or record.session_id != session_id:
                return False
            # 旧恢复完成通知在没有任务时用审批 id 作去重占位，不能把它当任务。
            if not record.task_id and task_id == record.id:
                task_id = None
            if record.task_id != task_id:
                return False
        return bool(session_id or task_id) and self.visible_refs(request, session_id, task_id)

    def notice_event_visible(self, request: Request, event: str, data: Any) -> bool:
        """临时历史与实时帧同口径；无归属的旧任务正文只保留给本机控制面。"""
        if getattr(request.state, "ua_control", False):
            return True
        if not isinstance(data, dict):
            return False
        session_id = data.get("session_id") or data.get("sessionId")
        task_id = data.get("task_id")
        if data.get("sessionId") and data["sessionId"] != session_id:
            return False
        if any(ref is not None and not isinstance(ref, str) for ref in (session_id, task_id)):
            return False
        # 不依赖正文形状推断归属。仅含 message 的旧帧也可能包含业务内容。
        return bool(session_id or task_id) and self.visible_refs(request, session_id, task_id)

    def check_grant(self, request: Request, payload: Any) -> None:
        if payload is not None and not self.visible_refs(
            request, payload.session_id, payload.task_id
        ):
            raise HTTPException(404, detail="授权对象不存在或未绑定")


def _same_origin(connection: HTTPConnection, *, control: bool) -> bool:
    headers = connection.headers
    if headers.get("sec-fetch-site") == "cross-site":
        return False
    raw = headers.get("origin") or headers.get("referer")
    if not raw:  # 非浏览器客户端仍须持有效凭据；SameSite=strict 阻止跨站发送 Cookie。
        return True
    try:
        source = urlsplit(raw)
        if source.scheme not in {"http", "https"} or not source.hostname or source.username:
            return False
        if control:  # 兼容已有本机 CLI/桌面开发入口，浏览器设备始终精确同源。
            return is_loopback_host(source.hostname)
        scheme = {"ws": "http", "wss": "https"}.get(connection.url.scheme, connection.url.scheme)
        return source.scheme == scheme and source.netloc.lower() == connection.url.netloc.lower()
    except ValueError:
        return False


class IdentityGuard:
    """默认保护所有业务路由（包括后来注册的路由），不缓冲 SSE 或文件。"""

    def __init__(self, app: ASGIApp, *, state: Any, service: Callable[[], AuthorizationService]):
        self.app = app
        self.state = state
        self.service = service

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] not in {"http", "websocket"}:
            await self.app(scope, receive, send)
            return
        ws = scope["type"] == "websocket"
        method = scope.get("method", "WS")
        path = scope["path"]
        if scope.get("root_path"):
            # 当前只支持部署在同源根；代理路径错配不能把业务路由当静态资源。
            await self._deny(scope, receive, send, "UNSUPPORTED_ROOT", "请使用同源根路径部署")
            return
        if not ws and (
            (method, path) in _PUBLIC
            or (method in {"GET", "HEAD"} and path.startswith("/assets/"))
            or (method in _MACHINE and _MACHINE[method].fullmatch(path))
            or (method == "POST" and path == "/control/stop")
        ):
            await self.app(scope, receive, send)
            return
        connection = HTTPConnection(scope)
        header = connection.headers.get(ADMIN_TOKEN_HEADER, "")
        if not _same_origin(connection, control=bool(header)):
            await self._deny(scope, receive, send, "UNTRUSTED_ORIGIN", "请求来源与工作台不一致")
            return
        if ws and "token" in connection.query_params:
            await self._deny(scope, receive, send, "ADMIN_TOKEN_INVALID", "请使用设备会话")
            return
        if (method, path) in {("GET", "/api/admin/session"), ("POST", _SESSION)}:
            # 桌面控制头或一次性配对码由兑换入口自己核销。
            await self.app(scope, receive, send)
            return
        if header:
            if method == "DELETE" and path == _SESSION:
                # 退出只认待撤销的设备会话，不得在控制面分支清 Cookie 却不撤权。
                await self._deny(
                    scope, receive, send, "DEVICE_SESSION_REQUIRED", "退出请仅使用设备会话"
                )
                return
            client = connection.client
            if not client or not is_loopback_host(client.host):
                await self._deny(
                    scope, receive, send, "LOCAL_LOOPBACK_ONLY", "控制凭据仅供本机使用"
                )
                return
            if admin_token_matches(header, self.state.admin_token):
                connection.state.ua_control = True
                connection.state.ua_live = lambda: True
                await self.app(scope, receive, send)
                return
        else:
            credential = connection.cookies.get(ADMIN_COOKIE_NAME, "")
            if credential:
                auth = self.service()
                if not auth.access_available:
                    await self._storage_error(scope, receive, send)
                    return
                device = auth.resolve_device(credential)
                if device:
                    connection.state.ua_device_id = device.id
                    connection.state.ua_access = auth

                    def live() -> bool:
                        return auth.live_device(device.id) is not None

                    connection.state.ua_live = live
                    try:
                        # Global FastAPI dependencies do not cover plain routes.
                        # Reuse the same operation gate before any route dispatch;
                        # object dependencies still recheck at their usual point.
                        require_device_operation(connection)
                    except HTTPException as exc:
                        detail: Any = exc.detail
                        await self._deny(
                            scope,
                            receive,
                            send,
                            detail["code"],
                            detail["message"],
                            status=exc.status_code,
                        )
                        return
                    if method == "DELETE" and path == _SESSION:
                        # 退出操作本身会撤销发起设备，必须仍能返回清除 Cookie 的回执。
                        await self.app(scope, receive, send)
                    else:
                        await self._while_live(scope, receive, send, live)
                    return
            if method == "DELETE" and path == _SESSION:
                await self.app(scope, receive, send)
                return
        await self._deny(
            scope, receive, send, "ADMIN_TOKEN_INVALID", "未登录或设备授权已失效，请重新配对"
        )

    @staticmethod
    async def _deny(
        scope: Scope, receive: Receive, send: Send, code: str, message: str, *, status: int = 403
    ) -> None:
        if scope["type"] == "websocket":
            await send({"type": "websocket.close", "code": 4403 if status == 403 else 1011})
        else:
            error = JSONResponse(
                {"detail": {"code": code, "message": message}},
                status_code=status,
                headers=_NO_STORE,
            )
            await error(scope, receive, send)

    async def _storage_error(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope.get("state", {}).get("ua_binding_uncertain"):
            await self._deny(
                scope,
                receive,
                send,
                BindingUnavailable.code,
                BindingUnavailable.message,
                status=503,
            )
            return
        await self._deny(
            scope,
            receive,
            send,
            "AUTH_STORAGE_UNAVAILABLE",
            "授权存储不可用，操作未确认，请核对存储状态",
            status=503,
        )

    async def _while_live(
        self, scope: Scope, receive: Receive, send: Send, live: Callable[[], bool]
    ) -> None:
        # 每帧复检覆盖持续流量；定时检查覆盖无流量的订阅。仅结束连接，不能重放请求或取消独立任务。
        ws = scope["type"] == "websocket"
        started = finished = invalid = False

        async def checked_send(message: Message) -> None:
            nonlocal started, finished, invalid
            if not live():
                invalid = True
                raise asyncio.CancelledError
            if message["type"] in {"http.response.start", "websocket.accept"}:
                started = True
            if message["type"] == "websocket.close" or (
                message["type"] == "http.response.body" and not message.get("more_body")
            ):
                finished = True
            await send(message)

        async def checked_receive() -> Message:
            nonlocal invalid
            message = await receive()
            if not live():
                invalid = True
                raise asyncio.CancelledError
            return message

        task = asyncio.ensure_future(self.app(scope, checked_receive, checked_send))
        try:
            while not task.done():
                await asyncio.wait({task}, timeout=0.25)
                if not finished and (ws or started) and not live():
                    invalid = True
                    break
            if not invalid:
                await task
                return
        finally:
            if not task.done():
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
        if not finished:
            if ws or not started:
                if not self.service().access_available:
                    await self._storage_error(scope, receive, send)
                else:
                    await self._deny(scope, receive, send, "ADMIN_TOKEN_INVALID", "设备授权已失效")
            else:
                await send({"type": "http.response.body", "body": b"", "more_body": False})


async def issue_device(
    auth: AuthorizationService,
    request: Request,
    name: str,
    *,
    issuer: str | None = None,
    redirect: Response | None = None,
) -> Response:
    try:
        device, credential = await auth.pair_device(name, issuer=issuer)
    except InactiveDevice:
        raise HTTPException(
            403, detail={"code": "ADMIN_PAIR_INVALID", "message": "签发设备已失效"}
        ) from None
    except OSError:
        raise HTTPException(503, detail="授权存储不可用，请核对存储状态") from None
    response = redirect or JSONResponse(
        {"status": "ok", "device": device.public(), "owner_id": auth.owner_id}
    )
    _set_admin_cookie(response, credential, request)
    return response


def register_identity(
    api: FastAPI, state: Any, service: Callable[[], AuthorizationService]
) -> None:
    api.add_middleware(IdentityGuard, state=state, service=service)

    def current(request: Request) -> str:
        device_id = getattr(request.state, "ua_device_id", None)
        if not device_id or not request.state.ua_live():
            raise HTTPException(
                403, detail={"code": "ADMIN_TOKEN_INVALID", "message": "请先配对设备"}
            )
        return str(device_id)

    @api.get(_SESSION)
    async def identity(request: Request) -> Response:
        auth = service()
        device = auth.live_device(current(request))
        if not device:
            raise HTTPException(403, detail="设备授权已失效")
        return JSONResponse(
            {
                "device": device.public(),
                "owner_id": auth.owner_id,
                "capabilities": {"device_management": _local_connection(request)},
            },
            headers=_NO_STORE,
        )

    @api.post(_SESSION)
    async def pair(request: Request, payload: PairDeviceRequest) -> Response:
        name = payload.device_name.strip()
        if not name:
            raise HTTPException(422, detail="请填写设备名称")
        issuer = state.consume_admin_pair_code(payload.code.strip())
        return await issue_device(service(), request, name, issuer=issuer)

    @api.post("/api/auth/pair-codes")
    async def pair_code(request: Request) -> Response:
        require_loopback(request, what="设备管理")
        code = state.issue_admin_pair_code(issuer=current(request))
        return JSONResponse({"code": code, "expires_in": 60}, headers=_NO_STORE)

    @api.get("/api/auth/devices")
    async def devices(request: Request) -> Response:
        require_loopback(request, what="设备管理")
        device_id = current(request)
        return JSONResponse(
            {"current_id": device_id, "devices": service().owner_devices()}, headers=_NO_STORE
        )

    async def revoke(device_id: str, actor: str) -> None:
        try:
            if not await service().revoke_device(device_id, actor=actor):
                raise HTTPException(404, detail="设备不存在")
        except InactiveDevice:
            raise HTTPException(403, detail="登录设备已失效") from None
        except OSError:
            raise HTTPException(503, detail="撤销未确认，请核对授权存储状态") from None

    @api.post("/api/auth/devices/{device_id}/revoke")
    async def revoke_other(device_id: str, request: Request) -> Response:
        require_loopback(request, what="设备管理")
        actor = current(request)
        if actor == device_id:
            raise HTTPException(409, detail="请使用退出登录撤销本机")
        await revoke(device_id, actor)
        return Response(status_code=204, headers=_NO_STORE)

    @api.delete(_SESSION)
    async def logout(request: Request) -> Response:
        if getattr(request.state, "ua_device_id", None):
            actor = current(request)
            await revoke(actor, actor)
        response = Response(status_code=204, headers=_NO_STORE)
        response.delete_cookie(
            ADMIN_COOKIE_NAME,
            path="/",
            httponly=True,
            samesite="strict",
            secure=request.url.scheme == "https",
        )
        return response
