"""子代理的契约测试。

四件事，每一件坏了都不会立刻报错：

1. **结论能回来**：子代理跑完，父对话只多一条工具结果；
2. **不能无限递归**：子代理里没有派生能力，`task` 必须明确拒绝而不是悄悄降级；
3. **取消会级联**：父按停止，子代理不能继续烧 token；
4. **审批能弹出来**：子代理的写操作要在**父会话**的审批通道里出现，否则用户看不到，
   只能等到 300s 超时被拒——而他根本不知道有人在等他。
"""

from __future__ import annotations

import asyncio
from pathlib import Path

from fakes.fake_llm import FakeLlm, text_stream, tool_stream
from fakes.product_kit import SELECTION, ScriptedApprover, runtime_for, settings_for
from universal_agent.agent.context.session.events import SessionEventType, TurnEndReason
from universal_agent.agent.intelligence.routing.registry import LlmRegistry
from universal_agent.agent.kernel.exceptions.errors import ErrorCode
from universal_agent.platform.bootstrap.application import Runtime
from universal_agent.security.policy.permission import PermissionMode

TASK_CALL = (
    "t1",
    "task",
    {"description": "统计模块数", "prompt": "数一下 src 下有多少个 .py 文件，只回答数字"},
)


async def test_subagent_result_comes_back_to_parent(tmp_path: Path) -> None:
    script = [
        tool_stream([TASK_CALL]),
        text_stream("12"),  # 子代理的回答
        text_stream("子代理数出来是 12 个"),  # 父代理的收尾
    ]
    runtime, fake = await runtime_for(tmp_path, script, permission=PermissionMode.ALLOW)
    try:
        log = await runtime.new_session(title="父会话")
        agent = runtime.agent(log)
        agent.send("让子代理数一下模块数")
        result = await agent.run_turn()

        assert result is not None and result.reason is TurnEndReason.COMPLETED
        results = [e for e in log.events if e.type is SessionEventType.TOOL_RESULT]
        assert len(results) == 1
        text = results[0].message().text
        assert "子代理完成" in text
        assert "12" in text
        # 工具结果里带上子会话 id，用户才能点进去看过程。
        assert "会话 s_" in text

        child_id = results[0].tool_result_value()["session_id"]
        child = await runtime.open_session(str(child_id))
        assert child.meta.parent_session == str(log.session_id)
        assert child.meta.title.startswith("↳ ")
        assert any(e.type is SessionEventType.USER_MESSAGE for e in child.events)
        assert fake.calls == 3
    finally:
        await runtime.close()


async def test_subagent_cannot_spawn_another(tmp_path: Path) -> None:
    """子代理里 `task` 必须明确失败。靠"服务不存在"而不是深度计数器——
    计数器漏减一次就是无限递归，而服务缺失没有状态可搞错。"""
    script = [
        tool_stream([TASK_CALL]),
        tool_stream([("t2", "task", {"description": "再派一个", "prompt": "再派一个"})]),
        text_stream("我派不了子代理"),
        text_stream("好的"),
    ]
    runtime, _ = await runtime_for(tmp_path, script, permission=PermissionMode.ALLOW)
    try:
        log = await runtime.new_session(title="父会话")
        agent = runtime.agent(log)
        agent.send("派一个")
        await agent.run_turn()

        child_id = next(
            e.tool_result_value()["session_id"]
            for e in log.events
            if e.type is SessionEventType.TOOL_RESULT
        )
        child = await runtime.open_session(str(child_id))
        inner = [e for e in child.events if e.type is SessionEventType.TOOL_RESULT]
        assert inner and inner[0].tool_result_code() == ErrorCode.TOOL_BLOCKED
    finally:
        await runtime.close()


async def test_cancel_cascades_to_subagent(tmp_path: Path) -> None:
    """父按停止，子代理必须停。子代理继续跑等于用户按了停止还在花钱。"""
    script = [
        tool_stream([TASK_CALL]),
        text_stream("子代理正在想" * 40),
        text_stream("父代理收尾"),
    ]
    # 本地装配一个"慢速"假模型：取消必须发生在子代理正在流式输出的那段时间里，
    # 否则测的只是"父在 turn 开始前被取消"，跟级联无关。
    fake = FakeLlm(script, delay=0.02)
    registry = LlmRegistry()
    registry.register(fake, name="fake", make_default=SELECTION)
    runtime = await Runtime.create(
        settings_for(tmp_path, permission=PermissionMode.ALLOW), llm=registry
    )
    try:
        log = await runtime.new_session(title="父会话")
        agent = runtime.agent(log)
        agent.send("派一个")
        running = asyncio.create_task(agent.run_turn())
        await asyncio.sleep(0.6)
        agent.cancel()
        result = await running

        assert result is not None and result.reason is TurnEndReason.ABORTED
        children = [
            meta
            for meta in await runtime.list_sessions()
            if meta.parent_session == str(log.session_id)
        ]
        assert len(children) == 1
        child = await runtime.open_session(children[0].session_id)
        ends = [e for e in child.events if e.type is SessionEventType.TURN_END]
        assert ends, [e.type for e in child.events]
        assert ends[0].data.get("cancel_cause") == "parent"
    finally:
        await runtime.close()


async def test_subagent_approval_surfaces_in_parent_session(tmp_path: Path) -> None:
    """子代理的写操作要在父会话的审批通道里出现：审批 UI 是按会话轮询的。"""
    script = [
        tool_stream([TASK_CALL]),
        tool_stream([("w1", "write_file", {"path": "child.txt", "content": "hi"})]),
        text_stream("写好了"),
        text_stream("子代理写完了"),
    ]
    runtime, _ = await runtime_for(tmp_path, script, permission=PermissionMode.ASK)
    try:
        log = await runtime.new_session(title="父会话")
        approver = ScriptedApprover(True)
        agent = runtime.agent(log, approver=approver)
        agent.send("派一个去写文件")
        result = await agent.run_turn()

        assert result is not None and result.reason is TurnEndReason.COMPLETED
        assert (tmp_path / "child.txt").read_text(encoding="utf-8") == "hi"
        # 先批准"要不要派子代理"，再批准子代理内部的写操作。
        assert [request.tool for request in approver.requests] == ["task", "write_file"]
        assert {request.session_id for request in approver.requests} == {str(log.session_id)}
    finally:
        await runtime.close()
