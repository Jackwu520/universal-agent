"""HTTP API 的第二层：流式帧契约、会话管理、技能与工作区浏览。

这些端点是给 Web UI 用的，所以测的重点不是"能返回 200"，而是**返回的东西能不能被渲染**：
SSE 帧有没有类型标签、删除后列表还看不看得见、越界路径会不会被拦住。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from fakes.fake_llm import FakeLlm, text_stream
from universal_agent.llm.registry import LlmRegistry, ModelSelection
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
