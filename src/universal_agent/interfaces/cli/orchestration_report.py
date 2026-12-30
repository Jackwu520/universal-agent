"""worker 侧编排通道客户端：把收尾块/中途提问送到本机后端的 `internal` 通道。

独立可导入（不启动 Runtime、不抢写者锁）：`ua orchestration report|ask` 与测试共用。

发现规则：
- 数据目录：显式参数 > 环境变量 `UA_DATA_DIR`（宿主派发给 worker 的子进程环境）>
  `Settings.load().data_dir`；
- 后端地址：显式 `base_url` > `<data_dir>/ui-port` 记录的端口（`http://127.0.0.1:<port>`）；
- 令牌：从同一数据目录的 `orchestration.db` 读取 `report_token()`（与后端共享同一值）。
"""

from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.request
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from universal_agent.orchestration.store import OrchestrationStore


def resolve_data_dir(explicit: str | Path | None = None) -> Path:
    if explicit is not None and str(explicit).strip():
        return Path(explicit)
    env = os.environ.get("UA_DATA_DIR", "").strip()
    if env:
        return Path(env)
    from universal_agent.config.settings import Settings

    return Settings.load().data_dir


def _backend_base_url(data_dir: Path) -> str:
    try:
        port = int((data_dir / "ui-port").read_text(encoding="utf-8").strip())
    except (OSError, ValueError) as exc:
        raise RuntimeError("找不到运行中的本机后端（数据目录缺少 ui-port）") from exc
    if not 1024 < port < 65536:
        raise RuntimeError(f"本机后端端口无效：{port}")
    return f"http://127.0.0.1:{port}"


def _channel_token(directory: Path) -> str:
    store = OrchestrationStore(directory)
    try:
        return store.report_token()
    finally:
        store.close()


def _request_json(
    method: str,
    url: str,
    token: str,
    payload: dict[str, Any] | None = None,
    *,
    timeout_s: float = 10.0,
    action: str = "上报",
) -> dict[str, Any]:
    """发一次内部通道 JSON 请求；网络/HTTP 错误统一抛 `RuntimeError`。"""
    body = None if payload is None else json.dumps(payload, ensure_ascii=False).encode("utf-8")
    headers = {"x-ua-orch-token": token}
    if body is not None:
        headers["content-type"] = "application/json"
    request = urllib.request.Request(url, data=body, method=method, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=timeout_s) as response:
            raw = response.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"{action}失败（HTTP {exc.code}）：{detail[:300]}") from exc
    except OSError as exc:
        raise RuntimeError(f"无法连接本机后端：{exc}") from exc
    try:
        parsed = json.loads(raw)
    except ValueError:
        return {"raw": raw}
    return dict(parsed) if isinstance(parsed, dict) else {"raw": parsed}


def post_orchestration_report(
    *,
    dispatch_id: str,
    outcome: str,
    summary: str = "",
    files: Sequence[str] = (),
    data_dir: str | Path | None = None,
    base_url: str | None = None,
    timeout_s: float = 10.0,
) -> dict[str, Any]:
    """向本机后端上报一次派发的收尾块；返回后端响应（settled/dispatch/task）。

    网络/HTTP 错误统一抛 `RuntimeError`（带状态码与后端 detail 摘要），供 CLI 转成
    非零退出码；成功时返回解析后的 JSON。
    """
    directory = resolve_data_dir(data_dir)
    base = base_url or _backend_base_url(directory)
    url = f"{base.rstrip('/')}/internal/orchestration/dispatches/{dispatch_id.strip()}/report"
    payload = {
        "outcome": outcome.strip(),
        "summary": summary,
        "files": [item.strip() for item in files if item.strip()],
    }
    return _request_json("POST", url, _channel_token(directory), payload, timeout_s=timeout_s)


def ask_orchestration_question(
    *,
    dispatch_id: str,
    question: str,
    options: Sequence[str] = (),
    data_dir: str | Path | None = None,
    base_url: str | None = None,
    timeout_s: float = 10.0,
) -> dict[str, Any]:
    """向本机后端登记一次 worker 中途提问；返回 `{"question": {...}}`。"""
    directory = resolve_data_dir(data_dir)
    base = base_url or _backend_base_url(directory)
    url = f"{base.rstrip('/')}/internal/orchestration/dispatches/{dispatch_id.strip()}/ask"
    payload = {
        "question": question.strip(),
        "options": [item.strip() for item in options if item.strip()],
    }
    return _request_json(
        "POST", url, _channel_token(directory), payload, timeout_s=timeout_s, action="提问"
    )


def fetch_orchestration_question(
    question_id: str,
    *,
    data_dir: str | Path | None = None,
    base_url: str | None = None,
    timeout_s: float = 10.0,
) -> dict[str, Any]:
    """读取一次提问的当前状态（worker 轮询答复用）；返回 `{"question": {...}}`。"""
    directory = resolve_data_dir(data_dir)
    base = base_url or _backend_base_url(directory)
    url = f"{base.rstrip('/')}/internal/orchestration/questions/{question_id.strip()}"
    return _request_json(
        "GET",
        url,
        _channel_token(directory),
        None,
        timeout_s=timeout_s,
        action="查询答复",
    )


def wait_for_orchestration_answer(
    question_id: str,
    *,
    data_dir: str | Path | None = None,
    base_url: str | None = None,
    poll_s: float = 0.5,
    timeout_s: float = 300.0,
) -> dict[str, Any]:
    """轮询提问直到 `answered` / `expired` 或超时；超时抛 `RuntimeError`。返回提问记录。"""
    directory = resolve_data_dir(data_dir)
    base = base_url or _backend_base_url(directory)
    deadline = time.monotonic() + max(0.1, timeout_s)
    while True:
        payload = fetch_orchestration_question(
            question_id, data_dir=directory, base_url=base, timeout_s=10.0
        )
        raw = payload.get("question")
        record: dict[str, Any] = raw if isinstance(raw, dict) else {}
        if record.get("status") in ("answered", "expired"):
            return record
        if time.monotonic() >= deadline:
            raise RuntimeError(f"等待答复超时（{int(timeout_s)} 秒）：提问 {question_id}")
        time.sleep(max(0.05, poll_s))


def check_orchestration_inbox(
    dispatch_id: str,
    *,
    peek: bool = False,
    ack: bool = False,
    limit: int = 100,
    data_dir: str | Path | None = None,
    base_url: str | None = None,
    timeout_s: float = 10.0,
) -> dict[str, Any]:
    """读取派发收件箱（默认把返回的消息标为已读；`ack=True` 再逐条确认收到）。

    返回 `{"messages": [...], "acked": n}`；`ack=True` 时确认失败会抛 `RuntimeError`。
    """
    directory = resolve_data_dir(data_dir)
    base = base_url or _backend_base_url(directory)
    token = _channel_token(directory)
    url = (
        f"{base.rstrip('/')}/internal/orchestration/dispatches/{dispatch_id.strip()}/inbox"
        f"?peek={'true' if peek else 'false'}&limit={max(1, int(limit))}"
    )
    payload = _request_json("GET", url, token, None, timeout_s=timeout_s, action="读取消息")
    raw_messages = payload.get("messages")
    messages: list[dict[str, Any]] = (
        [dict(item) for item in raw_messages if isinstance(item, dict)]
        if isinstance(raw_messages, list)
        else []
    )
    acked = 0
    if ack:
        for item in messages:
            message_id = str(item.get("id") or "")
            if not message_id:
                continue
            ack_orchestration_message(
                message_id,
                dispatch_id=dispatch_id,
                data_dir=directory,
                base_url=base,
                timeout_s=timeout_s,
            )
            acked += 1
    return {"messages": messages, "acked": acked}


def ack_orchestration_message(
    message_id: str,
    *,
    dispatch_id: str,
    data_dir: str | Path | None = None,
    base_url: str | None = None,
    timeout_s: float = 10.0,
) -> dict[str, Any]:
    """以派发身份确认收到某条邮件（幂等）；返回后端响应。"""
    directory = resolve_data_dir(data_dir)
    base = base_url or _backend_base_url(directory)
    url = f"{base.rstrip('/')}/internal/orchestration/messages/{message_id.strip()}/ack"
    return _request_json(
        "POST",
        url,
        _channel_token(directory),
        {"dispatch_id": dispatch_id.strip()},
        timeout_s=timeout_s,
        action="确认消息",
    )


def send_orchestration_message(
    *,
    dispatch_id: str,
    subject: str,
    body: str = "",
    message_type: str = "status",
    to: str = "",
    reply_to: str | None = None,
    data_dir: str | Path | None = None,
    base_url: str | None = None,
    timeout_s: float = 10.0,
) -> dict[str, Any]:
    """以 worker 派发身份给协调者/群聊发一条消息；返回 `{"message": {...}}`。"""
    directory = resolve_data_dir(data_dir)
    base = base_url or _backend_base_url(directory)
    url = f"{base.rstrip('/')}/internal/orchestration/dispatches/{dispatch_id.strip()}/messages"
    payload: dict[str, Any] = {
        "subject": subject.strip(),
        "body": body,
        "type": message_type.strip() or "status",
        "to": to.strip(),
    }
    if reply_to:
        payload["reply_to"] = reply_to.strip()
    return _request_json(
        "POST", url, _channel_token(directory), payload, timeout_s=timeout_s, action="发送消息"
    )


__all__ = [
    "ack_orchestration_message",
    "ask_orchestration_question",
    "check_orchestration_inbox",
    "fetch_orchestration_question",
    "post_orchestration_report",
    "resolve_data_dir",
    "send_orchestration_message",
    "wait_for_orchestration_answer",
]
