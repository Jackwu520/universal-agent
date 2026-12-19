"""Agent Loop 追踪身份链：验证 trace_context 随请求生成、跨轮次递增、带工具结果。

这里用 FakeLlm 捕获 LlmRequest（它带 trace_context），验证 Loop 侧生成的身份正确；
Provider 快照一致性由 unit/test_llm_trace.py 与 OpenAI 适配器的 MockTransport 覆盖。
"""

from __future__ import annotations

from pathlib import Path

from fakes.fake_llm import text_stream, tool_stream
from fakes.loop_harness import Harness
from universal_agent.agent.intelligence.contracts.types import LlmTraceContext
from universal_agent.security.policy.permission import PermissionMode


def _ctx(request: object) -> LlmTraceContext:
    ctx = getattr(request, "trace_context", None)
    assert ctx is not None, "Loop 必须为每个请求生成追踪身份"
    return ctx


async def test_each_request_has_unique_trace_identity(tmp_path: Path) -> None:
    harness = Harness(
        tmp_path,
        [text_stream("一"), text_stream("二")],
        mode=PermissionMode.ALLOW,
    )
    agent, fake, _log = await harness.build()

    agent.send("第一句")
    await agent.run_turn()
    agent.send("第二句")
    await agent.run_turn()

    assert fake.calls == 2
    first, second = [_ctx(req) for req in fake.requests]
    assert first.request_id != second.request_id, "每次请求必须独立 id"
    assert first.session_id == second.session_id
    assert first.turn_id != second.turn_id, "跨轮次 turn_id 必须递增"
    assert first.agent_role == "primary"
    assert first.source == "agent_loop"
    assert first.retry_group is not None, "重试组标识必须存在，供重试拆分归因"
    assert second.retry_group is not None


async def test_trace_context_carries_real_prompt_sections(tmp_path: Path) -> None:
    harness = Harness(tmp_path, [text_stream("好")], mode=PermissionMode.ALLOW)
    agent, fake, _log = await harness.build()

    agent.send("在吗")
    await agent.run_turn()

    ctx = _ctx(fake.requests[0])
    assert ctx.sections, "system 分节必须投影到追踪上下文"
    assert all(hasattr(section, "body") for section in ctx.sections), (
        "LlmTraceSection 必须有 body，否则 loop 构造会抛 ValidationError"
    )
    assert any(section.chars > 0 for section in ctx.sections)


async def test_tool_result_step_records_step_id(tmp_path: Path) -> None:
    harness = Harness(
        tmp_path,
        [
            tool_stream([("c1", "echo", {"text": "hi"})]),
            text_stream("完成"),
        ],
        mode=PermissionMode.ALLOW,
    )
    agent, fake, _log = await harness.build()

    agent.send("回显一下")
    await agent.run_turn()

    assert fake.calls == 2
    first, second = [_ctx(req) for req in fake.requests]
    assert first.step_id != second.step_id, "工具结果应在下一步请求中体现新的 step_id"
    assert first.turn_id == second.turn_id, "同一次工具往返属于同一轮"
