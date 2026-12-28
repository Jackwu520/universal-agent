"""桌宠的后端客户端：复用既有会话端点，只补一条只读轨迹 SSE。

全部是同步阻塞调用（跑在后台线程里），不做重试与状态缓存——重试策略在
`PetController`（`app.py`），这里只负责把 HTTP/SSE 翻译成 Python 数据。

凭据：从 `backend.json` 读到的控制令牌，放 `x-ua-control-token` 请求头，
与桌面启动器、`pair_admin_url` 同一通道；令牌不进 URL/日志。
"""

from __future__ import annotations

import json
import threading
from collections.abc import Callable, Iterator
from typing import Any

import httpx

_EVENT_STREAM_HEADERS = {"Accept": "text/event-stream"}


class BackendError(Exception):
    """后端调用失败（网络错误或非 2xx）。`status=0` 表示连不上。"""

    def __init__(self, message: str, *, status: int = 0) -> None:
        super().__init__(message)
        self.message = message
        self.status = status


def parse_sse(response: httpx.Response) -> Iterator[tuple[str, Any]]:
    """逐帧解析 SSE。返回 `(事件名, 数据)`；`sse_frame` 帧自带 `{type, data}` 包装。"""
    event_name = ""
    data_lines: list[str] = []

    def flush() -> tuple[str, Any] | None:
        nonlocal event_name, data_lines
        if not data_lines:
            event_name = ""
            return None
        raw = "\n".join(data_lines)
        data_lines = []
        try:
            parsed: Any = json.loads(raw)
        except ValueError:
            parsed = raw
        name = event_name
        event_name = ""
        if not name and isinstance(parsed, dict) and "type" in parsed:
            return str(parsed.get("type", "")), parsed.get("data")
        return name, parsed

    for line in response.iter_lines():
        if line == "":
            item = flush()
            if item is not None:
                yield item
        elif line.startswith(":"):
            continue
        elif line.startswith("event:"):
            event_name = line[len("event:") :].strip()
        elif line.startswith("data:"):
            data_lines.append(line[len("data:") :].lstrip())
    item = flush()
    if item is not None:
        yield item


class BackendClient:
    def __init__(self, base_url: str, token: str, *, timeout_s: float = 15.0) -> None:
        self.base_url = base_url.rstrip("/")
        self._token = token
        self._timeout = timeout_s
        self._local = threading.local()

    def _client(self) -> httpx.Client:
        client = getattr(self._local, "client", None)
        if client is None:
            client = httpx.Client(
                base_url=self.base_url,
                headers={"x-ua-control-token": self._token},
                timeout=self._timeout,
            )
            self._local.client = client
        return client

    def _request(
        self,
        method: str,
        path: str,
        *,
        json_body: Any | None = None,
        params: dict[str, Any] | None = None,
    ) -> Any:
        try:
            response = self._client().request(method, path, json=json_body, params=params)
        except httpx.HTTPError as exc:
            raise BackendError(f"连不上后端：{exc.__class__.__name__}") from exc
        if response.status_code >= 400:
            detail = _error_detail(response)
            raise BackendError(detail, status=response.status_code)
        if not response.content:
            return None
        try:
            return response.json()
        except ValueError as exc:
            raise BackendError("后端返回了无法解析的内容") from exc

    # —— 会话与任务 ——

    def create_session(self, *, title: str = "桌面桌宠任务") -> str:
        payload = self._request(
            "POST",
            "/sessions",
            json_body={"title": title[:60], "personal": True},
        )
        sid = payload.get("session_id") if isinstance(payload, dict) else None
        if not isinstance(sid, str) or not sid:
            raise BackendError("创建会话失败：后端没有返回 session_id")
        return sid

    def stream_events(
        self,
        session_id: str,
        text: str,
        *,
        on_event: Callable[[str, Any], None],
        stop: threading.Event | None = None,
    ) -> None:
        """发一句话并消费本轮 SSE 直到流结束（阻塞）。控制帧与广播帧都回调给 `on_event`。"""
        url = f"/sessions/{session_id}/stream"
        try:
            with self._client().stream(
                "POST", url, json={"text": text}, timeout=None, headers=_EVENT_STREAM_HEADERS
            ) as response:
                if response.status_code >= 400:
                    detail = _error_detail(response)
                    raise BackendError(detail, status=response.status_code)
                for name, data in parse_sse(response):
                    if stop is not None and stop.is_set():
                        return
                    on_event(name, data)
        except httpx.HTTPError as exc:
            raise BackendError(f"会话流中断：{exc.__class__.__name__}") from exc

    def cancel(self, session_id: str) -> bool:
        payload = self._request(
            "POST",
            f"/sessions/{session_id}/cancel",
            json_body={"scope": "turn", "reason": "桌宠 Esc 叫停"},
        )
        return bool(isinstance(payload, dict) and payload.get("cancelled"))

    # —— 审批与问答（轮询） ——

    def pending_approvals(self, session_id: str) -> list[dict[str, Any]]:
        payload = self._request("GET", f"/sessions/{session_id}/approvals")
        return (
            [item for item in payload if isinstance(item, dict)]
            if isinstance(payload, list)
            else []
        )

    def decide(self, session_id: str, call_id: str, *, approved: bool) -> bool:
        payload = self._request(
            "POST",
            f"/sessions/{session_id}/approvals/{call_id}",
            json_body={"approved": approved},
        )
        return bool(isinstance(payload, dict) and payload.get("resolved"))

    def pending_questions(self, session_id: str) -> list[dict[str, Any]]:
        payload = self._request("GET", f"/sessions/{session_id}/questions")
        return (
            [item for item in payload if isinstance(item, dict)]
            if isinstance(payload, list)
            else []
        )

    def answer(self, session_id: str, question_id: str, answers: list[str]) -> bool:
        payload = self._request(
            "POST",
            f"/sessions/{session_id}/questions/{question_id}/answer",
            json_body={"answers": answers},
        )
        return bool(isinstance(payload, dict) and payload.get("resolved"))

    # —— 真实操作轨迹（SSE 长连接） ——

    def iter_trajectory(
        self,
        *,
        since: int = 0,
        session_id: str = "",
        stop: threading.Event | None = None,
    ) -> Iterator[dict[str, Any]]:
        """连接 `/pet/trajectory` 并逐条产出轨迹事件（阻塞直到连接断开）。

        `stop` 置位后在下一条事件到来时退出；SSE 连接本身的阻塞读无法打断，
        调用方线程设为 daemon 即可随进程退出。
        """
        params: dict[str, Any] = {"since": int(since)}
        if session_id:
            params["session_id"] = session_id
        try:
            with self._client().stream(
                "GET",
                "/pet/trajectory",
                params=params,
                timeout=httpx.Timeout(10.0, read=None),
                headers=_EVENT_STREAM_HEADERS,
            ) as response:
                if response.status_code >= 400:
                    detail = _error_detail(response)
                    raise BackendError(detail, status=response.status_code)
                for name, data in parse_sse(response):
                    if stop is not None and stop.is_set():
                        return
                    if name == "pet/trajectory" and isinstance(data, dict):
                        yield data
        except httpx.HTTPError as exc:
            raise BackendError(f"轨迹流中断：{exc.__class__.__name__}") from exc


def _error_detail(response: httpx.Response) -> str:
    try:
        payload = response.json()
    except ValueError:
        payload = None
    if isinstance(payload, dict):
        detail = payload.get("detail")
        if isinstance(detail, str) and detail.strip():
            return detail.strip()[:200]
    if response.status_code == 409:
        return "会话正在执行中（409）"
    return f"后端返回 {response.status_code}"
