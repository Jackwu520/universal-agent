"""`POST /sessions/{id}/cancel` 敏感入口守卫（W1 S-06 / F-14 / Q-01）。

管理写入要求「可信来源 + 本机回环 + 管理凭据」：
- 无 token → 403 ADMIN_TOKEN_INVALID；
- 跨源（恶意 Origin / Referer）→ 403 UNTRUSTED_ORIGIN，即使凭据正确；
- 非回环客户端 → 403 LOCAL_LOOPBACK_ONLY；
- 「回环 + token、无 Origin」的本地 CLI / 桌面路径照常可用（Q-01）。
"""

from __future__ import annotations

import asyncio
from pathlib import Path

from fastapi.testclient import TestClient

from fakes.fake_llm import FakeLlm
from universal_agent.bootstrap.application import Runtime
from universal_agent.config.settings import Settings
from universal_agent.interfaces.api.app import create_app
from universal_agent.model.registry import LlmRegistry, ModelSelection
from universal_agent.security.permission import PermissionMode

SELECTION = ModelSelection(provider="fake", model="m")
LOOPBACK = ("127.0.0.1", 50000)
REMOTE = ("203.0.113.9", 50000)


def _settings(tmp_path: Path) -> Settings:
    data = tmp_path / ".ua"
    return Settings(
        workspace=tmp_path,
        env_file=tmp_path / ".env",
        data_dir=data,
        skills_dir=data / "skills",
        memory_file=data / "memory.jsonl",
        permission=PermissionMode.ALLOW,
        task_driver=False,
    )


async def _runtime(tmp_path: Path) -> tuple[Runtime, str]:
    fake = FakeLlm([])
    registry = LlmRegistry()
    registry.register(fake, name="fake", make_default=SELECTION)
    runtime = await Runtime.create(_settings(tmp_path), llm=registry)
    log = await runtime.new_session(title="cancel-guard")
    return runtime, str(log.session_id)


def test_cancel_requires_admin_token_on_loopback(tmp_path: Path) -> None:
    runtime, sid = asyncio.run(_runtime(tmp_path))
    app = create_app(_settings(tmp_path), runtime=runtime)
    token = app.state.admin_token  # type: ignore[attr-defined]
    try:
        with TestClient(app, client=LOOPBACK) as client:
            # 无 token（无论带不带请求体）一律 403，不进入取消逻辑。
            no_body = client.post(f"/sessions/{sid}/cancel")
            assert no_body.status_code == 403, no_body.text
            assert no_body.json()["detail"]["code"] == "ADMIN_TOKEN_INVALID"

            wrong = client.post(
                f"/sessions/{sid}/cancel",
                headers={"x-ua-control-token": "wrong-token"},
                json={"scope": "all"},
            )
            assert wrong.status_code == 403
            assert wrong.json()["detail"]["code"] == "ADMIN_TOKEN_INVALID"

            # 回环 + token + 无 Origin：本地 CLI / 桌面路径照常通过（旧响应形状保持）。
            ok = client.post(
                f"/sessions/{sid}/cancel",
                headers={"x-ua-control-token": token},
            )
            assert ok.status_code == 200, ok.text
            assert ok.json() == {"cancelled": False}

            ok_scoped = client.post(
                f"/sessions/{sid}/cancel",
                headers={"x-ua-control-token": token},
                json={"scope": "all", "reason": "用户停止"},
            )
            assert ok_scoped.status_code == 200, ok_scoped.text
            body = ok_scoped.json()
            assert body["scope"] == "all"
            assert body["cancelled"] is False
    finally:
        asyncio.run(runtime.close())


def test_cancel_rejects_cross_origin_even_with_valid_token(tmp_path: Path) -> None:
    runtime, sid = asyncio.run(_runtime(tmp_path))
    app = create_app(_settings(tmp_path), runtime=runtime)
    token = app.state.admin_token  # type: ignore[attr-defined]
    try:
        with TestClient(app, client=LOOPBACK) as client:
            for bad_source in (
                {"Origin": "https://evil.example"},
                {"Referer": "https://evil.example/page"},
            ):
                blocked = client.post(
                    f"/sessions/{sid}/cancel",
                    headers={"x-ua-control-token": token, **bad_source},
                    json={"scope": "all"},
                )
                assert blocked.status_code == 403, blocked.text
                assert blocked.json()["detail"]["code"] == "UNTRUSTED_ORIGIN"

            # 本机回环来源（同源页面）通过。
            ok = client.post(
                f"/sessions/{sid}/cancel",
                headers={"x-ua-control-token": token, "Origin": "http://127.0.0.1:5173"},
            )
            assert ok.status_code == 200, ok.text
            assert ok.json() == {"cancelled": False}
    finally:
        asyncio.run(runtime.close())


def test_cancel_rejects_non_loopback_client_even_with_valid_token(tmp_path: Path) -> None:
    runtime, sid = asyncio.run(_runtime(tmp_path))
    app = create_app(_settings(tmp_path), runtime=runtime)
    token = app.state.admin_token  # type: ignore[attr-defined]
    try:
        with TestClient(app, client=REMOTE) as remote:
            blocked = remote.post(
                f"/sessions/{sid}/cancel",
                headers={"x-ua-control-token": token},
            )
            assert blocked.status_code == 403, blocked.text
            assert blocked.json()["detail"]["code"] == "LOCAL_LOOPBACK_ONLY"

            # 非回环 + 跨源同样拒绝（来源校验先于回环校验，错误码为 UNTRUSTED_ORIGIN）。
            cross = remote.post(
                f"/sessions/{sid}/cancel",
                headers={"x-ua-control-token": token, "Origin": "https://evil.example"},
            )
            assert cross.status_code == 403
            assert cross.json()["detail"]["code"] == "UNTRUSTED_ORIGIN"
    finally:
        asyncio.run(runtime.close())
