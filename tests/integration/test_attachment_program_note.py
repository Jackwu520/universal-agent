"""A01 端到端验收：附件程序说明与用户原话分层。

验收口径（任务书 A01）：

- 同一句原话，一次纯文本、一次带图：落盘的原话**逐字相同**，带图版仍保留图片关联；
- 程序说明（附件路径/读取指引）独立字段保存，**不再拼进用户消息**；
- 出口渲染：发请求时说明作为独立 text part 出现在原话之前，带明确标记。

旧日志兼容不在本文件（UserMessage.program_note 默认空串，加载行为与从前一致）。
"""

from __future__ import annotations

import asyncio
import base64
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from fakes.fake_llm import FakeLlm, text_stream
from universal_agent.bootstrap.application import Runtime
from universal_agent.config.settings import Settings
from universal_agent.interfaces.api.app import create_app
from universal_agent.model.registry import LlmRegistry, ModelSelection
from universal_agent.model.types import ImageBlock
from universal_agent.security.permission import PermissionMode
from universal_agent.session.events import SessionEventType

SELECTION = ModelSelection(provider="fake", model="m")

# 1x1 红色 PNG（合法文件头，只需让 store 认出它是图片）。
PNG_1PX = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
)


def _settings(tmp_path: Path) -> Settings:
    data = tmp_path / ".ua"
    return Settings(
        workspace=tmp_path,
        env_file=tmp_path / ".env",
        data_dir=data,
        skills_dir=data / "skills",
        memory_file=data / "memory.jsonl",
        permission=PermissionMode.ALLOW,
        llm_trace_enabled=False,
    )


async def _runtime(settings: Settings, llm: FakeLlm) -> Runtime:
    registry = LlmRegistry()
    registry.register(llm, name="fake", make_default=SELECTION)
    return await Runtime.create(settings, llm=registry)


@pytest.fixture
def note_app(tmp_path: Path):
    llm = FakeLlm([text_stream("好"), text_stream("好")])
    settings = _settings(tmp_path)
    runtime = asyncio.run(_runtime(settings, llm))
    app = create_app(settings, runtime=runtime)
    return app, runtime, llm


def _user_events(runtime: Runtime, session_id: str) -> list:
    events = asyncio.run(runtime.store.load(session_id))
    return [event for event in events if event.type is SessionEventType.USER_MESSAGE]


def test_same_prompt_text_vs_image_program_note_split(note_app) -> None:
    """同原话两次发送：原话逐字相同；说明独立；出口渲染分块正确。"""
    app, runtime, llm = note_app
    prompt = "解出这道题，并写一个 Python 文件"

    with TestClient(app, client=("127.0.0.1", 50000)) as client:
        session_id = client.post("/sessions", json={"title": "a01"}).json()["session_id"]

        # 第一条：纯文本，无附件。
        r1 = client.post(f"/sessions/{session_id}/messages", json={"text": prompt})
        assert r1.status_code == 200, r1.text

        # 第二条：同一句原话 + 图片附件。
        upload = client.post(
            f"/sessions/{session_id}/attachments",
            json={
                "name": "题目.png",
                "mime": "image/png",
                "data_base64": base64.b64encode(PNG_1PX).decode(),
            },
        )
        assert upload.status_code == 201, upload.text
        attachment_id = upload.json()["attachment_id"]
        r2 = client.post(
            f"/sessions/{session_id}/messages",
            json={"text": prompt, "attachments": [{"attachment_id": attachment_id}]},
        )
        assert r2.status_code == 200, r2.text

    # —— 落盘分层 ——
    events = _user_events(runtime, session_id)
    assert len(events) == 2

    plain = events[0].message()
    noted = events[1].message()

    # 验收 1：提取到的原话逐字相同——不再混入「用户随消息附带了以下文件…」。
    assert plain.text == prompt
    assert noted.text == prompt

    # 验收 2：程序说明独立字段；纯文本版没有说明，带图版有且含附件语境。
    assert plain.program_note == ""
    assert noted.program_note.startswith("用户随消息附带")
    assert attachment_id in noted.program_note

    # 验收 3：带图版图片关联保留（content 里有 ImageBlock，且不在 text 里）。
    assert any(isinstance(block, ImageBlock) for block in noted.content)

    # —— 出口渲染：真正发出去的载荷里说明在前、原话在后 ——
    from universal_agent.model.openai_compat import to_openai_messages

    converted = to_openai_messages(llm.requests[-1].messages)
    last_user = [m for m in converted if m["role"] == "user"][-1]
    parts = last_user["content"]
    assert [p["type"] for p in parts] == ["text", "text", "image_url"]
    assert parts[0]["text"].startswith("[程序说明·随附件自动生成]")
    assert attachment_id in parts[0]["text"]
    assert parts[1]["text"] == prompt


def test_plain_text_wire_format_unchanged(note_app) -> None:
    """无附件：出口 user content 仍是纯字符串，与改动前逐字一致。"""
    app, runtime, llm = note_app
    prompt = "你好"

    with TestClient(app, client=("127.0.0.1", 50000)) as client:
        session_id = client.post("/sessions", json={"title": "plain"}).json()["session_id"]
        response = client.post(f"/sessions/{session_id}/messages", json={"text": prompt})
        assert response.status_code == 200, response.text

    event = _user_events(runtime, session_id)[-1]
    message = event.message()
    assert message.text == prompt
    assert message.program_note == ""

    from universal_agent.model.openai_compat import to_openai_messages

    converted = to_openai_messages(llm.requests[-1].messages)
    last_user = [m for m in converted if m["role"] == "user"][-1]
    assert last_user["content"] == prompt  # 字符串，不是 content 数组
