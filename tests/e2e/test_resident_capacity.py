"""常驻 Agent 容量淘汰不许把**正在被交出去**的那一份挤掉。

`_resident` 建好一份就立刻调 `_evict_residents()`。配额被占满且其余常驻会话全在
跑 turn 时，刚建的那份是唯一 IDLE——它会当场把自己 pop 掉，调用方于是拿着一个
不在册的 Agent 启动 turn。下一个请求看不到这份常驻，按"没有写入者"走
`resume_session` 修日志，而前一个 turn 其实还在写——这正是 repair 接线要杜绝的
"修一个仍有活动写入者的会话"。
"""

from __future__ import annotations

import asyncio
from pathlib import Path

from fastapi.testclient import TestClient

import universal_agent.interfaces.api.app as api_app
from fakes.fake_llm import FakeLlm, text_stream
from universal_agent.agent.context.session.log import SessionLog
from universal_agent.agent.context.session.store import JsonlStore
from universal_agent.agent.intelligence.routing.registry import LlmRegistry, ModelSelection
from universal_agent.agent.kernel.types.clock import SystemClock
from universal_agent.agent.kernel.types.ids import SessionId
from universal_agent.agent.runtime.agent_loop.loop import AgentStatus
from universal_agent.platform.bootstrap.application import Runtime
from universal_agent.platform.configuration.config import Settings
from universal_agent.security.policy.permission import PermissionMode

SESSION = "s_cap_new_01"
BUSY = "s_cap_busy_01"
OLD = "s_cap_old_01"
SELECTION = ModelSelection(provider="fake", model="m")


def _settings(tmp_path: Path) -> Settings:
    data = tmp_path / ".ua"
    return Settings(
        workspace=tmp_path,
        env_file=tmp_path / ".env",
        data_dir=data,
        skills_dir=data / "skills",
        memory_file=data / "memory.jsonl",
        permission=PermissionMode.ALLOW,
    )


def _asyncio_run(coro):
    return asyncio.run(coro)


async def _seed(settings: Settings, session_id: str) -> None:
    store = JsonlStore(settings.session_dir)
    await SessionLog.create(
        store, SystemClock(), session_id=SessionId(session_id), title=session_id
    )


class _StubAgent:
    """只提供淘汰逻辑要读的那一个属性：`status`。"""

    def __init__(self, status: AgentStatus) -> None:
        self.status = status


def _client(tmp_path: Path, monkeypatch, *, max_residents: int) -> tuple[TestClient, list]:
    settings = _settings(tmp_path)
    registry = LlmRegistry()
    registry.register(FakeLlm([text_stream("好了")]), name="fake", make_default=SELECTION)
    runtime = _asyncio_run(Runtime.create(settings, llm=registry))

    captured: list = []
    real_state = api_app.AppState

    class RecordingState(real_state):  # type: ignore[misc, valid-type]
        def __init__(self, settings_: Settings) -> None:
            super().__init__(settings_)
            captured.append(self)

    monkeypatch.setattr(api_app, "AppState", RecordingState)
    monkeypatch.setattr(api_app, "_MAX_RESIDENTS", max_residents)
    return TestClient(api_app.create_app(settings, runtime=runtime)), captured


def test_eviction_cannot_drop_the_resident_being_handed_out(
    tmp_path: Path, monkeypatch
) -> None:
    settings = _settings(tmp_path)
    _asyncio_run(_seed(settings, SESSION))

    client, captured = _client(tmp_path, monkeypatch, max_residents=1)
    with client:
        state = captured[0]
        # 配额被一个正在跑 turn 的会话占满：腾不出位置，新会话也不许被自己挤掉。
        state.residents[BUSY] = (None, _StubAgent(AgentStatus.RUNNING))
        response = client.post(f"/sessions/{SESSION}/inject", json={"text": "顺便"})

        assert response.status_code == 200
        assert BUSY in state.residents, "正在跑的会话不许被淘汰"
        assert SESSION in state.residents, "刚建好、正要启动 turn 的那份不许被淘汰"


def test_eviction_still_frees_an_idle_resident_when_over_capacity(
    tmp_path: Path, monkeypatch
) -> None:
    """加了保护不等于不淘汰：有别的空闲会话时照常腾位。"""
    settings = _settings(tmp_path)
    _asyncio_run(_seed(settings, SESSION))

    client, captured = _client(tmp_path, monkeypatch, max_residents=1)
    with client:
        state = captured[0]
        state.residents[OLD] = (None, _StubAgent(AgentStatus.IDLE))
        response = client.post(f"/sessions/{SESSION}/inject", json={"text": "顺便"})

        assert response.status_code == 200
        assert OLD not in state.residents, "空闲的旧会话应当被淘汰"
        assert SESSION in state.residents
        assert len(state.residents) == 1
