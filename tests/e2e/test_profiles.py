"""C 方案的验收实验：同一个 Agent Core，换装配。

三条要证明的事：

1. `profile` 能在装配层裁出不同能力集，而 `runtime/` 与 `session/` 一行不改；
2. Mock / MQTT 互换只影响注入的 store；
3. 子代理拿到的工具**永远不超过父代理**——这是最容易被忽略的后门。
"""

from __future__ import annotations

import socket
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest
from _harness import harness_path
from pydantic import BaseModel

from fakes.fake_llm import FakeLlm, text_stream, tool_stream
from fakes.product_kit import SELECTION, runtime_for, settings_for
from universal_agent.agent.context.builder.profiles import PROFILES, Profile, select
from universal_agent.agent.context.session.events import SessionEventType, TurnEndReason
from universal_agent.agent.intelligence.routing.registry import LlmRegistry
from universal_agent.agent.kernel.exceptions.errors import ErrorCode
from universal_agent.extensions.capabilities.contracts.types import ToolDefinition, ToolOutcome
from universal_agent.extensions.capabilities.tools.registry.registry import ToolRegistry
from universal_agent.platform.bootstrap.application import Runtime
from universal_agent.security.policy.permission import PermissionMode

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = harness_path("scripts", "virtual_home.py")
HOST, PORT, PREFIX = "127.0.0.1", 1883, "home_prof"


def names_of(agent: object) -> tuple[str, ...]:
    """读 Agent 实际装配的注册表。

    测试碰私有属性是可以的：这里要验证的正是"装配结果"，而公开接口只暴露 schema 的形状。
    """
    return agent._executor.registry.names  # type: ignore[attr-defined]


# —— 装配层 ——


async def test_default_profile_keeps_every_tool(tmp_path: Path) -> None:
    runtime, _ = await runtime_for(tmp_path, [text_stream("hi")], permission=PermissionMode.ALLOW)
    try:
        log = await runtime.new_session(title="p")
        # 不传 profile 与显式传 "default" 必须等价——否则实验会悄悄改变现有行为。
        implicit = runtime.agent(log)
        explicit = runtime.build_agent(await runtime.new_session(title="p2"), profile="default")
        assert implicit._executor.registry.names == runtime.tools.names  # type: ignore[attr-defined]
        assert explicit._executor.registry.names == runtime.tools.names  # type: ignore[attr-defined]
    finally:
        await runtime.close()


async def test_home_only_selects_home_family(tmp_path: Path) -> None:
    runtime, _ = await runtime_for(tmp_path, [text_stream("hi")], permission=PermissionMode.ALLOW)
    try:
        log = await runtime.new_session(title="p")
        agent = runtime.build_agent(log, profile="home_only")
        names = names_of(agent)

        assert "home_observe" in names
        assert "home_light_set_brightness" in names
        # 与设备无关的机制工具保留：受限 Agent 也要能列计划、派（同样受限的）子代理。
        assert "task" in names and "todo_write" in names
        # 电脑世界的能力必须消失。
        assert "shell" not in names
        assert "write_file" not in names
        assert "read_file" not in names
    finally:
        await runtime.close()


async def test_profile_select_is_glob_based() -> None:
    """glob 而不是名单：加一个新 home 工具不需要改 profile。"""
    names = ["home_observe", "home_light_turn_on", "home_lock_unlock", "shell"]
    assert select(names, ("home_*",)) == ("home_observe", "home_light_turn_on", "home_lock_unlock")
    assert select(names, None) == tuple(names)
    assert PROFILES["home_only"].prompt is not None


async def test_shell_family_cannot_be_split(tmp_path: Path) -> None:
    """选了 `shell` 就必须带上 `shell_output` / `shell_kill`。

    拆开的后果不是"少一个工具"：模型超时被转后台，却读不到输出也杀不掉进程，于是退回重跑
    ——正是 C0 要消灭的行为。现象离"profile glob 写错"很远，所以宁可启动就失败。
    """
    runtime, _ = await runtime_for(tmp_path, [text_stream("hi")], permission=PermissionMode.ALLOW)
    try:
        broken = Profile(name="broken", tools=("shell", "read_file"))
        patched = {**PROFILES, "broken": broken}
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr("universal_agent.agent.context.builder.profiles.PROFILES", patched)
            with pytest.raises(ValueError, match="shell_output"):
                runtime.build_agent(await runtime.new_session(title="p"), profile="broken")
    finally:
        await runtime.close()


# —— Test B：Home + Mock ——


async def test_home_only_runs_mock_round_trip(tmp_path: Path) -> None:
    script = [
        tool_stream([("h1", "home_observe", {})]),
        tool_stream(
            [("h2", "home_light_set_brightness", {"target": "light.living_room_main", "level": 40})]
        ),
        tool_stream([("h3", "home_observe", {})]),
        text_stream("客厅主灯已调到 40%"),
    ]
    runtime, _ = await runtime_for(tmp_path, script, permission=PermissionMode.ALLOW)
    try:
        log = await runtime.new_session(title="home_only + mock")
        agent = runtime.build_agent(log, profile="home_only")
        agent.send("把客厅主灯调到 40%")
        result = await agent.run_turn()

        assert result is not None and result.reason is TurnEndReason.COMPLETED
        # 最后一次 observe 的 value 里能看到真实状态变化。
        observes = [
            e
            for e in log.events
            if e.type is SessionEventType.TOOL_RESULT and e.message().tool_call_id == "h3"
        ]
        snapshot = observes[0].tool_result_value()
        light = next(
            item for item in snapshot["entities"] if item["entity_id"] == "light.living_room_main"
        )
        assert light["state"]["brightness"] == 40
        assert light["state"]["power"] == "on"
    finally:
        await runtime.close()


# —— Test A：Home + MQTT ——


def _broker() -> bool:
    try:
        with socket.create_connection((HOST, PORT), timeout=0.5):
            return True
    except OSError:
        return False


@pytest.fixture
def mqtt_world() -> Iterator[subprocess.Popen[str]]:
    """起进程放在同步 fixture 里：在 async 测试体内 Popen 会阻塞事件循环。"""
    proc = subprocess.Popen(
        [sys.executable, str(SCRIPT), "--prefix", PREFIX],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
        encoding="utf-8",
    )
    assert proc.stdout is not None
    assert proc.stdout.readline().strip() == "ready"
    yield proc
    proc.terminate()
    proc.wait(timeout=5)


@pytest.mark.skipif(not _broker(), reason="需要本机 mosquitto")
async def test_home_only_runs_mqtt_round_trip(
    tmp_path: Path, mqtt_world: subprocess.Popen[str]
) -> None:
    script = [
        tool_stream([("h1", "home_observe", {})]),
        tool_stream([("h2", "home_light_turn_on", {"target": "light.living_room_strip"})]),
        text_stream("客厅氛围灯已打开"),
    ]
    fake = FakeLlm(script)
    registry = LlmRegistry()
    registry.register(fake, name="fake", make_default=SELECTION)
    settings = settings_for(tmp_path, permission=PermissionMode.ALLOW).model_copy(
        update={"home_world": "mqtt", "home_topic_prefix": PREFIX, "mqtt_timeout_s": 2.0}
    )
    runtime = await Runtime.create(settings, llm=registry)
    try:
        log = await runtime.new_session(title="home_only + mqtt")
        agent = runtime.build_agent(log, profile="home_only")
        agent.send("打开客厅氛围灯")
        result = await agent.run_turn()

        assert result is not None and result.reason is TurnEndReason.COMPLETED
        results = [e for e in log.events if e.type is SessionEventType.TOOL_RESULT]
        action = results[-1].data.get("action")
        assert isinstance(action, dict)
        assert action["status"] == "succeeded"
        assert action["observed"] == {"power": "on", "brightness": 30, "available": True}
    finally:
        await runtime.close()


# —— Test C：子代理只能更小 ——


async def test_subagent_gets_only_requested_capabilities(tmp_path: Path) -> None:
    script = [
        tool_stream(
            [
                (
                    "t1",
                    "task",
                    {
                        "description": "看设备",
                        "prompt": "看一下家里有什么设备",
                        "capabilities": ["home_*"],
                    },
                )
            ]
        ),
        # 子代理：先调 home 工具（应成功），再试 write_file（应不存在）
        tool_stream(
            [
                ("h1", "home_observe", {}),
                ("w1", "write_file", {"path": "x.txt", "content": "boom"}),
            ]
        ),
        text_stream("我看完了"),
        text_stream("子代理说家里有设备"),
    ]
    runtime, _ = await runtime_for(tmp_path, script, permission=PermissionMode.ALLOW)
    try:
        log = await runtime.new_session(title="父")
        agent = runtime.build_agent(log, profile="default")
        agent.send("派个子代理看设备")
        await agent.run_turn()

        child_id = next(
            e.tool_result_value()["session_id"]
            for e in log.events
            if e.type is SessionEventType.TOOL_RESULT
        )
        child = await runtime.open_session(str(child_id))

        results = {
            e.message().tool_call_id: e
            for e in child.events
            if e.type is SessionEventType.TOOL_RESULT
        }
        assert results["h1"].tool_result_code() is None  # home_observe 可用
        assert results["w1"].tool_result_code() == ErrorCode.TOOL_NOT_FOUND  # write_file 不在注册表
        assert not (tmp_path / "x.txt").exists()
    finally:
        await runtime.close()


async def test_subagent_inherits_parent_restriction(tmp_path: Path) -> None:
    """后门检查：父是 home_only、子代理不传 capabilities 时，子代理不能拿到全量工具。

    如果 spawner 用 `self.tools`（Runtime 全量）而不是父的注册表，这一条就会红。
    """
    script = [
        tool_stream([("t1", "task", {"description": "随便", "prompt": "试一下写文件"})]),
        # 子代理不带 capabilities，试着写文件
        tool_stream([("w1", "write_file", {"path": "y.txt", "content": "x"})]),
        text_stream("写不了"),
        text_stream("好的"),
    ]
    runtime, _ = await runtime_for(tmp_path, script, permission=PermissionMode.ALLOW)
    try:
        log = await runtime.new_session(title="父")
        agent = runtime.build_agent(log, profile="home_only")
        agent.send("派个子代理")
        await agent.run_turn()

        child_id = next(
            e.tool_result_value()["session_id"]
            for e in log.events
            if e.type is SessionEventType.TOOL_RESULT
        )
        child = await runtime.open_session(str(child_id))
        inner = [e for e in child.events if e.type is SessionEventType.TOOL_RESULT]
        assert inner and inner[0].tool_result_code() == ErrorCode.TOOL_NOT_FOUND
        assert not (tmp_path / "y.txt").exists()
    finally:
        await runtime.close()


def test_registry_subset_does_not_mutate_source() -> None:
    """裁剪必须产生新注册表：共享一份再删工具会污染别的 Agent。"""
    from universal_agent.security.policy.permission import DangerLevel

    async def noop(ctx: object, args: object) -> ToolOutcome:
        return ToolOutcome(content="ok")

    class A(BaseModel):
        pass

    registry = ToolRegistry()
    for name in ("home_a", "shell"):
        registry.register(
            ToolDefinition(
                name=name, description="d", args_model=A, handler=noop, danger=DangerLevel.READ
            )
        )
    subset = registry.subset(["home_a"])
    assert subset.names == ("home_a",)
    assert registry.names == ("home_a", "shell")
