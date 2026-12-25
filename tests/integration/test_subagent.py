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
from universal_agent.bootstrap.application import Runtime
from universal_agent.kernel.errors import ErrorCode
from universal_agent.model.registry import LlmRegistry
from universal_agent.security.permission import (
    ApprovalOutcome,
    ApprovalRequest,
    PermissionMode,
)
from universal_agent.session.events import (
    SessionEventType,
    TurnEndReason,
)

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
        # 等子会话真正出现再取消：固定 sleep 在高负载下可能在父代理还没派生子代理时就取消，
        # 测到的就不是"级联取消"了（全量并发时曾出现 children == 0）。
        children: list = []
        deadline = asyncio.get_running_loop().time() + 10.0
        while asyncio.get_running_loop().time() < deadline:
            children = [
                meta
                for meta in await runtime.list_sessions()
                if meta.parent_session == str(log.session_id)
            ]
            if children:
                break
            await asyncio.sleep(0.02)
        assert len(children) == 1
        agent.cancel()
        result = await running

        assert result is not None and result.reason is TurnEndReason.ABORTED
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


class _SelectiveApprover:
    """只批准指定的工具，其余拒绝；记录所有转给自己的审批请求。"""

    def __init__(self, allowed_tools: set[str]) -> None:
        self._allowed = allowed_tools
        self.requests: list[ApprovalRequest] = []

    async def approve(self, request: ApprovalRequest) -> ApprovalOutcome:
        self.requests.append(request)
        return ApprovalOutcome(approved=request.tool in self._allowed, note="selective")


async def test_background_subagent_inherits_unattended_exec_guard(tmp_path: Path) -> None:
    """FIX-R2 / B4：批准父代理的 task 不代表批准子代理内部的危险操作。"""
    script = [
        tool_stream([TASK_CALL]),
        tool_stream([("s1", "shell", {"command": "echo child > child_ran.txt", "timeout_s": 20})]),
        text_stream("子任务结束"),
        text_stream("父代理结束"),
    ]
    runtime, _ = await runtime_for(tmp_path, script, permission=PermissionMode.ALLOW)
    try:
        assert runtime.settings.task_driver_allow_unattended_exec is False
        log = await runtime.new_session(title="后台父会话")
        approver = _SelectiveApprover({"task"})
        agent = runtime.agent(
            log, approver=approver, permission=PermissionMode.ALLOW, background=True
        )
        agent.send("派子任务")
        result = await agent.run_turn()
        assert result is not None and result.reason is TurnEndReason.COMPLETED

        # 父 task 被批准；子 shell 必须同样触发后台无人值守守卫并逐次确认 →
        # 用户只批了 task，没有批 shell，因此 shell 必须被拒绝、不能落盘。
        tools = [getattr(r, "tool", None) for r in approver.requests]
        assert tools == ["task", "shell"], tools
        for request in approver.requests:
            assert request.session_id == str(log.session_id)
            assert request.must_confirm is True
        shell_request = approver.requests[1]
        assert "后台无人值守轮次不得自动执行" in shell_request.reason
        assert not (tmp_path / "child_ran.txt").exists()

        task_result = next(
            e
            for e in log.events
            if e.type is SessionEventType.TOOL_RESULT and e.message().tool_call_id == "t1"
        )
        child = await runtime.open_session(str(task_result.tool_result_value()["session_id"]))
        shell_results = [
            e
            for e in child.events
            if e.type is SessionEventType.TOOL_RESULT and e.message().tool_call_id == "s1"
        ]
        assert shell_results, [e.type for e in child.events]
        assert shell_results[0].tool_result_code() == ErrorCode.TOOL_DENIED
    finally:
        await runtime.close()


async def test_foreground_subagent_keeps_foreground_semantics(tmp_path: Path) -> None:
    """前台子代理不继承后台守卫：同样的 shell 在显式 ALLOW 下无需审批即可执行。"""
    script = [
        tool_stream([TASK_CALL]),
        tool_stream([("s1", "shell", {"command": "echo fg > child_fg.txt", "timeout_s": 20})]),
        text_stream("子任务结束"),
        text_stream("父代理结束"),
    ]
    # 本用例验证的是"前台子代理不继承后台无人值守守卫"这一语义，需要真实 cmd 落盘。
    # 默认 shell_sandbox=subagent 会在子代理 shell 上叠加进程沙箱；本开发机宿主注入的
    # DLL 在 Low 完整性下无法加载（cmd.exe exit 5），与本用例要验证的守卫语义无关，
    # 故此处固定关闭沙箱。沙箱本身由 tests/unit/test_shell_sandbox.py 与实测证据覆盖。
    runtime, _ = await runtime_for(
        tmp_path, script, permission=PermissionMode.ALLOW, shell_sandbox="off"
    )
    try:
        log = await runtime.new_session(title="前台父会话")
        agent = runtime.agent(log, permission=PermissionMode.ALLOW, background=False)
        agent.send("派子任务")
        result = await agent.run_turn()
        assert result is not None and result.reason is TurnEndReason.COMPLETED
        assert (tmp_path / "child_fg.txt").read_text(encoding="utf-8").strip() == "fg"
    finally:
        await runtime.close()


async def test_subagent_permission_cannot_exceed_parent(tmp_path: Path) -> None:
    """子代理继承父有效权限档位，而不是回落到系统设置：父 ASK 时子写文件仍需审批。"""
    script = [
        tool_stream([TASK_CALL]),
        tool_stream([("w1", "write_file", {"path": "child.txt", "content": "hi"})]),
        text_stream("写不了"),
        text_stream("父代理结束"),
    ]
    # 系统设置是 ALLOW，但父代理这次请求被显式收窄为 ASK；子代理不能借设置提权。
    runtime, _ = await runtime_for(tmp_path, script, permission=PermissionMode.ALLOW)
    try:
        log = await runtime.new_session(title="ASK 父会话")
        approver = _SelectiveApprover({"task"})
        agent = runtime.agent(
            log, approver=approver, permission=PermissionMode.ASK, background=False
        )
        agent.send("派子任务")
        result = await agent.run_turn()
        assert result is not None and result.reason is TurnEndReason.COMPLETED

        assert [r.tool for r in approver.requests] == ["task", "write_file"]
        assert {r.session_id for r in approver.requests} == {str(log.session_id)}
        assert not (tmp_path / "child.txt").exists()
        task_result = next(
            e
            for e in log.events
            if e.type is SessionEventType.TOOL_RESULT and e.message().tool_call_id == "t1"
        )
        child = await runtime.open_session(str(task_result.tool_result_value()["session_id"]))
        write_results = [
            e
            for e in child.events
            if e.type is SessionEventType.TOOL_RESULT and e.message().tool_call_id == "w1"
        ]
        assert write_results, [e.type for e in child.events]
        assert write_results[0].tool_result_code() == ErrorCode.TOOL_DENIED
    finally:
        await runtime.close()


async def test_readonly_parent_cannot_delegate_execution(tmp_path: Path) -> None:
    """父为 READONLY 时连 task（EXEC）本身都被拒绝，不存在“借子代理执行”的路径。"""
    script = [tool_stream([TASK_CALL]), text_stream("父代理结束")]
    runtime, _ = await runtime_for(tmp_path, script, permission=PermissionMode.READONLY)
    try:
        log = await runtime.new_session(title="只读父会话")
        approver = _SelectiveApprover({"task", "shell", "write_file"})
        agent = runtime.agent(
            log, approver=approver, permission=PermissionMode.READONLY, background=True
        )
        agent.send("派子任务")
        result = await agent.run_turn()
        assert result is not None and result.reason is TurnEndReason.COMPLETED
        assert approver.requests == []
        task_results = [
            e
            for e in log.events
            if e.type is SessionEventType.TOOL_RESULT and e.message().tool_call_id == "t1"
        ]
        assert task_results and task_results[0].tool_result_code() == ErrorCode.TOOL_DENIED
        children = [
            meta
            for meta in await runtime.list_sessions()
            if meta.parent_session == str(log.session_id)
        ]
        assert children == []
    finally:
        await runtime.close()
