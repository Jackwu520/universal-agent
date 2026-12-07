"""HTTP API 的第二层：流式帧契约、会话管理、技能与工作区浏览。

这些端点是给 Web UI 用的，所以测的重点不是"能返回 200"，而是**返回的东西能不能被渲染**：
SSE 帧有没有类型标签、删除后列表还看不看得见、越界路径会不会被拦住。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from fakes.fake_llm import FakeLlm, text_stream, tool_stream
from universal_agent.llm.registry import LlmRegistry, ModelSelection
from universal_agent.llm.types import Usage
from universal_agent.policy.permission import PermissionMode
from universal_agent.product.api import create_app
from universal_agent.product.config import Settings
from universal_agent.product.runtime import Runtime
from universal_agent.session.store import TRASH_DIR

SELECTION = ModelSelection(provider="fake", model="m")


def settings_for(tmp_path: Path) -> Settings:
    data = tmp_path / ".ua"
    return Settings(
        workspace=tmp_path,
        env_file=tmp_path / ".env",
        data_dir=data,
        skills_dir=data / "skills",
        memory_file=data / "memory.jsonl",
        permission=PermissionMode.ALLOW,
    )


async def runtime_for(tmp_path: Path, script: list[object]) -> Runtime:
    registry = LlmRegistry()
    registry.register(FakeLlm(script), name="fake", make_default=SELECTION)
    return await Runtime.create(settings_for(tmp_path), llm=registry)


@pytest.fixture
def client(tmp_path: Path):
    runtime = asyncio_run(runtime_for(tmp_path, [text_stream("hi")]))
    app = create_app(settings_for(tmp_path), runtime=runtime)
    with TestClient(app) as test_client:
        yield test_client


def asyncio_run(coro):
    import asyncio

    return asyncio.run(coro)


def test_stream_frames_carry_event_type(tmp_path: Path) -> None:
    runtime = asyncio_run(runtime_for(tmp_path, [text_stream("hi")]))
    app = create_app(settings_for(tmp_path), runtime=runtime)
    with TestClient(app) as client:
        session_id = client.post("/sessions", json={"title": "s"}).json()["session_id"]
        frames: list[dict[str, object]] = []
        with client.stream(
            "POST", f"/sessions/{session_id}/stream", json={"text": "hi"}
        ) as response:
            assert response.status_code == 200
            for line in response.iter_lines():
                if line.startswith("data:"):
                    frames.append(json.loads(line[5:].strip()))

    assert frames, "流里必须有帧"
    # 每一帧都得自带类型：payload 之间没有共同判别字段，靠形状猜必然出错。
    assert all("type" in frame and "data" in frame for frame in frames)
    kinds = {frame["type"] for frame in frames}
    assert "agent/chunk" in kinds
    assert "agent/turn-start" in kinds
    assert "agent/turn-end" in kinds


def test_rename_session_updates_listing(client: TestClient) -> None:
    session_id = client.post("/sessions", json={"title": "旧标题"}).json()["session_id"]
    renamed = client.patch(f"/sessions/{session_id}", json={"title": "新标题"})
    assert renamed.status_code == 200
    assert renamed.json()["title"] == "新标题"

    listing = client.get("/sessions").json()
    assert listing[0]["title"] == "新标题"

    # 空标题被请求模型挡在门外，而不是写进 meta 变成列表里的空白行。
    assert client.patch(f"/sessions/{session_id}", json={"title": ""}).status_code == 422


def test_delete_moves_session_to_trash(client: TestClient, tmp_path: Path) -> None:
    session_id = client.post("/sessions", json={"title": "待删"}).json()["session_id"]

    deleted = client.delete(f"/sessions/{session_id}")
    assert deleted.status_code == 200
    assert deleted.json() == {"deleted": True}

    assert session_id not in {item["session_id"] for item in client.get("/sessions").json()}
    trash = tmp_path / ".ua" / "sessions" / TRASH_DIR
    assert trash.is_dir()
    assert any(entry.name.startswith(session_id) for entry in trash.iterdir())
    assert client.delete(f"/sessions/{session_id}").status_code == 404


def test_skills_endpoint_lists_loaded_skills(tmp_path: Path) -> None:
    skill_dir = tmp_path / ".ua" / "skills" / "coding"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text(
        "---\nname: coding\ndescription: 写代码的约定\nwhen: 重构, bug\n---\n先读再改。\n",
        encoding="utf-8",
    )
    runtime = asyncio_run(runtime_for(tmp_path, [text_stream("x")]))
    app = create_app(settings_for(tmp_path), runtime=runtime)
    with TestClient(app) as client:
        skills = client.get("/skills").json()

    assert skills == [
        {
            "name": "coding",
            "description": "写代码的约定",
            "when": ["重构", "bug"],
            "tools": [],
            "path": str(skill_dir / "SKILL.md"),
        }
    ]


def test_workspace_tree_and_text_preview(client: TestClient, tmp_path: Path) -> None:
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "main.py").write_text("print(1)\n", encoding="utf-8")
    (tmp_path / "notes.md").write_text("# hi\n", encoding="utf-8")

    tree = client.get("/workspace/tree", params={"path": "."}).json()
    names = {entry["name"]: entry for entry in tree["entries"]}
    assert names["src"]["isDir"] is True
    assert names["notes.md"]["isDir"] is False

    preview = client.get("/workspace/file", params={"path": "src/main.py"}).json()
    assert preview["kind"] == "text"
    # 不断言换行符：Windows 上 write_text 会写 \r\n，读回来原样保留才是对的。
    assert preview["content"].startswith("print(1)")
    assert preview["lines"] == 1


def test_workspace_rejects_path_escape(client: TestClient) -> None:
    # 前端不会主动请求 ../，但浏览器地址栏和 curl 会。路径监狱必须在这里也生效。
    response = client.get("/workspace/file", params={"path": "../../etc/passwd"})
    assert response.status_code == 400


def _collect(client: TestClient, session_id: str, text: str, **extra: object) -> list[dict]:
    frames: list[dict] = []
    body = {"text": text, **extra}
    with client.stream("POST", f"/sessions/{session_id}/stream", json=body) as response:
        assert response.status_code == 200
        for line in response.iter_lines():
            if line.startswith("data:"):
                frames.append(json.loads(line[5:].strip()))
    return frames


def test_permission_travels_from_request_to_turn_start(tmp_path: Path) -> None:
    """档位必须随请求到进程内，且落在 turn/start 上——否则事后说不清"当时凭什么放行"。"""
    runtime = asyncio_run(runtime_for(tmp_path, [text_stream("hi")]))
    app = create_app(settings_for(tmp_path), runtime=runtime)
    with TestClient(app) as client:
        session_id = client.post("/sessions", json={"title": "s"}).json()["session_id"]
        frames = _collect(client, session_id, "hi", permission="readonly")
        started = next(frame for frame in frames if frame["type"] == "agent/turn-start")
        assert started["data"]["permission"] == "readonly"

        events = client.get(f"/sessions/{session_id}").json()["events"]
        record = next(event for event in events if event["type"] == "turn/start")
        assert record["data"]["permission"] == "readonly"


def test_readonly_denies_write_without_asking(tmp_path: Path) -> None:
    """只读档下写文件应当被策略直接拒掉：不该弹审批，更不该落盘。

    运行时的默认档是 ALLOW，所以这条能过就证明请求里的档位真的生效了，
    而不是"默认值恰好也是拒绝"。
    """
    script = [
        tool_stream([("c1", "write_file", {"path": "x.txt", "content": "hi"})]),
        text_stream("done"),
    ]
    runtime = asyncio_run(runtime_for(tmp_path, script))
    app = create_app(settings_for(tmp_path), runtime=runtime)
    with TestClient(app) as client:
        session_id = client.post("/sessions", json={"title": "s"}).json()["session_id"]
        frames = _collect(client, session_id, "写个文件", permission="readonly")

        assert not (tmp_path / "x.txt").exists()
        assert client.get(f"/sessions/{session_id}/approvals").json() == []
        finished = next(frame for frame in frames if frame["type"] == "agent/tool-finish")
        assert finished["data"]["decision"]["kind"] == "deny"
        assert finished["data"]["outcome"]["is_error"] is True


def test_unknown_permission_is_rejected(tmp_path: Path) -> None:
    runtime = asyncio_run(runtime_for(tmp_path, [text_stream("hi")]))
    app = create_app(settings_for(tmp_path), runtime=runtime)
    with TestClient(app) as client:
        session_id = client.post("/sessions", json={"title": "s"}).json()["session_id"]
        response = client.post(
            f"/sessions/{session_id}/stream", json={"text": "hi", "permission": "yolo"}
        )
        assert response.status_code == 422


def test_concurrent_streams_keep_event_sequence_contiguous(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """两个请求同时进来，不能各自拿同一份旧事件快照写。

    修复前 `_open()` 在锁外：两个 turn 都从 seq N 开始写，事件流出现重复
    seq，之后连会话都读不出来（`event sequence gap`）。用户看到的现象就是
    "执行了怎么又重复执行"。
    """
    import asyncio

    import httpx

    import universal_agent.product.api as api

    runtime = asyncio_run(
        runtime_for(tmp_path, [text_stream("one"), text_stream("two")])
    )
    app = create_app(settings_for(tmp_path), runtime=runtime)
    real_open = api._open

    async def slow_open(rt: object, sid: str) -> object:
        # 放大"检查锁"到"拿到锁"之间的窗口，让竞态稳定可复现。
        await asyncio.sleep(0.2)
        return await real_open(rt, sid)  # type: ignore[arg-type]

    monkeypatch.setattr(api, "_open", slow_open)

    async def run() -> tuple[str, list[int]]:
        # 用真正的异步客户端：同步 TestClient 会把两个请求串行化，测不出竞态。
        # ASGITransport 不触发 lifespan，这里手动进去，否则 runtime 没初始化。
        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(
                transport=transport, base_url="http://test", timeout=20
            ) as client:
                created = await client.post("/sessions", json={"title": "并发"})
                assert created.status_code == 200, created.text
                sid = created.json()["session_id"]
                responses = await asyncio.gather(
                    client.post(f"/sessions/{sid}/stream", json={"text": "hi"}),
                    client.post(f"/sessions/{sid}/stream", json={"text": "hi"}),
                )
                return sid, [response.status_code for response in responses]

    sid, codes = asyncio_run(run())

    # 要么第二个被 409 拒绝，要么排队后加载最新快照；两种都不能重复 seq。
    assert all(code in (200, 409) for code in codes)
    log = tmp_path / ".ua" / "sessions" / sid / "session.jsonl"
    seqs = [
        json.loads(line)["seq"]
        for line in log.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert seqs == list(range(len(seqs))), f"事件 seq 重复或缺口: {seqs}"


def test_worlds_endpoints_toggle_tools(client) -> None:
    """前端"能力"面板的契约：列出、开关、/tools 反映结果。"""
    listed = client.get("/worlds").json()
    names = {item["name"] for item in listed}
    assert "home" in names
    assert all("available" in item for item in listed)

    def tools() -> set[str]:
        return {item["name"] for item in client.get("/tools").json()}

    home_tools = {name for name in tools() if name.startswith("home_")}
    assert home_tools

    off = client.post("/worlds/home", json={"enabled": False})
    assert off.status_code == 200
    assert off.json()["enabled"] is False
    assert {name for name in tools() if name.startswith("home_")} == set()

    on = client.post("/worlds/home", json={"enabled": True})
    assert on.status_code == 200
    assert {name for name in tools() if name.startswith("home_")} == home_tools


def test_unknown_world_returns_404(client) -> None:
    response = client.post("/worlds/nope", json={"enabled": True})
    assert response.status_code == 404


def test_settings_masks_key_and_patch_preserves_comments(client, tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text(
        "# 这是一条要保留的注释\nUA_LLM_MODEL=old\nOTHER=keep\n", encoding="utf-8"
    )

    view = client.get("/settings").json()
    assert view["api_key_set"] is False

    patched = client.patch(
        "/settings",
        json={
            "base_url": "https://opencode.ai/inference/go/openai/v1",
            "api_key": "oc_sk_1234567890abcdefghij",
            "model": "new-model",
            "provider": "opencode-go",
        },
    )
    assert patched.status_code == 200, patched.text
    body = patched.json()
    assert body["model"] == "new-model"
    assert "oc_sk_1234567890abcdefghij" not in json.dumps(body, ensure_ascii=False)
    assert body["api_key_masked"].startswith("oc_sk_12")

    raw = env_file.read_text(encoding="utf-8")
    assert "# 这是一条要保留的注释" in raw
    assert "OTHER=keep" in raw
    assert "UA_LLM_MODEL=new-model" in raw


def test_settings_rejects_incomplete_config_without_writing(client, tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text("UA_LLM_MODEL=keep\n", encoding="utf-8")

    response = client.patch("/settings", json={"base_url": "https://example.com/v1"})
    assert response.status_code == 400
    assert "UA_LLM_API_KEY" in response.json()["detail"]
    assert env_file.read_text(encoding="utf-8") == "UA_LLM_MODEL=keep\n"


def test_usage_reports_unsupported_provider(client) -> None:
    body = client.get("/usage").json()
    assert body["remote"]["available"] is False
    assert "接口" in body["remote"]["reason"]
    assert body["local"]["total_tokens"] == 0
    assert body["local"]["sessions"] == 0


def test_usage_counts_sessions_and_tokens(tmp_path: Path) -> None:
    """有会话时 `/usage` 必须真的数出来——这是"统计恒为 0"的回归用例。

    `SessionLog.events` 是 property，曾经写成 `log.events()`，TypeError 被
    `except Exception: continue` 当成"会话坏了"吞掉，于是永远零。
    当时这里只断言 `total_tokens == 0`，正好把 bug 写成了预期；所以这条用例
    必须造真实会话并断言**大于零**，否则它测不到任何东西。
    """

    async def run() -> dict[str, object]:
        runtime = await runtime_for(
            tmp_path, [text_stream("你好", usage=Usage(input_tokens=10, output_tokens=2))]
        )
        try:
            log = await runtime.new_session()
            agent = runtime.agent(log)
            agent.send("在吗")
            await agent.run_turn()
            return await runtime.usage_view()
        finally:
            await runtime.close()

    local = asyncio_run(run())["local"]
    assert isinstance(local, dict)
    assert local["sessions"] == 1
    assert local["turns"] == 1
    assert local["input_tokens"] == 10
    assert local["output_tokens"] == 2
    assert local["total_tokens"] == 12


def test_session_detail_exposes_goal(tmp_path: Path) -> None:
    """目标要能随会话详情一起取到，否则前端只能去解析整条事件流。"""
    runtime = asyncio_run(
        runtime_for(
            tmp_path,
            [
                tool_stream(
                    [("c1", "update_goal", {"action": "create", "objective": "把登录页改好"})]
                ),
                text_stream("好"),
            ],
        )
    )
    app = create_app(settings_for(tmp_path), runtime=runtime)
    with TestClient(app) as client:
        session_id = client.post("/sessions", json={"title": "s"}).json()["session_id"]
        with client.stream(
            "POST", f"/sessions/{session_id}/stream", json={"text": "改登录页"}
        ) as response:
            for _ in response.iter_lines():
                pass
        detail = client.get(f"/sessions/{session_id}").json()

    assert detail["goal"]["objective"] == "把登录页改好"
    assert detail["goal"]["phase"] == "active"

