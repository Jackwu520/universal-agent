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
from universal_agent.bootstrap.application import Runtime
from universal_agent.config.settings import Settings
from universal_agent.interfaces.api.app import create_app
from universal_agent.model.registry import (
    LlmRegistry,
    ModelSelection,
)
from universal_agent.model.types import Usage
from universal_agent.security.permission import PermissionMode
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
        # 这些用例用脚本化模型且会立 active 目标；关掉后台驱动以免它消费脚本。
        task_driver=False,
    )


async def runtime_for(
    tmp_path: Path, script: list[object], *, settings: Settings | None = None
) -> Runtime:
    registry = LlmRegistry()
    registry.register(FakeLlm(script), name="fake", make_default=SELECTION)
    return await Runtime.create(settings or settings_for(tmp_path), llm=registry)


def _admin_client(app: object) -> TestClient:
    """FIX-02：管理/审批接口要求本机回环 + 管理凭据；测试从装配注入的值读取。"""
    client = TestClient(app, client=("127.0.0.1", 50000))
    client.headers.update({"x-ua-control-token": app.state.admin_token})  # type: ignore[attr-defined]
    return client


@pytest.fixture
def client(tmp_path: Path):
    runtime = asyncio_run(runtime_for(tmp_path, [text_stream("hi")]))
    app = create_app(settings_for(tmp_path), runtime=runtime)
    with _admin_client(app) as test_client:
        yield test_client


def asyncio_run(coro):
    import asyncio

    return asyncio.run(coro)


def test_stream_frames_carry_event_type(tmp_path: Path) -> None:
    runtime = asyncio_run(runtime_for(tmp_path, [text_stream("hi")]))
    app = create_app(settings_for(tmp_path), runtime=runtime)
    with _admin_client(app) as client:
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


def test_home_stream_returns_http_error_when_device_integration_is_off(tmp_path: Path) -> None:
    settings = settings_for(tmp_path).model_copy(update={"home_world": "off"})
    runtime = asyncio_run(runtime_for(tmp_path, [], settings=settings))
    with _admin_client(create_app(settings, runtime=runtime)) as client:
        status = client.get("/api/home/status").json()
        assert status["home_world"]["enabled"] is False
        assert status["total"] == status["online"] == 0
        assert client.get("/api/home/stream").status_code == 503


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
    with _admin_client(app) as client:
        skills = client.get("/skills").json()

    assert len(skills) == 1
    item = skills[0]
    assert item["name"] == "coding"
    assert item["description"] == "写代码的约定"
    assert item["when"] == ["重构", "bug"]
    assert item["tools"] == []
    assert item["path"] == str(skill_dir / "SKILL.md")
    assert item["enabled"] is True
    assert item["state"] == "enabled_available"
    assert item["state_label"] == "已启用且可用"
    assert item["resources"] == []
    assert item["fingerprint"]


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
    with _admin_client(app) as client:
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
    with _admin_client(app) as client:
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
    with _admin_client(app) as client:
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

    import universal_agent.interfaces.api.app as api

    runtime = asyncio_run(runtime_for(tmp_path, [text_stream("one"), text_stream("two")]))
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
    env_file.write_text("# 这是一条要保留的注释\nUA_LLM_MODEL=old\nOTHER=keep\n", encoding="utf-8")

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


def test_settings_patch_exposes_context_budget_fields(client, tmp_path: Path) -> None:
    """C1-C/M23+M24：窗口、输出预留、安全余量可从设置页改，非法值 400 且不写盘。"""
    env_file = tmp_path / ".env"
    env_file.write_text(
        "UA_LLM_BASE_URL=https://example.com/v1\nUA_LLM_API_KEY=sk-test\nUA_LLM_MODEL=m\n",
        encoding="utf-8",
    )

    response = client.patch(
        "/settings",
        json={"context_window": 32768, "max_output_tokens": 2048, "safety_margin_tokens": 512},
    )
    assert response.status_code == 200, response.text
    guard = response.json()["token_guard"]
    assert guard["enabled"] is True
    assert guard["context_window"] == 32768
    assert guard["output_reserve"] == 2048
    assert guard["effective_input_budget"] == 32768 - 2048 - 512

    raw = env_file.read_text(encoding="utf-8")
    assert "UA_LLM_CONTEXT_WINDOW=32768" in raw
    assert "UA_LLM_MAX_OUTPUT_TOKENS=2048" in raw
    assert "UA_LLM_SAFETY_MARGIN_TOKENS=512" in raw

    # 非法值（非正数）在试装阶段就被挡住：400，且 .env 保持原样。
    before = env_file.read_text(encoding="utf-8")
    bad = client.patch("/settings", json={"safety_margin_tokens": -5})
    assert bad.status_code == 400
    assert env_file.read_text(encoding="utf-8") == before


def test_settings_media_limits_patch_persists_and_rebuilds_tools(client, tmp_path: Path) -> None:
    """媒体上限可从设置页改：写 .env、立即重建 read_image/read_video、非法值 400。"""
    env_file = tmp_path / ".env"
    env_file.write_text("UA_LLM_MODEL=m\n", encoding="utf-8")

    view = client.get("/settings").json()
    assert view["media_max_image_bytes"] == 5 * 1024 * 1024
    assert view["media_max_video_bytes"] == 100 * 1024 * 1024
    assert view["media_max_video_frames"] == 6

    patched = client.patch(
        "/settings",
        json={
            "media_max_image_bytes": 2048,
            "media_max_video_bytes": 1024,
            "media_max_video_frames": 3,
        },
    )
    assert patched.status_code == 200, patched.text
    body = patched.json()
    assert body["media_max_image_bytes"] == 2048
    assert body["media_max_video_bytes"] == 1024
    assert body["media_max_video_frames"] == 3

    raw = env_file.read_text(encoding="utf-8")
    assert "UA_MEDIA_MAX_IMAGE_BYTES=2048" in raw
    assert "UA_MEDIA_MAX_VIDEO_BYTES=1024" in raw
    assert "UA_MEDIA_MAX_VIDEO_FRAMES=3" in raw

    tools = {item["name"]: item for item in client.get("/tools").json()}
    assert "2.0 KB" in tools["read_image"]["description"]
    assert "1.0 KB" in tools["read_video"]["description"]
    assert "默认抽 3 帧" in tools["read_video"]["description"]

    before = env_file.read_text(encoding="utf-8")
    for bad_payload in ({"media_max_video_bytes": 0}, {"media_max_video_frames": 13}):
        bad = client.patch("/settings", json=bad_payload)
        assert bad.status_code == 400
    assert env_file.read_text(encoding="utf-8") == before
    assert client.get("/settings").json()["media_max_video_frames"] == 3


def test_media_file_serves_tool_images_and_rejects_outside_paths(client, tmp_path: Path) -> None:
    """`/media/file` 只读工作区与抽帧目录里的图片；两种引用形态都认。"""
    shot = tmp_path / "shot.png"
    shot.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 16)
    frame_dir = tmp_path / ".ua" / "media" / "frames" / "call1"
    frame_dir.mkdir(parents=True)
    frame = frame_dir / "frame_01.png"
    frame.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 16)

    for ref in (str(frame), frame.as_uri(), "shot.png"):
        response = client.get("/media/file", params={"path": ref})
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["kind"] == "image"
        assert body["mime"] == "image/png"
        assert body["dataUrl"].startswith("data:image/png;base64,")

    outside = tmp_path.parent / "ua-media-outside.png"
    outside.write_bytes(b"\x89PNG\r\n\x1a\n")
    (tmp_path / "notes.txt").write_text("hi", encoding="utf-8")
    try:
        assert client.get("/media/file", params={"path": str(outside)}).status_code == 400
        assert client.get("/media/file", params={"path": "notes.txt"}).status_code == 400
        assert client.get("/media/file", params={"path": "missing.png"}).status_code == 404
        assert client.get("/media/file", params={"path": ""}).status_code == 400
    finally:
        outside.unlink(missing_ok=True)


def test_media_file_allows_frames_outside_workspace(tmp_path: Path) -> None:
    """桌面形态 data_dir 在工作区外：抽帧目录仍是合法根，但 data_dir 其他文件不行。"""
    workspace = tmp_path / "ws"
    workspace.mkdir()
    data = tmp_path / "data"
    settings = Settings(
        workspace=workspace,
        env_file=tmp_path / ".env",
        data_dir=data,
        skills_dir=data / "skills",
        memory_file=data / "memory.jsonl",
        permission=PermissionMode.ALLOW,
        task_driver=False,
    )
    runtime = asyncio_run(runtime_for(tmp_path, [text_stream("hi")], settings=settings))
    app = create_app(settings, runtime=runtime)
    frame = data / "media" / "frames" / "c" / "frame_01.png"
    frame.parent.mkdir(parents=True)
    frame.write_bytes(b"\x89PNG\r\n\x1a\n")
    resized = data / "media" / "images" / "abc_2048.jpg"
    resized.parent.mkdir(parents=True)
    resized.write_bytes(b"\xff\xd8\xff\xe0")
    stray = data / "secret.png"
    stray.write_bytes(b"\x89PNG\r\n\x1a\n")
    with _admin_client(app) as client:
        assert client.get("/media/file", params={"path": str(frame)}).status_code == 200
        # read_image 的降采样副本与抽帧同在 media/ 下，也必须能预览
        resized_resp = client.get("/media/file", params={"path": str(resized)})
        assert resized_resp.status_code == 200
        assert resized_resp.json()["mime"] == "image/jpeg"
        assert client.get("/media/file", params={"path": str(stray)}).status_code == 400
        assert client.get("/media/file", params={"path": "../data/secret.png"}).status_code == 400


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
    with _admin_client(app) as client:
        session_id = client.post("/sessions", json={"title": "s"}).json()["session_id"]
        with client.stream(
            "POST", f"/sessions/{session_id}/stream", json={"text": "改登录页"}
        ) as response:
            for _ in response.iter_lines():
                pass
        detail = client.get(f"/sessions/{session_id}").json()

    assert detail["goal"]["objective"] == "把登录页改好"
    assert detail["goal"]["phase"] == "active"


def test_skills_errors_endpoint_reports_broken_files(tmp_path: Path) -> None:
    """坏技能不再让启动失败，但必须能从 API 看出来是哪一个、错在哪。"""
    good = tmp_path / ".ua" / "skills" / "coding"
    good.mkdir(parents=True)
    (good / "SKILL.md").write_text(
        "---\nname: coding\ndescription: 写代码的约定\n---\n先读再改。\n", encoding="utf-8"
    )
    bad = tmp_path / ".ua" / "skills" / "broken"
    bad.mkdir(parents=True)
    (bad / "SKILL.md").write_text(
        "---\nname: Bad_Name\ndescription: 名字不合规\n---\n正文。\n", encoding="utf-8"
    )

    runtime = asyncio_run(runtime_for(tmp_path, [text_stream("x")]))
    app = create_app(settings_for(tmp_path), runtime=runtime)
    with _admin_client(app) as client:
        skills = client.get("/skills").json()
        errors = client.get("/skills/errors").json()

    # 好技能照常可用，坏技能被跳过而不是拖垮整个运行时。
    assert [item["name"] for item in skills] == ["coding"]
    assert len(errors) == 1
    assert errors[0]["path"].endswith("SKILL.md")
    assert "invalid skill name" in errors[0]["message"]


def test_workspace_switch_allowlist_and_effect(tmp_path: Path) -> None:
    """工作区切换：白名单内可切且工具跟随，白名单外一律拒绝。

    这里同时验证两个容易退化的点：
    - 切的是**同一个 Workspace 实例**的根，所以已装配的工具自动指向新目录；
    - 白名单之外不能切——UI 若能被诱导填任意路径，文件工具的越界防护就形同虚设。
    """
    second = tmp_path.parent / f"{tmp_path.name}-other"
    second.mkdir(exist_ok=True)
    (second / "marker.txt").write_text("second", encoding="utf-8")
    outside = tmp_path.parent / f"{tmp_path.name}-outside"
    outside.mkdir(exist_ok=True)

    base = settings_for(tmp_path)
    configured = base.model_copy(update={"workspaces": (second,)})
    registry = LlmRegistry()
    registry.register(FakeLlm([text_stream("hi")]), name="fake", make_default=SELECTION)
    runtime = asyncio_run(Runtime.create(configured, llm=registry))

    app = create_app(configured, runtime=runtime)
    with _admin_client(app) as client:
        options = client.get("/workspaces").json()
        assert [item["path"] for item in options["options"]] == [
            str(tmp_path.resolve()),
            str(second.resolve()),
        ]
        assert options["current"] == tmp_path.resolve().as_posix()

        # 白名单外：400，且工作区没变。
        rejected = client.post("/workspace/switch", json={"path": str(outside)})
        assert rejected.status_code == 400
        assert "not in allowlist" in rejected.json()["detail"]

        switched = client.post("/workspace/switch", json={"path": str(second)})
        assert switched.status_code == 200
        tree = client.get("/workspace/tree", params={"path": "."}).json()
        assert "marker.txt" in {entry["name"] for entry in tree["entries"]}

    assert runtime.execution.workspace.root == second.resolve()
    assert runtime.settings.workspace == second.resolve()

    # 切走之后必须还能切回来：白名单是构造时冻结的，不能跟着 settings.workspace 漂移。
    with _admin_client(app) as client:
        back = client.post("/workspace/switch", json={"path": str(tmp_path)})
        assert back.status_code == 200
        assert runtime.execution.workspace.root == tmp_path.resolve()
