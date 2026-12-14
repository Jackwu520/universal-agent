"""Repair 在 HTTP 层的接线：只读端点不许改日志，写入端点修且只修一次。

这一层测的不是 repair 的规则（`test_repair_wiring.py` 已经测了），而是**谁被允许调用它**。
一个修日志的函数挂在只读端点上，功能测试全绿、用户体验也看不出来，直到某天有人在
审计日志里发现"我只是刷新了一下页面"。
"""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from fastapi.testclient import TestClient

from fakes.fake_llm import FakeLlm, text_stream
from universal_agent.agent.context.session.events import SessionEventType
from universal_agent.agent.context.session.log import SessionLog
from universal_agent.agent.context.session.repair import (
    TOOL_NOT_STARTED,
    TOOL_OUTCOME_UNKNOWN,
)
from universal_agent.agent.context.session.store import JsonlStore
from universal_agent.agent.intelligence.routing.registry import LlmRegistry, ModelSelection
from universal_agent.agent.kernel.types.clock import SystemClock
from universal_agent.agent.kernel.types.ids import SessionId
from universal_agent.interfaces.api.app import create_app
from universal_agent.platform.bootstrap.application import Runtime
from universal_agent.platform.configuration.config import Settings
from universal_agent.security.policy.permission import PermissionMode

SESSION = "s_api_crash_01"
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


async def _seed_half_open(settings: Settings, *, start_tool: bool = True) -> None:
    """在磁盘上留一个"上一次进程在 turn 中途消失"的会话。"""
    store = JsonlStore(settings.session_dir)
    log = await SessionLog.create(
        store, SystemClock(), session_id=SessionId(SESSION), title="crash"
    )
    log.user_message("跑个工具")
    log.turn_start(1)
    log.step_start(1, 1)
    log.tool_call("call_1", "echo", {"text": "x"}, turn=1, step=1)
    if start_tool:
        log.tool_start("call_1", turn=1, step=1)
    await log.flush(durable=True)


def _client(tmp_path: Path, settings: Settings) -> TestClient:
    registry = LlmRegistry()
    registry.register(
        FakeLlm([text_stream("好了")]), name="fake", make_default=SELECTION
    )
    runtime = _asyncio_run(Runtime.create(settings, llm=registry))
    return TestClient(create_app(settings, runtime=runtime))


def _codes(events: list[dict[str, object]]) -> list[str]:
    out: list[str] = []
    for event in events:
        if event.get("type") != str(SessionEventType.TOOL_RESULT):
            continue
        data = event.get("data")
        if isinstance(data, dict) and isinstance(data.get("code"), str):
            out.append(str(data["code"]))
    return out


def test_reading_a_session_does_not_repair_it(tmp_path: Path) -> None:
    """`GET /sessions/{id}` 是看一眼：事件一条都不许多。"""
    settings = _settings(tmp_path)
    _asyncio_run(_seed_half_open(settings))

    with _client(tmp_path, settings) as client:
        first = client.get(f"/sessions/{SESSION}").json()["events"]
        second = client.get(f"/sessions/{SESSION}").json()["events"]
        _ = client.get("/sessions")

    assert len(first) == len(second), "只读端点不许追加事件"
    assert _codes(first) == [], "只读端点不许补工具结果"


def test_sending_a_message_repairs_then_runs(tmp_path: Path) -> None:
    """真正要写的时候才修：修完之后这一轮从下一个 turn 号开始。"""
    settings = _settings(tmp_path)
    _asyncio_run(_seed_half_open(settings))

    with _client(tmp_path, settings) as client:
        response = client.post(f"/sessions/{SESSION}/messages", json={"text": "接着来"})
        assert response.status_code == 200
        events = client.get(f"/sessions/{SESSION}").json()["events"]

    assert _codes(events) == [TOOL_OUTCOME_UNKNOWN]
    turns = [
        e["data"]["turn"]
        for e in events
        if e["type"] == str(SessionEventType.TURN_START)
    ]
    assert turns == [1, 2], "修复补的是第 1 轮的收尾，新一轮必须是第 2 轮"
    reasons = [
        e["data"]["reason"]
        for e in events
        if e["type"] == str(SessionEventType.TURN_END)
    ]
    assert reasons == ["interrupted", "completed"]


def test_inject_does_not_wake_but_also_repairs_once(tmp_path: Path) -> None:
    """/inject 不唤醒 turn，但它确实接管了写入者，所以它也要把日志修干净。"""
    settings = _settings(tmp_path)
    _asyncio_run(_seed_half_open(settings))

    with _client(tmp_path, settings) as client:
        assert client.post(f"/sessions/{SESSION}/inject", json={"text": "顺便"}).status_code == 200
        events = client.get(f"/sessions/{SESSION}").json()["events"]

    assert _codes(events) == [TOOL_OUTCOME_UNKNOWN]
    assert not [
        e for e in events if e["type"] == str(SessionEventType.TURN_START) and e["data"]["turn"] == 2
    ], "inject 不该凭空开一轮"


def test_concurrent_injects_repair_exactly_once(tmp_path: Path) -> None:
    """并发建常驻 Agent 时，修复也只会发生一次。

    没有创建互斥的话，两条 `/inject` 会各自读到同一份半开快照、各自规划一次修复，
    于是同一个 `tool_call_id` 出现两条合成结果——模型那边直接是无效请求。
    """
    settings = _settings(tmp_path)
    _asyncio_run(_seed_half_open(settings))

    with _client(tmp_path, settings) as client:
        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(
                pool.map(
                    lambda i: client.post(
                        f"/sessions/{SESSION}/inject", json={"text": f"顺便 {i}"}
                    ).status_code,
                    range(4),
                )
            )
        events = client.get(f"/sessions/{SESSION}").json()["events"]

    assert results == [200, 200, 200, 200]
    assert _codes(events) == [TOOL_OUTCOME_UNKNOWN], "并发下也只许修一次"
    ends = [e for e in events if e["type"] == str(SessionEventType.TURN_END)]
    assert len(ends) == 1, "补收尾也只许补一次"


def test_not_started_code_reaches_the_log(tmp_path: Path) -> None:
    """两个错误码在生产路径上不能混：`NOT_STARTED` 说明工具肯定没跑。"""
    settings = _settings(tmp_path)
    _asyncio_run(_seed_half_open(settings, start_tool=False))

    with _client(tmp_path, settings) as client:
        client.post(f"/sessions/{SESSION}/inject", json={"text": "顺便"})
        events = client.get(f"/sessions/{SESSION}").json()["events"]

    assert _codes(events) == [TOOL_NOT_STARTED]


def test_repair_is_only_reachable_when_becoming_the_writer(
    tmp_path: Path, monkeypatch
) -> None:
    """修复只在**接管写入权**那一次发生；之后的请求一轮都不许再修。

    这条直接盯着位置而不是结果：常驻 Agent 已经存在（可能正在跑、可能刚跑完）时，
    任何请求都不该再走 `resume_session`。修复一个正在执行的 Turn，等于替还活着的
    写入者编一个结局——那条 `turn/end{interrupted}` 会是假的。
    """
    settings = _settings(tmp_path)
    _asyncio_run(_seed_half_open(settings))

    registry = LlmRegistry()
    registry.register(
        FakeLlm([text_stream("一"), text_stream("二")]),
        name="fake",
        make_default=SELECTION,
    )
    runtime = _asyncio_run(Runtime.create(settings, llm=registry))

    calls: list[str] = []
    real = runtime.resume_session

    async def spy(session_id: str):
        calls.append(session_id)
        return await real(session_id)

    monkeypatch.setattr(runtime, "resume_session", spy)

    with TestClient(create_app(settings, runtime=runtime)) as client:
        client.get(f"/sessions/{SESSION}")  # 只读：不该触发
        assert calls == []
        client.post(f"/sessions/{SESSION}/messages", json={"text": "第一次"})
        assert calls == [SESSION], "建常驻 Agent 时必须修一次"
        client.post(f"/sessions/{SESSION}/messages", json={"text": "第二次"})
        client.get(f"/sessions/{SESSION}")

    assert calls == [SESSION], "同一个写入者只接管一次，第二轮不许再修"
