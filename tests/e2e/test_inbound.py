"""入站原语：常驻 Agent、steer / inject、status。

这组测试钉的是四件会**静默**坏掉的事：

1. **inject 不许唤醒。** 空闲时投递一条"顺便说一声"却启动了一个 turn，
   现象是用户为一句闲聊付了一次模型调用——账单上看得见，界面上看不见。
2. **inbox 必须跨请求存活。** Agent 若是"每请求新建、跑完即弃"，next-step 队列会跟着
   Agent 一起消失，投递成功返回 200，而那句话从来没人读过。
3. **常驻 Agent 必须只有一个写入者。** log 和 agent 一起缓存；分叉的表现是事件流出现
   重复 seq，整个会话再也读不出来。
4. **取消过的令牌不许毒化下一轮。** 令牌是一次性的，常驻之后若沿用，
   现象是"取消过一次，这个会话从此再也跑不动"。
"""

from __future__ import annotations

import asyncio
from pathlib import Path

from fastapi.testclient import TestClient

from fakes.fake_llm import FakeLlm, text_stream
from universal_agent.agent.intelligence.routing.registry import LlmRegistry, ModelSelection
from universal_agent.agent.kernel.types.cancel import CancelCause
from universal_agent.agent.runtime.agent.inbox import InboxKind
from universal_agent.interfaces.api.app import create_app
from universal_agent.platform.bootstrap.application import Runtime
from universal_agent.platform.configuration.config import Settings
from universal_agent.security.policy.permission import PermissionMode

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


def runtime_for(tmp_path: Path, fake: FakeLlm) -> Runtime:
    registry = LlmRegistry()
    registry.register(fake, name="fake", make_default=SELECTION)
    return asyncio.run(Runtime.create(settings_for(tmp_path), llm=registry))


def _user_texts(events: list[dict[str, object]]) -> list[str]:
    out: list[str] = []
    for event in events:
        if event.get("type") != "user/message":
            continue
        message = event.get("data", {})
        content = message.get("message", {}).get("content", [])  # type: ignore[union-attr]
        for block in content:  # type: ignore[union-attr]
            if isinstance(block, dict) and block.get("type") == "text":
                out.append(str(block.get("text", "")))
    return out


def test_inject_does_not_wake_an_idle_agent(tmp_path: Path) -> None:
    fake = FakeLlm([text_stream("不该被调用")])
    app = create_app(settings_for(tmp_path), runtime=runtime_for(tmp_path, fake))

    with TestClient(app) as client:
        session_id = client.post("/sessions", json={"title": "s"}).json()["session_id"]
        response = client.post(f"/sessions/{session_id}/inject", json={"text": "顺便说一声"})
        status = client.get(f"/sessions/{session_id}/status").json()
        detail = client.get(f"/sessions/{session_id}").json()

    assert response.status_code == 200
    assert response.json()["pending_next_step"] == 1
    assert status == {
        "resident": True,
        "status": "idle",
        "pending_next_turn": 0,
        "pending_next_step": 1,
    }
    # 关键：一次模型调用都没发生，也没有任何 turn 事件。
    assert fake.calls == 0
    assert not [e for e in detail["events"] if e["type"] == "turn/start"]


def test_injected_text_survives_until_the_next_turn(tmp_path: Path) -> None:
    """投递成功之后，那句话必须真的进上下文——否则 200 是在骗人。"""
    fake = FakeLlm([text_stream("知道了")])
    app = create_app(settings_for(tmp_path), runtime=runtime_for(tmp_path, fake))

    with TestClient(app) as client:
        session_id = client.post("/sessions", json={"title": "s"}).json()["session_id"]
        client.post(f"/sessions/{session_id}/inject", json={"text": "顺便把测试也跑了"})
        result = client.post(f"/sessions/{session_id}/messages", json={"text": "开始"}).json()
        detail = client.get(f"/sessions/{session_id}").json()
        status = client.get(f"/sessions/{session_id}/status").json()

    assert result["reason"] == "completed"
    assert "顺便把测试也跑了" in _user_texts(detail["events"])
    assert status["pending_next_step"] == 0


def test_steer_is_refused_while_idle(tmp_path: Path) -> None:
    """空闲时插话没有意义，且会凭空启动一轮——所以是 409，不是"帮你跑一下"。"""
    fake = FakeLlm([text_stream("不该被调用")])
    app = create_app(settings_for(tmp_path), runtime=runtime_for(tmp_path, fake))

    with TestClient(app) as client:
        session_id = client.post("/sessions", json={"title": "s"}).json()["session_id"]
        response = client.post(f"/sessions/{session_id}/steer", json={"text": "先别动"})

    assert response.status_code == 409
    assert fake.calls == 0


def test_two_turns_share_one_resident_log(tmp_path: Path) -> None:
    """常驻之后最容易坏的地方：两个 log 对象各自追加，事件流出现重复 seq。

    断言两轮都跑完、seq 严格递增且无重复——这正是"会话还能读"的定义。
    """
    fake = FakeLlm([text_stream("第一轮"), text_stream("第二轮")])
    app = create_app(settings_for(tmp_path), runtime=runtime_for(tmp_path, fake))

    with TestClient(app) as client:
        session_id = client.post("/sessions", json={"title": "s"}).json()["session_id"]
        first = client.post(f"/sessions/{session_id}/messages", json={"text": "一"}).json()
        second = client.post(f"/sessions/{session_id}/messages", json={"text": "二"}).json()
        detail = client.get(f"/sessions/{session_id}").json()

    assert first["reason"] == "completed" and second["reason"] == "completed"
    seqs = [int(e["seq"]) for e in detail["events"]]
    assert seqs == sorted(seqs)
    assert len(seqs) == len(set(seqs))
    assert second["turn"] == first["turn"] + 1


def test_next_step_item_is_claimed_at_the_step_boundary(tmp_path: Path) -> None:
    """steer 的语义：下一个 step 边界进上下文。run 之前入队也能被消费。"""

    async def scenario() -> tuple[str, list[str]]:
        fake = FakeLlm([text_stream("好的")])
        registry = LlmRegistry()
        registry.register(fake, name="fake", make_default=SELECTION)
        rt = await Runtime.create(settings_for(tmp_path), llm=registry)
        log = await rt.new_session(title="s")
        agent = rt.agent(log)
        agent.send("开始")
        agent.steer("顺便把测试也跑了")
        assert agent.inbox.pending(InboxKind.NEXT_STEP) == 1
        result = await agent.run_turn()
        return str(result.reason), _user_texts([e.model_dump(mode="json") for e in log.events])

    reason, texts = asyncio.run(scenario())
    assert reason == "completed"
    assert "顺便把测试也跑了" in texts


def test_cancelled_token_does_not_poison_the_next_turn(tmp_path: Path) -> None:
    """取消只针对"正在跑的那一轮"，而令牌是一次性的。

    两条必须同时成立，缺一条都会出事：

    - **第一轮之前就取消 → 这一轮要中止。** 父代理取消子代理、宿主关停都是在 turn
      开始前发的信号，这里若换新令牌，等于把取消吞掉。
    - **被上一轮用过的令牌 → 下一轮要换新。** 否则常驻 Agent 会在第一个检查点立刻
      中止，现象是"取消过一次，这个会话从此再也跑不动"。
    """

    async def scenario() -> tuple[str, str]:
        fake = FakeLlm([text_stream("第一轮"), text_stream("第二轮")])
        registry = LlmRegistry()
        registry.register(fake, name="fake", make_default=SELECTION)
        rt = await Runtime.create(settings_for(tmp_path), llm=registry)
        log = await rt.new_session(title="s")
        agent = rt.agent(log)
        agent.cancel(CancelCause.USER, reason="还没开始就取消")
        agent.send("在吗")
        first = await agent.run_turn()
        agent.send("再来")
        second = await agent.run_turn()
        return str(first.reason), str(second.reason)

    first, second = asyncio.run(scenario())
    assert first == "aborted"
    assert second == "completed"


def test_rebind_is_refused_while_running(tmp_path: Path) -> None:
    """运行中换执行器 = 同一次工具调用前后看到两套策略。必须在门口挡住。"""

    async def scenario() -> bool:
        fake = FakeLlm([text_stream("好的")])
        registry = LlmRegistry()
        registry.register(fake, name="fake", make_default=SELECTION)
        rt = await Runtime.create(settings_for(tmp_path), llm=registry)
        log = await rt.new_session(title="s")
        agent = rt.agent(log)
        agent._running = True  # 直接置位：跑一个真 turn 再从外部 rebind 无法确定时序
        try:
            agent.rebind(bus=None)
        except Exception as exc:  # 这里只关心"有没有挡住"，不关心是哪一种错
            return type(exc).__name__ == "AgentError"
        finally:
            agent._running = False
        return False

    assert asyncio.run(scenario())
