"""env 接线与 API 测试：Runtime 装配 + `GET/POST/PUT/DELETE /env` + 完整 turn 注入。

聚焦两件事：
- 模型侧：`env_create` / `env_list` 经服务袋拿到 `EnvVarStore`，全程看不到值；
- 宿主侧：PUT 只写值，响应 / 列表 / 工具结果都不回显值；管理面守卫缺凭据 403。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from fakes.fake_llm import FakeLlm, text_stream, tool_stream
from universal_agent.bootstrap.application import Runtime
from universal_agent.config.settings import Settings
from universal_agent.interfaces.api.app import create_app
from universal_agent.model.registry import LlmRegistry, ModelCapability, ModelSelection
from universal_agent.security.env_store import EnvVarStore
from universal_agent.security.permission import PermissionMode
from universal_agent.session.events import SessionEventType, TurnEndReason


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
        tool_discovery_threshold=100_000,
    )


async def _runtime(tmp_path: Path, script: list[Any] | None = None) -> tuple[Runtime, FakeLlm]:
    fake = FakeLlm(script or [])
    registry = LlmRegistry()
    registry.register(
        fake,
        name="fake",
        make_default=ModelSelection(
            provider="fake",
            model="env-test-model",
            capability=ModelCapability(image_input=True),
        ),
    )
    return await Runtime.create(_settings(tmp_path), llm=registry), fake


async def test_runtime_registers_env_store_and_tools(tmp_path: Path) -> None:
    runtime, _fake = await _runtime(tmp_path)
    try:
        assert isinstance(runtime.env_store, EnvVarStore)
        assert {"env_list", "env_create"} <= set(runtime.tools.names)
        assert runtime.tools.require("env_list").category == "env"
        assert runtime.tools.require("env_create").category == "env"
    finally:
        await runtime.close()


async def test_runtime_turn_injects_env_store_and_never_returns_value(tmp_path: Path) -> None:
    script: list[Any] = [
        tool_stream([("c1", "env_create", {"name": "DEMO_KEY", "description": "演示用密钥"})]),
        tool_stream([("c2", "env_list", {})]),
        text_stream("已登记 DEMO_KEY"),
    ]
    runtime, fake = await _runtime(tmp_path, script)
    try:
        assert runtime.env_store is not None
        # 宿主侧先登记并填好一个值（模拟用户在设置里填写），模型随后列表也看不到值。
        runtime.env_store.create("HOST_VAR", "宿主侧密钥")
        runtime.env_store.set_value("HOST_VAR", "top-secret-value-xyz")
        log = await runtime.new_session(title="env-wiring")
        agent = runtime.agent(log)
        agent.send("帮我登记 DEMO_KEY")
        result = await agent.run_turn()

        assert result is not None and result.reason is TurnEndReason.COMPLETED
        assert result.error is None
        assert {"env_list", "env_create"} <= {schema.name for schema in fake.requests[0].tools}
        results = [event for event in log.events if event.type is SessionEventType.TOOL_RESULT]
        assert len(results) == 2
        for event in results:
            assert event.tool_result_code() is None
            text = event.message().text
            assert "top-secret-value-xyz" not in text
        listed = results[1].message().text
        assert "已登记环境变量 2 个" in listed
        assert "HOST_VAR（已填值）：宿主侧密钥" in listed
        assert "DEMO_KEY（未填值）：演示用密钥" in listed
    finally:
        await runtime.close()


async def test_env_api_create_list_set_delete_never_echoes_value(tmp_path: Path) -> None:
    runtime, _fake = await _runtime(tmp_path)
    app = create_app(_settings(tmp_path), runtime=runtime)
    headers = {"x-ua-control-token": app.state.admin_token}  # type: ignore[attr-defined]
    try:
        with TestClient(app, client=("127.0.0.1", 50000)) as client:
            empty = client.get("/env", headers=headers)
            assert empty.status_code == 200, empty.text
            assert empty.json() == {"count": 0, "variables": []}

            created = client.post(
                "/env",
                headers=headers,
                json={"name": "OPENAI_API_KEY", "description": "OpenAI 兼容接口密钥"},
            )
            assert created.status_code == 201, created.text
            body = created.json()
            assert body["variable"]["name"] == "OPENAI_API_KEY"
            assert body["variable"]["has_value"] is False
            assert "value" not in body["variable"]

            duplicate = client.post(
                "/env",
                headers=headers,
                json={"name": "OPENAI_API_KEY", "description": "重复"},
            )
            assert duplicate.status_code == 409
            assert duplicate.json()["detail"]["code"] == "ENV_VAR_EXISTS"

            invalid = client.post(
                "/env",
                headers=headers,
                json={"name": "bad-name", "description": "x"},
            )
            assert invalid.status_code == 400
            assert invalid.json()["detail"]["code"] == "INVALID_ENV_VAR"

            secret = "sk-api-live-secret-999"
            written = client.put("/env/OPENAI_API_KEY", headers=headers, json={"value": secret})
            assert written.status_code == 200, written.text
            written_body = written.json()
            assert written_body["value_written"] is True
            assert written_body["variable"]["has_value"] is True
            assert "value" not in written_body["variable"]
            assert secret not in written.text

            # 值落到了存储里（只有宿主内部 get_value 能读），但列表仍不回显。
            assert runtime.env_store is not None
            assert runtime.env_store.get_value("OPENAI_API_KEY") == secret
            listed = client.get("/env", headers=headers)
            assert listed.status_code == 200
            assert listed.json()["count"] == 1
            assert listed.json()["variables"][0]["has_value"] is True
            assert secret not in listed.text
            assert "value" not in listed.json()["variables"][0]

            missing = client.put("/env/NOT_CREATED", headers=headers, json={"value": "x"})
            assert missing.status_code == 404
            assert missing.json()["detail"]["code"] == "ENV_VAR_NOT_FOUND"

            # 校验失败（空值）走 Pydantic 422，同样不会回显任何值。
            blank = client.put("/env/OPENAI_API_KEY", headers=headers, json={"value": ""})
            assert blank.status_code == 422

            deleted = client.delete("/env/OPENAI_API_KEY", headers=headers)
            assert deleted.status_code == 200
            assert deleted.json() == {"deleted": True, "name": "OPENAI_API_KEY"}
            assert runtime.env_store.get_value("OPENAI_API_KEY") is None

            again = client.delete("/env/OPENAI_API_KEY", headers=headers)
            assert again.status_code == 404
    finally:
        await runtime.close()


async def test_env_api_write_routes_require_trusted_origin(tmp_path: Path) -> None:
    """W1 S-06：/env 写路由叠加可信来源（跨源 403）；无 token 403；本机无 Origin 带 token 照常通过。"""
    runtime, _fake = await _runtime(tmp_path)
    app = create_app(_settings(tmp_path), runtime=runtime)
    token = app.state.admin_token  # type: ignore[attr-defined]
    headers = {"x-ua-control-token": token}
    try:
        with TestClient(app, client=("127.0.0.1", 50000)) as client:
            writes: list[tuple[str, str, dict[str, str] | None]] = [
                ("POST", "/env", {"name": "TRUSTED_VAR", "description": "可信来源测试"}),
                ("PUT", "/env/TRUSTED_VAR", {"value": "v1"}),
                ("DELETE", "/env/TRUSTED_VAR", None),
            ]

            # 无 token：全部 403 ADMIN_TOKEN_INVALID。
            for method, path, payload in writes:
                resp = client.request(method, path, json=payload)
                assert resp.status_code == 403, (method, path, resp.text)
                assert resp.json()["detail"]["code"] == "ADMIN_TOKEN_INVALID"

            # 跨源（恶意 Origin / Referer）：即使带对管理凭据也 403 UNTRUSTED_ORIGIN。
            for bad_source in (
                {"Origin": "https://evil.example"},
                {"Referer": "https://evil.example/page"},
            ):
                for method, path, payload in writes:
                    blocked = client.request(
                        method, path, headers={**headers, **bad_source}, json=payload
                    )
                    assert blocked.status_code == 403, (method, path, blocked.text)
                    assert blocked.json()["detail"]["code"] == "UNTRUSTED_ORIGIN"

            # 本机回环 + token + 无 Origin（本地 CLI / 桌面路径）照常通过。
            created = client.post("/env", headers=headers, json=writes[0][2])
            assert created.status_code == 201, created.text
            written = client.put("/env/TRUSTED_VAR", headers=headers, json={"value": "v1"})
            assert written.status_code == 200, written.text
            deleted = client.delete("/env/TRUSTED_VAR", headers=headers)
            assert deleted.status_code == 200, deleted.text

            # 本机回环来源（浏览器同源页面）也通过；列表读取保持原管理面守卫。
            origin_headers = {**headers, "Origin": "http://127.0.0.1:5173"}
            created = client.post("/env", headers=origin_headers, json=writes[0][2])
            assert created.status_code == 201, created.text
            listed = client.get("/env", headers=headers)
            assert listed.status_code == 200
            assert listed.json()["count"] == 1
    finally:
        await runtime.close()


async def test_env_api_requires_admin_token_and_loopback(tmp_path: Path) -> None:
    runtime, _fake = await _runtime(tmp_path)
    app = create_app(_settings(tmp_path), runtime=runtime)
    try:
        with TestClient(app, client=("127.0.0.1", 50001)) as client:
            no_token = client.get("/env")
            assert no_token.status_code == 403
            assert no_token.json()["detail"]["code"] == "ADMIN_TOKEN_INVALID"

            wrong = client.post(
                "/env",
                headers={"x-ua-control-token": "wrong"},
                json={"name": "X", "description": "d"},
            )
            assert wrong.status_code == 403
        with TestClient(app, client=("10.0.0.5", 50001)) as remote:
            remote_resp = remote.get(
                "/env",
                headers={"x-ua-control-token": app.state.admin_token},  # type: ignore[attr-defined]
            )
            assert remote_resp.status_code == 403
    finally:
        await runtime.close()
