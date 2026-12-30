"""群聊会话的工作区/只读边界回归。

- 群聊派发前把全局执行根对齐到群聊绑定的工作区（否则只读参与者报 WORKSPACE_MISMATCH）；
- 群体只读输出子会话不能被当普通会话续聊（/messages 与 /stream 均 409 READONLY_SESSION）；
- 群聊必须保留项目工作区，不能「移出工作区归属」。
"""

from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from fakes.fake_llm import FakeLlm, text_stream
from universal_agent.bootstrap.application import Runtime
from universal_agent.config.settings import Settings
from universal_agent.interfaces.api.app import create_app
from universal_agent.model.registry import LlmRegistry, ModelSelection
from universal_agent.security.permission import PermissionMode


def _settings(a: Path, b: Path) -> Settings:
    data = a / ".ua"
    return Settings(
        workspace=a,
        workspaces=(b,),
        env_file=a / ".env",
        data_dir=data,
        skills_dir=data / "skills",
        memory_file=data / "memory.jsonl",
        permission=PermissionMode.ALLOW,
        task_driver=False,
        tool_discovery_threshold=100_000,
    )


async def _runtime(a: Path, b: Path, scripts: list[list[object]]) -> Runtime:
    registry = LlmRegistry()
    registry.register(
        FakeLlm(scripts),  # type: ignore[arg-type]
        name="fake",
        make_default=ModelSelection(provider="fake", model="group-workspace-test"),
    )
    return await Runtime.create(_settings(a, b), llm=registry)


def _headers(app) -> dict[str, str]:
    return {"x-ua-control-token": app.state.admin_token}  # type: ignore[attr-defined]


def _amo_group(workspace: Path, *, routing: str = "mention") -> dict[str, object]:
    return {
        "title": "阿墨小组",
        "personal": False,
        "workspace_root": str(workspace),
        "kind": "group",
        "participants": [{"agent_id": "builtin:amo", "name": "阿墨", "role": "host"}],
        "routing": routing,
        "turn_budget": 12,
    }


async def test_group_dispatch_rebinds_execution_root_to_group_workspace(tmp_path: Path) -> None:
    """全局执行根被别的操作切走后再派发，先绑定回群聊工作区而不是 409。"""
    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir()
    b.mkdir()
    runtime = await _runtime(a, b, [text_stream("阿墨在")])
    try:
        app = create_app(_settings(a, b), runtime=runtime)
        headers = _headers(app)
        with TestClient(app, client=("127.0.0.1", 50000)) as client:
            created = client.post("/sessions", json=_amo_group(b), headers=headers)
            assert created.status_code == 200, created.text
            sid = created.json()["session_id"]
            assert runtime.execution.workspace.root == b.resolve()

            # 把全局执行根切到另一个允许目录（模拟别的会话/设置切换）。
            switched = client.post("/workspace/switch", headers=headers, json={"path": str(a)})
            assert switched.status_code == 200, switched.text
            assert runtime.execution.workspace.root == a.resolve()

            dispatched = client.post(
                f"/sessions/{sid}/group/dispatch",
                json={"prompt": "@阿墨 你好"},
                headers=headers,
            )
            assert dispatched.status_code == 200, dispatched.text
            body = dispatched.json()
            assert body["results"][0]["participant"] == "builtin:amo"
            assert body["results"][0]["status"] == "completed"
            assert body["results"][0]["text"]
            # 派发已把执行根对齐回群聊绑定的工作区。
            assert runtime.execution.workspace.root == b.resolve()
    finally:
        await runtime.close()


async def test_readonly_group_output_session_cannot_continue_as_chat(tmp_path: Path) -> None:
    """群聊只读子会话：直接发消息/流式续聊都被 409 READONLY_SESSION 拒绝。"""
    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir()
    b.mkdir()
    runtime = await _runtime(a, b, [text_stream("群里的回复"), text_stream("不该被调用")])
    try:
        app = create_app(_settings(a, b), runtime=runtime)
        headers = _headers(app)
        with TestClient(app, client=("127.0.0.1", 50000)) as client:
            created = client.post(
                "/sessions", json=_amo_group(b, routing="parallel"), headers=headers
            )
            assert created.status_code == 200, created.text
            sid = created.json()["session_id"]
            dispatched = client.post(
                f"/sessions/{sid}/group/dispatch", json={"prompt": "你好"}, headers=headers
            )
            assert dispatched.status_code == 200, dispatched.text
            child = dispatched.json()["results"][0]["output_session"]
            assert child and child != sid

            direct = client.post(f"/sessions/{child}/messages", json={"text": "继续聊"})
            assert direct.status_code == 409, direct.text
            assert direct.json()["detail"]["code"] == "READONLY_SESSION"

            streamed = client.post(f"/sessions/{child}/stream", json={"text": "继续聊"})
            assert streamed.status_code == 409, streamed.text
            assert streamed.json()["detail"]["code"] == "READONLY_SESSION"
    finally:
        await runtime.close()


async def test_group_session_cannot_detach_workspace(tmp_path: Path) -> None:
    """群聊不能「移出工作区归属」：detach 被 400 GROUP_WORKSPACE_REQUIRED 拒绝且元数据不变。"""
    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir()
    b.mkdir()
    runtime = await _runtime(a, b, [])
    try:
        app = create_app(_settings(a, b), runtime=runtime)
        headers = _headers(app)
        with TestClient(app, client=("127.0.0.1", 50000)) as client:
            created = client.post("/sessions", json=_amo_group(b), headers=headers)
            assert created.status_code == 200, created.text
            sid = created.json()["session_id"]

            rejected = client.post(
                f"/sessions/{sid}/workspace", headers=headers, json={"detach": True}
            )
            assert rejected.status_code == 400, rejected.text
            assert rejected.json()["detail"]["code"] == "GROUP_WORKSPACE_REQUIRED"

            log = await runtime.open_session(sid)
            assert log.meta.kind == "group"
            assert log.meta.cwd == str(b.resolve())
            assert log.meta.personal is False
    finally:
        await runtime.close()
