"""斜杠命令：解析边界 + 命令真的改到会话状态。

两类用例各占一半：**不该拦的不能拦**（用户打的是字，不是命令），
**该拦的要真的生效**（不落盘、只在提示里说"已清除"的清除等于没做）。
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

from fastapi.testclient import TestClient

from fakes.fake_llm import FakeLlm, text_stream, tool_stream
from universal_agent.agent.context.session import commands
from universal_agent.agent.intelligence.routing.registry import LlmRegistry, ModelSelection
from universal_agent.kernel.goal import (
    Goal,
    GoalPhase,
)
from universal_agent.interfaces.api.app import create_app
from universal_agent.platform.bootstrap.application import Runtime
from universal_agent.platform.configuration.config import Settings
from universal_agent.security.policy.permission import PermissionMode

SELECTION = ModelSelection(provider="fake", model="m")


# —— 解析 ——


def test_plain_text_is_never_a_command() -> None:
    assert commands.parse("帮我看看 /usr/bin 里有什么") is None
    assert commands.parse("a / b") is None
    assert commands.parse("") is None


def test_unknown_slash_text_is_left_for_the_model() -> None:
    """`/usr/bin` 是路径不是命令。认不出来就放过去——模型至少会回一句，
    而吞掉它会变成"我说的话去哪儿了"。"""
    assert commands.parse("/usr/bin") is None
    assert commands.parse("/deploy 先别动") is None
    # 已知命令的**前缀**也不算：`/goals` 是别的东西。
    assert commands.parse("/goals") is None


def test_known_command_is_case_insensitive_but_arguments_are_not() -> None:
    command = commands.parse("  /GOAL   Clear  ")
    assert command is not None
    assert command.name == "goal"
    # 参数不动——将来可能是大小写敏感的文件名。
    assert command.args == "Clear"


def test_command_without_arguments_means_show() -> None:
    command = commands.parse("/goal")
    assert command is not None
    assert command.args == ""
    assert command.text == "/goal"


# —— 执行 ——


def goal(phase: GoalPhase = GoalPhase.ACTIVE) -> Goal:
    return Goal(id="g1", objective="把登录页改好", phase=phase, revision=1)


def test_clear_returns_a_tombstone_friendly_result() -> None:
    result = commands.run(commands.Command("goal", "clear"), goal())

    assert result.goal is None
    # operation 非空是"要落一条 goal/change"的信号，不能靠猜 text。
    assert result.operation == "clear"
    assert "已清除" in result.text and "g1" in result.text


def test_clear_without_a_goal_does_nothing_and_says_so() -> None:
    """说"本来就没有"比说"已清除"诚实——后者让人以为刚才有东西被删了。"""
    result = commands.run(commands.Command("goal", "clear"), None)

    assert result.goal is None
    assert result.operation is None
    assert "没有目标" in result.text


def test_show_lists_the_current_goal() -> None:
    result = commands.run(commands.Command("goal", ""), goal(GoalPhase.BLOCKED))

    assert result.operation is None
    assert "把登录页改好" in result.text
    assert "blocked" in result.text


def test_unknown_subcommand_keeps_the_goal() -> None:
    result = commands.run(commands.Command("goal", "delete"), goal())

    assert result.goal is not None
    assert result.operation is None
    assert "clear" in result.text


# —— 通过 HTTP 走一遍 ——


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


async def runtime_for(tmp_path: Path, script: list[object]) -> Runtime:
    registry = LlmRegistry()
    registry.register(FakeLlm(script), name="fake", make_default=SELECTION)
    return await Runtime.create(settings_for(tmp_path), llm=registry)


def frames_of(response) -> list[dict[str, object]]:
    out: list[dict[str, object]] = []
    for line in response.iter_lines():
        if line.startswith("data: "):
            out.append(json.loads(line[6:]))
    return out


def test_stream_clear_command_skips_the_model(tmp_path: Path) -> None:
    """`/goal clear` 不该花一次模型调用——结果本来就可预测。"""
    runtime = asyncio.run(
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
    fake = runtime.llm.adapter_for(SELECTION.provider)

    with TestClient(app) as client:
        session_id = client.post("/sessions", json={"title": "s"}).json()["session_id"]
        with client.stream(
            "POST", f"/sessions/{session_id}/stream", json={"text": "改登录页"}
        ) as response:
            frames_of(response)
        assert client.get(f"/sessions/{session_id}").json()["goal"] is not None
        calls_before = fake.calls

        with client.stream(
            "POST", f"/sessions/{session_id}/stream", json={"text": "/goal clear"}
        ) as response:
            frames = frames_of(response)
        detail = client.get(f"/sessions/{session_id}").json()

    assert fake.calls == calls_before
    assert detail["goal"] is None
    # 提醒必须送到前端，否则用户只能靠"徽章消失了"猜它有没有生效。
    notices = [frame for frame in frames if frame["type"] == "agent/notice"]
    assert len(notices) == 1
    assert "已清除" in notices[0]["data"]["text"]
    # 命令不产生任何 turn 级帧。
    assert not any(frame["type"] == "agent/step-start" for frame in frames)
    # 用户那句话仍然留痕：他确实打了这句。
    assert any(
        event["type"] == "user/message" and "/goal clear" in json.dumps(event, ensure_ascii=False)
        for event in detail["events"]
    )


def test_non_stream_endpoint_also_runs_commands(tmp_path: Path) -> None:
    """脚本与 CLI 用非流式端点，它们也得能清目标。"""
    runtime = asyncio.run(runtime_for(tmp_path, [text_stream("hi")]))
    app = create_app(settings_for(tmp_path), runtime=runtime)

    with TestClient(app) as client:
        session_id = client.post("/sessions", json={"title": "s"}).json()["session_id"]
        body = client.post(f"/sessions/{session_id}/messages", json={"text": "/goal clear"}).json()

    assert body["command"] == "/goal clear"
    assert body["goal"] is None
    assert body["operation"] is None  # 本来就没有目标
    assert "没有目标" in body["text"]
