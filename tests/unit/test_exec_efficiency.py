"""执行效率与并发优化定向测试（TASK-01..06）。

只覆盖本轮改动，不重复既有全量；用例数控制在精简验证范围内。
"""

from __future__ import annotations

import asyncio
from pathlib import Path

from pydantic import BaseModel

from universal_agent.agent.intelligence.contracts.types import ToolCallBlock
from universal_agent.kernel.cancel import (
    CancelCause,
    CancelToken,
)
from universal_agent.agent.runtime.task.subagent_runs import (
    SubagentRunRegistry,
    SubagentRunState,
)
from universal_agent.extensions.capabilities.contracts.types import (
    ToolContext,
    ToolDefinition,
    ToolOutcome,
)
from universal_agent.extensions.capabilities.tools.definitions.task import (
    TaskArgs,
    _background_mode,
)
from universal_agent.extensions.capabilities.tools.executor.executor import ToolExecutor
from universal_agent.extensions.capabilities.tools.registry.registry import ToolRegistry
from universal_agent.security.policy.permission import (
    DangerLevel,
    PermissionMode,
    Policy,
)


class _Args(BaseModel):
    path: str = ""
    value: str = ""


def _call(name: str, call_id: str, **args: object) -> ToolCallBlock:
    return ToolCallBlock(id=call_id, name=name, arguments=dict(args))


def _ctx(cancel: CancelToken | None = None) -> ToolContext:
    return ToolContext(session_id="s_test", turn=1, step=1, cancel=cancel)


def _executor(registry: ToolRegistry, *, max_parallel: int = 0) -> ToolExecutor:
    return ToolExecutor(registry, Policy(mode=PermissionMode.ALLOW), max_parallel=max_parallel)


# ——— TASK-01：混合批次并发 ———


async def test_mixed_batch_parallel_not_serialized_by_unsafe_tail() -> None:
    """可并行段 + 不可并行段：不可并行尾部不拖累前面的并行调用。"""
    trace: list[str] = []

    async def safe_handler(context: ToolContext, args: _Args) -> ToolOutcome:
        trace.append(f"start:{args.value}")
        await asyncio.sleep(0.03)
        trace.append(f"end:{args.value}")
        return ToolOutcome(content=args.value)

    async def unsafe_handler(context: ToolContext, args: _Args) -> ToolOutcome:
        trace.append("start:unsafe")
        await asyncio.sleep(0.01)
        trace.append("end:unsafe")
        return ToolOutcome(content="unsafe")

    registry = ToolRegistry()
    for name in ("a", "b"):
        registry.register(
            ToolDefinition(
                name=name,
                description="x",
                args_model=_Args,
                handler=safe_handler,
                danger=DangerLevel.READ,
                concurrency_safe=True,
            )
        )
    registry.register(
        ToolDefinition(
            name="unsafe",
            description="x",
            args_model=_Args,
            handler=unsafe_handler,
        )
    )
    executor = _executor(registry)

    runs = await executor.run_batch(
        [
            _call("a", "c1", value="a"),
            _call("b", "c2", value="b"),
            _call("unsafe", "c3"),
        ],
        _ctx(),
    )
    assert [run.outcome.content for run in runs] == ["a", "b", "unsafe"]
    # 两个 safe 都 start 之后才有 end（真并行），unsafe 段在它们之后。
    assert trace.index("start:a") < trace.index("end:a")
    assert trace.index("start:b") < trace.index("end:b")
    assert trace[0] == "start:a" and trace[1] == "start:b"
    assert trace[-2:] == ["start:unsafe", "end:unsafe"]


async def test_conflicting_writes_are_serialized() -> None:
    """同资源写入串行，不同资源并行。"""
    active = 0
    peak = 0
    order: list[str] = []

    async def handler(context: ToolContext, args: _Args) -> ToolOutcome:
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        order.append(f"start:{args.path}")
        await asyncio.sleep(0.03)
        active -= 1
        order.append(f"end:{args.path}")
        return ToolOutcome(content=args.path)

    registry = ToolRegistry()
    registry.register(
        ToolDefinition(
            name="write",
            description="x",
            args_model=_Args,
            handler=handler,
            danger=DangerLevel.WRITE,
            concurrency_safe=True,
        )
    )
    executor = _executor(registry)

    # 同一路径两次：串行
    await executor.run_batch(
        [_call("write", "c1", path="a.txt"), _call("write", "c2", path="a.txt")],
        _ctx(),
    )
    assert peak == 1
    assert order == ["start:a.txt", "end:a.txt", "start:a.txt", "end:a.txt"]


async def test_parent_child_paths_conflict() -> None:
    """写 a/ 与写 a/b.txt 视为冲突，串行执行。"""
    active = 0
    peak = 0

    async def handler(context: ToolContext, args: _Args) -> ToolOutcome:
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        await asyncio.sleep(0.03)
        active -= 1
        return ToolOutcome(content=args.path)

    registry = ToolRegistry()
    registry.register(
        ToolDefinition(
            name="write",
            description="x",
            args_model=_Args,
            handler=handler,
            danger=DangerLevel.WRITE,
            concurrency_safe=True,
        )
    )
    executor = _executor(registry)
    await executor.run_batch(
        [_call("write", "c1", path="dir"), _call("write", "c2", path="dir/b.txt")],
        _ctx(),
    )
    assert peak == 1


async def test_tool_concurrency_cap_enforced() -> None:
    """工具并发上限：并行批次内同时在途数不超过上限。"""
    active = 0
    peak = 0

    async def handler(context: ToolContext, args: _Args) -> ToolOutcome:
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        await asyncio.sleep(0.03)
        active -= 1
        return ToolOutcome(content=args.value)

    registry = ToolRegistry()
    for name in ("a", "b", "c"):
        registry.register(
            ToolDefinition(
                name=name,
                description="x",
                args_model=_Args,
                handler=handler,
                danger=DangerLevel.READ,
                concurrency_safe=True,
            )
        )
    executor = _executor(registry, max_parallel=2)
    runs = await executor.run_batch(
        [
            _call("a", "c1", value="a"),
            _call("b", "c2", value="b"),
            _call("c", "c3", value="c"),
        ],
        _ctx(),
    )
    assert len(runs) == 3
    assert peak <= 2


# ——— TASK-02：后台子代理 ———


def test_background_mode_only_for_readonly() -> None:
    assert _background_mode(
        TaskArgs(description="xy", prompt="y", mode="background", readonly=True)
    )
    assert not _background_mode(
        TaskArgs(description="xy", prompt="y", mode="background", readonly=False)
    )
    assert not _background_mode(TaskArgs(description="xy", prompt="y", readonly=True))


async def test_background_run_overlaps_main_and_reports_result(tmp_path: Path) -> None:
    """后台子代理与主代理执行时间真实重叠，结果可查询。"""
    registry = SubagentRunRegistry(path=tmp_path / "runs.jsonl")
    started = asyncio.Event()

    async def body(token: CancelToken) -> tuple[str, str, str, int]:
        started.set()
        await asyncio.sleep(0.03)
        return ("child-session", "结论", "completed", 3)

    record = registry.submit(parent_session="s_parent", title="后台调研", body=body)
    await started.wait()
    # 主代理此时可继续（run 仍在 running）
    assert registry.get(record.run_id) is not None
    assert registry.get(record.run_id).state in (
        SubagentRunState.QUEUED,
        SubagentRunState.RUNNING,
    )
    results = await registry.wait([record.run_id], timeout_s=2)
    finished = results[0]
    assert finished.state is SubagentRunState.COMPLETED
    assert finished.result == "结论"
    assert finished.steps == 3


async def test_background_cancel_propagates_from_parent() -> None:
    """父 token 取消时传播到后台子代理。"""
    registry = SubagentRunRegistry()
    parent = CancelToken()
    captured: list[CancelToken] = []

    async def body(token: CancelToken) -> tuple[str, str, str, int]:
        captured.append(token)
        await asyncio.sleep(5)
        return ("child", "x", "completed", 0)

    record = registry.submit(parent_session="s", title="t", body=body, parent_cancel=parent)
    await asyncio.sleep(0)
    parent.cancel(CancelCause.USER)
    results = await registry.wait([record.run_id], timeout_s=2)
    assert results[0].state is SubagentRunState.CANCELLED
    assert captured and captured[0].cancelled


async def test_restart_recovery_marks_unknown(tmp_path: Path) -> None:
    """进程重启后未结束的运行标记 unknown，不冒充成功。"""
    path = tmp_path / "runs.jsonl"
    registry = SubagentRunRegistry(path=path)
    await asyncio.sleep(0)

    async def slow(token: CancelToken) -> tuple[str, str, str, int]:
        await asyncio.sleep(5)
        return ("child", "x", "completed", 0)

    rec = registry.submit(parent_session="s", title="t", body=slow)
    # 写入一条 running 态后模拟重启
    await asyncio.sleep(0)
    recovered = SubagentRunRegistry(path=path)
    restored = recovered.get(rec.run_id)
    assert restored is not None
    assert restored.state is SubagentRunState.UNKNOWN
    await registry.shutdown()


# ——— TASK-06：并发重叠 vs 耗时之和 ———


def test_concurrency_summary_distinguishes_overlap_from_sum() -> None:
    from universal_agent.platform.infrastructure.observability.llm_trace import (
        _concurrency_summary,
    )

    # 两个请求完全重叠 1s：耗时之和 2000ms，墙钟跨度 1000ms，重叠 1000ms，峰值 2。
    rows = [
        {"started_ts": 100.0, "duration_ms": 1000},
        {"started_ts": 100.0, "duration_ms": 1000},
    ]
    summary = _concurrency_summary(rows)
    assert summary["sum_duration_ms"] == 2000
    assert summary["wall_span_ms"] == 1000
    assert summary["overlap_ms"] == 1000
    assert summary["peak_concurrent"] == 2

    # 串行两个请求：之和 == 墙钟，重叠 0，峰值 1。
    serial = [
        {"started_ts": 100.0, "duration_ms": 1000},
        {"started_ts": 101.0, "duration_ms": 1000},
    ]
    summary2 = _concurrency_summary(serial)
    assert summary2["overlap_ms"] == 0
    assert summary2["peak_concurrent"] == 1


def test_list_requests_exposes_real_concurrency(tmp_path: Path) -> None:
    """端到端：list_requests 的 concurrency 字段必须由原始时间戳真实派生，不能恒为 0。"""
    import json

    from universal_agent.platform.infrastructure.observability.llm_trace import (
        LlmTraceConfig,
        LlmTraceStore,
    )

    root = tmp_path / "trace"
    root.mkdir()
    rows = [
        {
            "request_id": "r1",
            "session_id": "s1",
            "started_ts": 100.0,
            "duration_ms": 1000,
            "response": {"tool_calls": []},
            "tokens": {"provider": {}},
        },
        {
            "request_id": "r2",
            "session_id": "s1",
            "started_ts": 100.0,
            "duration_ms": 1000,
            "response": {"tool_calls": []},
            "tokens": {"provider": {}},
        },
    ]
    (root / "requests.jsonl").write_text(
        "\n".join(json.dumps(row) for row in rows), encoding="utf-8"
    )
    store = LlmTraceStore(LlmTraceConfig(enabled=True, root=root))
    result = store.list_requests()
    concurrency = result["concurrency"]
    assert result["total"] == 2 and len(result["items"]) == 2
    assert concurrency["requests"] == 2
    assert concurrency["sum_duration_ms"] == 2000
    assert concurrency["wall_span_ms"] == 1000
    assert concurrency["overlap_ms"] == 1000
    assert concurrency["peak_concurrent"] == 2
