"""每轮步数上限：`max_steps` 跟着请求走，而不是跟着进程走。

为什么它必须能从外面传：同一个 Runtime 同时在服务两类调用方——终端里没人催，
电话里 15 步就是 150 秒（实测：问"家里有哪些设备"时 Agent 去翻自己的源码，
走了 15 步、150 秒）。步数是**这一轮的耐心**，不是机器的能力，所以只能由
发起方声明。这里钉住三件事：

1. 传了就按传的走（不是"配了但没生效"）；
2. 不传就沿用服务端配置（不能悄悄变成 1 步，那会把所有长任务切死）；
3. 传一个非法值要 422（0 步意味着永远不做，是配错了而不是配紧了）。
"""

from __future__ import annotations

import asyncio
from pathlib import Path

from fastapi.testclient import TestClient

from fakes.fake_llm import FakeLlm, text_stream, tool_stream
from universal_agent.agent.intelligence.routing.registry import LlmRegistry, ModelSelection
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


def runtime_for(tmp_path: Path, script: list[object]) -> Runtime:
    registry = LlmRegistry()
    registry.register(FakeLlm(script), name="fake", make_default=SELECTION)
    return asyncio.run(Runtime.create(settings_for(tmp_path), llm=registry))


def _read_twice() -> list[object]:
    """两步工具调用。工具是 `list_dir(".")`：不会改任何东西，也不依赖内容。"""
    return [
        tool_stream([("c1", "list_dir", {"path": "."})]),
        tool_stream([("c2", "list_dir", {"path": "."})]),
        text_stream("看完了"),
    ]


def test_request_budget_cuts_the_turn_short(tmp_path: Path) -> None:
    """传 `max_steps=2`：同一份脚本在第 2 步就被闸住，不再往下走。

    脚本里留着第 3 段文本，所以"第 3 段从没被取用过"这件事不是靠断言步数
    推出来的——FakeLlm 在被多要一次时会抛错，跑到底会直接炸成 error。
    """
    runtime = runtime_for(tmp_path, _read_twice())
    app = create_app(settings_for(tmp_path), runtime=runtime)

    with TestClient(app) as client:
        session_id = client.post("/sessions", json={"title": "s"}).json()["session_id"]
        result = client.post(
            f"/sessions/{session_id}/messages",
            json={"text": "看看目录", "max_steps": 2},
        ).json()

    assert result["reason"] == "blocked"
    assert result["steps"] == 2
    assert "step budget exhausted (2)" in (result["error"] or {}).get("message", "")


def test_no_budget_keeps_the_server_default(tmp_path: Path) -> None:
    """不传就按服务端 24 步走：同一份脚本能跑完，结果是"做完了"。"""
    runtime = runtime_for(tmp_path, _read_twice())
    app = create_app(settings_for(tmp_path), runtime=runtime)

    with TestClient(app) as client:
        session_id = client.post("/sessions", json={"title": "s"}).json()["session_id"]
        result = client.post(
            f"/sessions/{session_id}/messages", json={"text": "看看目录"}
        ).json()

    assert result["reason"] == "completed"
    assert result["steps"] == 3
    assert result["text"] == "看完了"


def test_stream_accepts_the_same_budget(tmp_path: Path) -> None:
    """流式端点也要认这个字段。

    两个端点各写一遍装配很啰嗦，但漏一个的后果是"电话走流式就被限住、
    走普通端点就不限"——这种不一致查起来比多写三行贵得多。
    """
    runtime = runtime_for(tmp_path, _read_twice())
    app = create_app(settings_for(tmp_path), runtime=runtime)

    with TestClient(app) as client:
        session_id = client.post("/sessions", json={"title": "s"}).json()["session_id"]
        with client.stream(
            "POST",
            f"/sessions/{session_id}/stream",
            json={"text": "看看目录", "max_steps": 2},
        ) as response:
            list(response.iter_lines())
        detail = client.get(f"/sessions/{session_id}").json()

    ends = [
        event["data"]
        for event in detail["events"]
        if event["type"] == "turn/end"
    ]
    assert ends and ends[-1]["reason"] == "blocked"


def test_zero_budget_is_rejected(tmp_path: Path) -> None:
    """0 步 = 永远不做。这是配错了，不是配紧了，所以挡在门口（422）。"""
    runtime = runtime_for(tmp_path, _read_twice())
    app = create_app(settings_for(tmp_path), runtime=runtime)

    with TestClient(app) as client:
        session_id = client.post("/sessions", json={"title": "s"}).json()["session_id"]
        response = client.post(
            f"/sessions/{session_id}/messages",
            json={"text": "看看目录", "max_steps": 0},
        )

    assert response.status_code == 422
