"""P1-B `ask_user` 问答 HTTP 端点集成测试。

用 `httpx.ASGITransport` 在同一事件循环里驱动真实 FastAPI/Runtime（与
`test_unified_task_api.py` 同方式）：`GET /sessions/{id}/questions` 列出待答问题，
`POST /sessions/{id}/questions/{qid}/answer` 唤醒等待中的 `ask_user`；404/400/409
区分未知、长度不符与重复回答；管理端点要求本机回环 + 管理凭据。
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx

from fakes.fake_llm import FakeLlm
from universal_agent.bootstrap.application import Runtime
from universal_agent.config.settings import Settings
from universal_agent.interfaces.api.app import create_app
from universal_agent.model.registry import LlmRegistry, ModelSelection
from universal_agent.security.permission import PermissionMode

SELECTION = ModelSelection(provider="fake", model="m")
OPTIONS_QUESTION: dict[str, Any] = {
    "question": "选哪个方案？",
    "header": "方案",
    "options": [
        {"label": "A", "description": "更快"},
        {"label": "B", "description": "更稳"},
    ],
    "multi_select": False,
}
FREE_TEXT_QUESTION: dict[str, Any] = {
    "question": "还有什么补充？",
    "header": "",
    "options": [],
    "multi_select": False,
}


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
        scheduler_poll_s=3600.0,
        event_poll_s=3600.0,
    )


@asynccontextmanager
async def _client(
    tmp_path: Path,
) -> AsyncIterator[tuple[httpx.AsyncClient, Runtime, str]]:
    config = _settings(tmp_path)
    registry = LlmRegistry()
    registry.register(FakeLlm([]), name="fake", make_default=SELECTION)
    rt = await Runtime.create(config, llm=registry)
    app = create_app(config, runtime=rt)
    async with app.router.lifespan_context(app):
        token = app.state.admin_token
        transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 12345))
        async with httpx.AsyncClient(
            transport=transport, base_url="http://test", timeout=10
        ) as client:
            yield client, rt, token


async def _wait_questions(rt: Runtime, session_id: str) -> list[dict[str, Any]]:
    for _ in range(200):
        pending = rt.questions.pending(session_id)
        if pending:
            return pending
        await asyncio.sleep(0.01)
    raise AssertionError("ask_user never became pending")


async def test_ask_user_endpoints_wake_waiter_and_clear_pending(tmp_path: Path) -> None:
    async with _client(tmp_path) as (client, rt, token):
        assert rt.question_host is True
        headers = {"x-ua-control-token": token}
        log = await rt.new_session(title="ask-api")
        session_id = str(log.session_id)

        waiter = asyncio.create_task(
            rt.ask_user(session_id, [OPTIONS_QUESTION, FREE_TEXT_QUESTION], 5.0)
        )
        pending = await _wait_questions(rt, session_id)
        question_id = pending[0]["question_id"]

        listed = await client.get(f"/sessions/{session_id}/questions", headers=headers)
        assert listed.status_code == 200, listed.text
        items = listed.json()
        assert len(items) == 1
        assert items[0]["question_id"] == question_id
        assert items[0]["session_id"] == session_id
        assert items[0]["questions"] == [OPTIONS_QUESTION, FREE_TEXT_QUESTION]
        assert items[0]["created_at"] and items[0]["timeout_at"]

        # 会话详情同时返回待答问题（前端一轮拿到）。
        detail = await client.get(f"/sessions/{session_id}")
        assert detail.status_code == 200, detail.text
        assert [item["question_id"] for item in detail.json()["pending_questions"]] == [question_id]

        answered = await client.post(
            f"/sessions/{session_id}/questions/{question_id}/answer",
            json={"answers": ["A", "没有补充"]},
            headers=headers,
        )
        assert answered.status_code == 200, answered.text
        assert answered.json() == {"resolved": True, "question_id": question_id}

        result = await asyncio.wait_for(waiter, 2.0)
        assert result == {
            "answered": True,
            "timed_out": False,
            "answers": ["A", "没有补充"],
        }
        after = await client.get(f"/sessions/{session_id}/questions", headers=headers)
        assert after.status_code == 200
        assert after.json() == []
        detail_after = await client.get(f"/sessions/{session_id}")
        assert detail_after.json()["pending_questions"] == []


async def test_ask_user_answer_unknown_question_or_wrong_session_is_404(tmp_path: Path) -> None:
    async with _client(tmp_path) as (client, rt, token):
        headers = {"x-ua-control-token": token}
        log = await rt.new_session(title="ask-404")
        session_id = str(log.session_id)

        unknown = await client.post(
            f"/sessions/{session_id}/questions/q_missing/answer",
            json={"answers": ["x"]},
            headers=headers,
        )
        assert unknown.status_code == 404

        waiter = asyncio.create_task(rt.ask_user(session_id, [FREE_TEXT_QUESTION], 5.0))
        pending = await _wait_questions(rt, session_id)
        question_id = pending[0]["question_id"]

        wrong_session = await client.post(
            f"/sessions/s_other/questions/{question_id}/answer",
            json={"answers": ["x"]},
            headers=headers,
        )
        assert wrong_session.status_code == 404
        still = await client.get(f"/sessions/{session_id}/questions", headers=headers)
        assert [item["question_id"] for item in still.json()] == [question_id]

        ok = await client.post(
            f"/sessions/{session_id}/questions/{question_id}/answer",
            json={"answers": ["在的"]},
            headers=headers,
        )
        assert ok.status_code == 200, ok.text
        result = await asyncio.wait_for(waiter, 2.0)
        assert result == {"answered": True, "timed_out": False, "answers": ["在的"]}


async def test_ask_user_answer_wrong_length_is_400_and_keeps_pending(tmp_path: Path) -> None:
    async with _client(tmp_path) as (client, rt, token):
        headers = {"x-ua-control-token": token}
        log = await rt.new_session(title="ask-400")
        session_id = str(log.session_id)
        waiter = asyncio.create_task(
            rt.ask_user(session_id, [OPTIONS_QUESTION, FREE_TEXT_QUESTION], 5.0)
        )
        pending = await _wait_questions(rt, session_id)
        question_id = pending[0]["question_id"]

        too_few = await client.post(
            f"/sessions/{session_id}/questions/{question_id}/answer",
            json={"answers": ["只有一个"]},
            headers=headers,
        )
        assert too_few.status_code == 400
        assert "expected 2 answers" in too_few.json()["detail"]
        empty = await client.post(
            f"/sessions/{session_id}/questions/{question_id}/answer",
            json={},
            headers=headers,
        )
        assert empty.status_code == 400
        # 400 不消费问题：仍可正确回答并唤醒等待者。
        still = await client.get(f"/sessions/{session_id}/questions", headers=headers)
        assert [item["question_id"] for item in still.json()] == [question_id]
        ok = await client.post(
            f"/sessions/{session_id}/questions/{question_id}/answer",
            json={"answers": ["A", "补充"]},
            headers=headers,
        )
        assert ok.status_code == 200, ok.text
        result = await asyncio.wait_for(waiter, 2.0)
        assert result["answers"] == ["A", "补充"]


async def test_ask_user_answer_duplicate_is_409(tmp_path: Path) -> None:
    async with _client(tmp_path) as (client, rt, token):
        headers = {"x-ua-control-token": token}
        log = await rt.new_session(title="ask-409")
        session_id = str(log.session_id)
        waiter = asyncio.create_task(rt.ask_user(session_id, [FREE_TEXT_QUESTION], 5.0))
        pending = await _wait_questions(rt, session_id)
        question_id = pending[0]["question_id"]

        first = await client.post(
            f"/sessions/{session_id}/questions/{question_id}/answer",
            json={"answers": ["第一次"]},
            headers=headers,
        )
        assert first.status_code == 200, first.text
        result = await asyncio.wait_for(waiter, 2.0)
        assert result["answers"] == ["第一次"]

        duplicate = await client.post(
            f"/sessions/{session_id}/questions/{question_id}/answer",
            json={"answers": ["第二次"]},
            headers=headers,
        )
        assert duplicate.status_code == 409
        assert duplicate.json()["detail"] == "question is no longer pending"


async def test_ask_user_question_endpoints_require_admin(tmp_path: Path) -> None:
    async with _client(tmp_path) as (client, rt, token):
        log = await rt.new_session(title="ask-auth")
        session_id = str(log.session_id)
        missing = await client.get(f"/sessions/{session_id}/questions")
        assert missing.status_code == 403
        wrong = await client.get(
            f"/sessions/{session_id}/questions", headers={"x-ua-control-token": "wrong"}
        )
        assert wrong.status_code == 403
        ok = await client.get(
            f"/sessions/{session_id}/questions", headers={"x-ua-control-token": token}
        )
        assert ok.status_code == 200
        assert ok.json() == []
        post_missing = await client.post(
            f"/sessions/{session_id}/questions/q_x/answer", json={"answers": []}
        )
        assert post_missing.status_code == 403


async def test_runtime_without_host_fails_closed_without_waiting(tmp_path: Path) -> None:
    config = _settings(tmp_path)
    registry = LlmRegistry()
    registry.register(FakeLlm([]), name="fake", make_default=SELECTION)
    rt = await Runtime.create(config, llm=registry)
    try:
        assert rt.question_host is False
        log = await rt.new_session(title="ask-no-host")
        result = await asyncio.wait_for(
            rt.ask_user(str(log.session_id), [FREE_TEXT_QUESTION], 30.0), timeout=1.0
        )
        assert result == {"answered": False, "timed_out": False, "error": "no_host"}
        assert rt.questions.pending(str(log.session_id)) == []
    finally:
        await rt.close()
