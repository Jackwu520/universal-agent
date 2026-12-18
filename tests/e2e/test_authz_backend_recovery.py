"""TASK-08 真实后台进程验证：审批等待跨重启恢复并继续真实工具执行。

后端是独立子进程，模型是本地 OpenAI-compatible SSE HTTP 服务；只有模型脚本
是确定的，审批持久化、API、权限判定与 ToolExecutor 都走真实代码。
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


def _post_message(url: str, session_id: str, text: str, box: dict[str, Any]) -> None:
    try:
        box["response"] = httpx.post(
            f"{url}/sessions/{session_id}/messages",
            json={"text": text},
            timeout=60.0,
        )
    except Exception as exc:  # 线程里不能让异常静默丢失
        box["error"] = exc


def _drive_with_approval(url: str, session_id: str, text: str) -> None:
    box: dict[str, Any] = {}
    import threading

    thread = threading.Thread(target=_post_message, args=(url, session_id, text, box), daemon=True)
    thread.start()
    pending = _wait_until(
        lambda: httpx.get(f"{url}/authz/approvals", timeout=5.0).json(),
        what="pending approval",
        timeout=25.0,
    )
    assert pending, "high-risk tool call must create a pending approval"
    decision = httpx.post(
        f"{url}/authz/approvals/{pending[0]['id']}/decide",
        json={"approved": True},
        timeout=5.0,
    )
    assert decision.status_code == 200, decision.text
    thread.join(timeout=30.0)
    assert not thread.is_alive(), "turn did not finish after approval"
    assert "error" not in box, box.get("error")
    assert box["response"].status_code == 200, box["response"].text


@pytest.mark.slow
def test_real_backend_pending_approval_survives_restart_and_resumes(tmp_path: Path) -> None:
    home = tmp_path / "home"
    workspace = home / "workspace"
    workspace.mkdir(parents=True)

    def script() -> list[str]:
        return [
            _sse_tool_call("call_write", "write_file", {"path": "authz.txt", "content": "OK"}),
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
            created = httpx.post(f"{backend1.url}/sessions", json={"title": "authz"}, timeout=5)
            assert created.status_code == 200
            session_id = created.json()["session_id"]

            box: dict[str, Any] = {}
            import threading

            thread = threading.Thread(
                target=_post_message,
                args=(backend1.url, session_id, "把 OK 写入 authz.txt", box),
                daemon=True,
            )
            thread.start()
            pending = _wait_until(
                lambda: httpx.get(f"{backend1.url}/authz/approvals", timeout=5.0).json(),
                what="first pending approval",
                timeout=25.0,
            )
            assert pending and pending[0]["tool"] == "write_file"
            assert not (workspace / "authz.txt").exists()
            # 进程在审批等待期被硬杀，等待中的 future 必须丢失后才算真正恢复场景。
            _kill(backend1.proc)
            backend1.proc.wait(timeout=10.0)
            thread.join(timeout=5.0)
        finally:
            _kill(backend1.proc)
    finally:
        model1.close()

    assert not (workspace / "authz.txt").exists(), "未批准的写入不得产生副作用"
    # 硬杀会留下控制文件；真正重启前清理，模拟异常退出后的冷启动。
    for stale in (home / "data" / "backend.json", home / "data" / "ui-port"):
        if stale.exists():
            stale.unlink()

    model2 = _DeterministicOpenAiServer(script())
    env2 = {**env, "UA_LLM_BASE_URL": model2.base_url}
    try:
        backend2 = _start_backend(home, extra_env=env2)
        try:
            recovered = httpx.get(f"{backend2.url}/authz/approvals", timeout=5.0).json()
            assert [item["id"] for item in recovered] == [pending[0]["id"]]
            decision = httpx.post(
                f"{backend2.url}/authz/approvals/{pending[0]['id']}/decide",
                json={"approved": True},
                timeout=5.0,
            )
            assert decision.status_code == 200, decision.text
            snapshot = httpx.get(f"{backend2.url}/authz", timeout=5.0).json()
            assert any(item["kind"] == "approval_approved" for item in snapshot["audit"])
            assert not (workspace / "authz.txt").exists()

            # 恢复后重新发起同一意图：审批记录已被消费，新调用必须重新走审批，
            # 批准后真实工具才写文件（不复用旧批准，也不靠放宽权限绕过）。
            _drive_with_approval(backend2.url, session_id, "继续把 OK 写入 authz.txt")
            assert (workspace / "authz.txt").read_text(encoding="utf-8") == "OK"
        finally:
            _kill(backend2.proc)
    finally:
        model2.close()
