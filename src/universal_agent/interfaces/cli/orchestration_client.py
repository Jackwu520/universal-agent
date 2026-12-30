"""编排控制面客户端：把 `ua orchestration ...` 子命令接到本机后端的编排 HTTP 路由。

与 worker 侧 `orchestration_report.py`（`/internal/...` 上报令牌通道）分开：
本客户端面向管理员 / coordinator，从 `<data_dir>/backend.json` 读取端口与管理令牌
（`X-UA-Control-Token`），只访问本机回环后端。后端未启动时直接报错并提示先启动后端。
"""

from __future__ import annotations

import json
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

from universal_agent.interfaces.api.common import ADMIN_TOKEN_HEADER
from universal_agent.interfaces.api.server import read_control
from universal_agent.interfaces.cli.orchestration_report import resolve_data_dir

DEFAULT_TIMEOUT_S = 30.0
_NO_BACKEND_MESSAGE = (
    "找不到运行中的本机后端（数据目录缺少 backend.json）；请先启动后端（桌面端或独立后端）"
)


class OrchestrationClientError(RuntimeError):
    """客户端错误（找不到后端、HTTP 失败等）；消息可直接展示给用户。"""


def _detail_text(body: str) -> str:
    """把 FastAPI 错误体（`{"detail": {"code","message"}}` 或字符串）压成一行说明。"""
    try:
        parsed: Any = json.loads(body)
    except ValueError:
        return body.strip()[:300]
    detail = parsed.get("detail") if isinstance(parsed, dict) else None
    if isinstance(detail, dict):
        code = str(detail.get("code") or "")
        message = str(detail.get("message") or "")
        return f"{code}：{message}" if code and message else (code or message or body[:300])
    if isinstance(detail, str):
        return detail
    return body.strip()[:300]


class OrchestrationClient:
    """本机编排管理面 HTTP 客户端（回环 + `backend.json` 管理令牌）。"""

    def __init__(
        self,
        *,
        data_dir: str | Path | None = None,
        base_url: str | None = None,
        token: str | None = None,
        timeout_s: float = DEFAULT_TIMEOUT_S,
    ) -> None:
        directory = resolve_data_dir(data_dir)
        if base_url is None:
            info = read_control(directory)
            if info is None:
                raise OrchestrationClientError(_NO_BACKEND_MESSAGE)
            base_url = f"http://127.0.0.1:{info['port']}"
            if token is None:
                token = info["token"]
        self.base_url = base_url.rstrip("/")
        self.token = (token or "").strip()
        self.timeout_s = timeout_s

    def request(
        self,
        method: str,
        path: str,
        payload: dict[str, Any] | None = None,
        *,
        timeout_s: float | None = None,
    ) -> dict[str, Any]:
        """发一次 JSON 请求；网络/HTTP 错误统一抛 `OrchestrationClientError`。"""
        body = None if payload is None else json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers = {"accept": "application/json"}
        if body is not None:
            headers["content-type"] = "application/json"
        if self.token:
            headers[ADMIN_TOKEN_HEADER] = self.token
        request = urllib.request.Request(
            f"{self.base_url}{path}", data=body, method=method, headers=headers
        )
        timeout = self.timeout_s if timeout_s is None else timeout_s
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                raw = response.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")
            raise OrchestrationClientError(f"HTTP {exc.code}：{_detail_text(detail)}") from exc
        except OSError as exc:
            raise OrchestrationClientError(f"无法连接本机后端：{exc}") from exc
        if not raw.strip():
            return {}
        try:
            parsed: Any = json.loads(raw)
        except ValueError:
            return {"raw": raw}
        return parsed if isinstance(parsed, dict) else {"raw": parsed}

    # —— 各编排动作（与 HTTP 路由一一对应） ——

    def view(self, session_id: str) -> dict[str, Any]:
        return self.request("GET", f"/sessions/{_seg(session_id)}/orchestration")

    def create_task(
        self,
        session_id: str,
        *,
        spec: str,
        title: str | None = None,
        task_id: str | None = None,
        deps: list[str] | None = None,
        parent_id: str | None = None,
        assignee: str | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {"spec": spec, "deps": list(deps or [])}
        if title:
            payload["title"] = title
        if task_id:
            payload["task_id"] = task_id
        if parent_id:
            payload["parent_id"] = parent_id
        if assignee:
            payload["assignee"] = assignee
        return self.request("POST", f"/sessions/{_seg(session_id)}/orchestration/tasks", payload)

    def dispatch_task(
        self,
        session_id: str,
        task_id: str,
        *,
        participant: str,
        prompt: str | None = None,
        timeout_s: float | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {"participant": participant}
        if prompt:
            payload["prompt"] = prompt
        path = f"/sessions/{_seg(session_id)}/orchestration/tasks/{_seg(task_id)}/dispatch"
        return self.request("POST", path, payload, timeout_s=timeout_s)

    def task_output(self, session_id: str, task_id: str) -> dict[str, Any]:
        path = f"/sessions/{_seg(session_id)}/orchestration/tasks/{_seg(task_id)}/output"
        return self.request("GET", path)

    def create_gate(
        self,
        session_id: str,
        task_id: str,
        *,
        question: str,
        options: list[str] | None = None,
    ) -> dict[str, Any]:
        path = f"/sessions/{_seg(session_id)}/orchestration/tasks/{_seg(task_id)}/gate"
        return self.request("POST", path, {"question": question, "options": list(options or [])})

    def resolve_gate(self, session_id: str, gate_id: str, *, resolution: str) -> dict[str, Any]:
        path = f"/sessions/{_seg(session_id)}/orchestration/gates/{_seg(gate_id)}/resolve"
        return self.request("POST", path, {"resolution": resolution})

    def send_message(
        self,
        session_id: str,
        *,
        subject: str,
        body: str = "",
        to: str = "",
        message_type: str = "status",
        sender: str = "user",
        reply_to: str | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "subject": subject,
            "body": body,
            "to": to,
            "type": message_type,
            "sender": sender,
        }
        if reply_to:
            payload["reply_to"] = reply_to
        return self.request("POST", f"/sessions/{_seg(session_id)}/orchestration/messages", payload)

    def inbox(
        self,
        session_id: str,
        *,
        reader: str = "user",
        peek: bool = False,
        limit: int = 100,
    ) -> dict[str, Any]:
        query = urllib.parse.urlencode(
            {
                "reader": reader,
                "peek": "true" if peek else "false",
                "limit": max(1, int(limit)),
            }
        )
        return self.request("GET", f"/sessions/{_seg(session_id)}/orchestration/inbox?{query}")

    def ack_message(
        self,
        session_id: str,
        message_id: str,
        *,
        reader: str = "user",
        ack: bool = True,
    ) -> dict[str, Any]:
        path = f"/sessions/{_seg(session_id)}/orchestration/messages/{_seg(message_id)}/ack"
        return self.request("POST", path, {"reader": reader, "ack": ack})

    def list_questions(self, session_id: str, *, status: str | None = None) -> dict[str, Any]:
        path = f"/sessions/{_seg(session_id)}/orchestration/questions"
        if status:
            path += f"?status={urllib.parse.quote(status.strip(), safe='')}"
        return self.request("GET", path)

    def answer_question(
        self,
        session_id: str,
        question_id: str,
        *,
        answer: str,
        answered_by: str | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {"answer": answer}
        if answered_by:
            payload["answered_by"] = answered_by
        path = f"/sessions/{_seg(session_id)}/orchestration/questions/{_seg(question_id)}/answer"
        return self.request("POST", path, payload)


def _seg(value: str) -> str:
    """路径段编码：id 里的 `/`、`?` 不能破坏路由。"""
    return urllib.parse.quote(value.strip(), safe="")


__all__ = [
    "DEFAULT_TIMEOUT_S",
    "OrchestrationClient",
    "OrchestrationClientError",
]
