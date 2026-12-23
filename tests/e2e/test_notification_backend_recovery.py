"""TASK-09 真实独立后端进程验证：审批通知持久化、重启恢复与自动续跑完成通知。

模型由本地确定性 OpenAI-compatible HTTP 服务提供；后端、API、授权、统一任务与
通知中心均走真实代码。不调用真实外部渠道、不发送真实消息。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import httpx
import pytest

from e2e.test_backend_process import (
    _DeterministicOpenAiServer,
    _kill,
    _sse_text,
    _sse_tool_call,
    _start_backend,
    _wait_until,
)
from universal_agent.interfaces.api import server as backend_server


def _admin_headers(data_dir: Path) -> dict[str, str]:
    info = backend_server.read_control(data_dir)
    assert info is not None and info.get("token")
    return {"x-ua-control-token": info["token"]}


def _notices(url: str) -> list[dict[str, Any]]:
    response = httpx.get(f"{url}/notifications", timeout=5.0)
    assert response.status_code == 200, response.text
    return response.json()


@pytest.mark.slow
def test_notification_survives_restart_and_approval_resume_completes(tmp_path: Path) -> None:
    home = tmp_path / "home"
    workspace = home / "workspace"
    workspace.mkdir(parents=True)

    def script() -> list[str]:
        return [
            _sse_tool_call("call_write", "write_file", {"path": "notify.txt", "content": "OK"}),
            _sse_text("已写入"),
        ]

    model1 = _DeterministicOpenAiServer(script())
    env = {
        "UA_LLM_BASE_URL": model1.base_url,
        "UA_LLM_API_KEY": "test-key",
        "UA_LLM_MODEL": "deterministic-model",
        "UA_PERMISSION": "ask",
        "UA_TASK_DRIVER": "0",
    }
    try:
        backend1 = _start_backend(home, extra_env=env)
        try:
            created = httpx.post(f"{backend1.url}/sessions", json={"title": "notify"}, timeout=5)
            assert created.status_code == 200
            session_id = created.json()["session_id"]
            admin = _admin_headers(backend1.data_dir)

            import threading

            box: dict[str, Any] = {}

            def post_message() -> None:
                try:
                    box["response"] = httpx.post(
                        f"{backend1.url}/sessions/{session_id}/messages",
                        json={"text": "把 OK 写入 notify.txt"},
                        timeout=60.0,
                    )
                except Exception as exc:  # 线程里不能让异常静默丢失
                    box["error"] = exc

            thread = threading.Thread(target=post_message, daemon=True)
            thread.start()

            pending = _wait_until(
                lambda: httpx.get(
                    f"{backend1.url}/authz/approvals", headers=admin, timeout=5.0
                ).json(),
                what="pending approval",
                timeout=25.0,
            )
            assert pending and pending[0]["tool"] == "write_file"
            approval_id = pending[0]["id"]

            # 审批请求必须真实产生统一通知，且先持久化后才允许投递。
            notices = _wait_until(
                lambda: [
                    n
                    for n in _notices(backend1.url)
                    if n["type"] == "approval_requested" and n["approval_id"] == approval_id
                ],
                what="persisted approval notification",
                timeout=15.0,
            )
            assert notices
            assert notices[0]["priority"] >= 2  # P1
            assert "open_approval" in notices[0]["actions"]
            assert not (workspace / "notify.txt").exists()

            # 模拟客户端已关闭 + 后端强杀；等待中的 future 丢失，通知仍在磁盘。
            _kill(backend1.proc)
            backend1.proc.wait(timeout=10.0)
            thread.join(timeout=5.0)
        finally:
            _kill(backend1.proc)
    finally:
        model1.close()

    for stale in (home / "data" / "backend.json", home / "data" / "ui-port"):
        if stale.exists():
            stale.unlink()

    model2 = _DeterministicOpenAiServer(script())
    try:
        backend2 = _start_backend(home, extra_env={**env, "UA_LLM_BASE_URL": model2.base_url})
        try:
            # 重启后重新连接：未消费通知与审批都从持久化状态恢复。
            restored = _wait_until(
                lambda: [
                    n
                    for n in _notices(backend2.url)
                    if n["type"] == "approval_requested" and n["approval_id"] == approval_id
                ],
                what="restored approval notification",
                timeout=15.0,
            )
            assert restored and restored[0]["id"] == notices[0]["id"]
            recovered = httpx.get(
                f"{backend2.url}/authz/approvals",
                headers=_admin_headers(backend2.data_dir),
                timeout=5.0,
            ).json()
            assert [item["id"] for item in recovered] == [approval_id]

            # 可信管理入口批准；普通通知反馈不能替代这一步。
            decision = httpx.post(
                f"{backend2.url}/authz/approvals/{approval_id}/decide",
                json={"approved": True},
                headers=_admin_headers(backend2.data_dir),
                timeout=5.0,
            )
            assert decision.status_code == 200, decision.text

            _wait_until(
                lambda: (
                    (workspace / "notify.txt").exists()
                    and (workspace / "notify.txt").read_text(encoding="utf-8") == "OK"
                ),
                what="auto-resumed notification task",
                timeout=25.0,
            )

            def approval_and_completion_types() -> set[str]:
                # 两种通知是先后写入的（批准 → 续跑写入 → 任务完成）。_wait_until 见到
                # 第一个真值就返回，只等集合非空会停在只有 approval_approved 的瞬间。
                types = {
                    n["type"]
                    for n in _notices(backend2.url)
                    if n["approval_id"] == approval_id
                    or (n["type"] == "task_completed" and n["session_id"] == session_id)
                }
                if {"approval_approved", "task_completed"} <= types:
                    return types
                return set()

            final_types = _wait_until(
                approval_and_completion_types,
                what="approval and completion notifications",
                timeout=15.0,
            )
            assert "approval_approved" in final_types
            assert "task_completed" in final_types
        finally:
            _kill(backend2.proc)
    finally:
        model2.close()
