"""第一层工具结果治理的定向契约（少量、只覆盖新增行为）。

不变量：
1. 预算关闭时行为逐字不变（旧 spill 路径）；
2. 预算开启后，所有工具（含 spillable=False 的分页工具）与失败日志都受单条预算约束；
3. 批次预算按调用数摊到每次调用，一批结果的合计有硬上限；
4. 完整原文先落盘；落盘失败如实说明"未保存完整原文"，不无界返回；
5. 重复读取只计数，不强制去重、不替代模型明确请求的原文；
6. 治理头与 $result_governance 带处理前后字符数、外置、回查信息（追踪面板原样展示）。
"""

from __future__ import annotations

import json
from pathlib import Path

from pydantic import BaseModel

from universal_agent.agent.intelligence.contracts.types import ToolCallBlock
from universal_agent.agent.kernel.types.clock import SystemClock
from universal_agent.extensions.capabilities.contracts.types import (
    ResultPolicy,
    ToolContext,
    ToolDefinition,
    ToolOutcome,
)
from universal_agent.extensions.capabilities.tools.executor.executor import ToolExecutor
from universal_agent.extensions.capabilities.tools.executor.result_digest import (
    build_digest,
    render_header,
)
from universal_agent.extensions.capabilities.tools.executor.spill import SpillStore
from universal_agent.extensions.capabilities.tools.registry.registry import ToolRegistry
from universal_agent.security.policy.permission import DangerLevel, PermissionMode, Policy


class DumpArgs(BaseModel):
    size: int = 20_000
    path: str = "source.txt"
    limit: int = 600


def _ctx() -> ToolContext:
    return ToolContext(session_id="s_test", turn=1, step=1)


def _build(
    tmp_path: Path,
    *,
    single: int,
    batch: int = 0,
    spillable: bool = True,
    policy: ResultPolicy = ResultPolicy.TEXT,
    is_error: bool = False,
    spill_root: Path | None = None,
    tool_name: str = "dump",
) -> tuple[ToolExecutor, SpillStore]:
    async def dump(ctx: ToolContext, args: DumpArgs) -> ToolOutcome:
        text = "\n".join(f"line {i:05d} " + "x" * 40 for i in range(args.size // 50))
        return ToolOutcome(content=text, is_error=is_error, value={"rows": args.size // 50})

    registry = ToolRegistry()
    registry.register(
        ToolDefinition(
            name=tool_name,
            description="emit a lot of text",
            args_model=DumpArgs,
            handler=dump,
            danger=DangerLevel.READ,
            spillable=spillable,
            result_policy=policy,
        )
    )
    store = SpillStore(
        spill_root or (tmp_path / ".ua" / "spill"),
        workspace_root=tmp_path,
        max_inline_chars=500,
        preview_lines=5,
    )
    executor = ToolExecutor(
        registry,
        Policy(mode=PermissionMode.ALLOW),
        clock=SystemClock(),
        spill=store,
        result_budget_chars=single,
        result_batch_budget_chars=batch,
    )
    return executor, store


async def test_budget_off_keeps_old_behaviour(tmp_path: Path) -> None:
    """预算关闭时逐字走旧路径：超长成功结果落盘 + 预览，小结果不变。"""
    executor, _ = _build(tmp_path, single=0)
    run = await executor.run(ToolCallBlock(id="c1", name="dump", arguments={"size": 20_000}), _ctx())
    assert "全文已落盘" in run.outcome.content
    assert "$result_governance" not in (run.outcome.value or {})


async def test_short_result_untouched_with_budget_on(tmp_path: Path) -> None:
    """短结果一个字都不动：治理元数据不能变成每条结果的固定税。"""
    executor, _ = _build(tmp_path, single=1000)
    run = await executor.run(ToolCallBlock(id="c1", name="dump", arguments={"size": 200}), _ctx())
    assert "结果治理" not in run.outcome.content
    assert run.outcome.value == {"rows": 4}


def test_policy_metadata_not_in_model_schema(tmp_path: Path) -> None:
    """执行层策略元数据不进入模型工具 Schema，不增加一个字符的工具定义。"""
    executor, _ = _build(tmp_path, single=800, policy=ResultPolicy.LOG)
    definition = executor.registry.get("dump")
    assert definition is not None
    encoded = json.dumps(definition.schema().parameters, ensure_ascii=False)
    assert "result_policy" not in encoded
    assert "policy" not in encoded


async def test_oversized_result_bounded_and_full_text_spilled(tmp_path: Path) -> None:
    """超长结果：返回有界，完整原文落盘，治理头带前后大小与回查路径。"""
    executor, _store = _build(tmp_path, single=800)
    run = await executor.run(ToolCallBlock(id="c1", name="dump", arguments={"size": 20_000}), _ctx())

    assert len(run.outcome.content) <= 800
    assert "结果治理" in run.outcome.content
    assert "省略=" in run.outcome.content
    value = run.outcome.value
    assert isinstance(value, dict)
    gov = value["$result_governance"]
    assert isinstance(gov, dict)
    assert gov["before_chars"] == 400 * 51 + 399  # 400 行，每行 51 字，399 个换行
    assert gov["before_chars"] > gov["after_chars"]
    assert gov["spill_ok"] is True
    assert gov["spill_path"]
    # 完整原文确实落盘：行数对齐，不是治理后的片段。
    spill = value["$spill"]
    assert isinstance(spill, dict)
    path = tmp_path / str(spill["path"])
    assert path.is_file()
    assert len(path.read_text(encoding="utf-8").splitlines()) == 400


async def test_non_spillable_tool_still_bounded(tmp_path: Path) -> None:
    """spillable=False 的分页工具（read_file/shell_output 同类）也受单条预算约束。"""
    executor, _ = _build(tmp_path, single=500, spillable=False, policy=ResultPolicy.FILE)
    run = await executor.run(ToolCallBlock(id="c1", name="dump", arguments={"size": 20_000}), _ctx())

    assert len(run.outcome.content) <= 500
    value = run.outcome.value
    assert isinstance(value, dict)
    gov = value["$result_governance"]
    assert isinstance(gov, dict)
    assert gov["policy"] == "file"
    assert gov["before_chars"] > gov["after_chars"]


async def test_error_log_bounded_and_spilled(tmp_path: Path) -> None:
    """超长失败日志也治理，且明确标识错误状态；不是"跳过错误结果"。"""
    executor, _ = _build(tmp_path, single=600, policy=ResultPolicy.LOG, is_error=True)
    run = await executor.run(ToolCallBlock(id="c1", name="dump", arguments={"size": 20_000}), _ctx())

    assert run.outcome.is_error is True
    assert len(run.outcome.content) <= 600
    assert "状态=" in run.outcome.content or "code=" in run.outcome.content
    value = run.outcome.value
    assert isinstance(value, dict)
    gov = value["$result_governance"]
    assert isinstance(gov, dict)
    assert gov["spill_ok"] is True


async def test_batch_budget_per_call(tmp_path: Path) -> None:
    """批次预算按调用数摊到每次调用：一批结果的合计有硬上限。"""
    executor, _ = _build(tmp_path, single=0, batch=1200)
    calls = [
        ToolCallBlock(id=f"c{i}", name="dump", arguments={"size": 20_000}) for i in range(4)
    ]
    runs = await executor.run_batch(calls, _ctx())

    assert len(runs) == 4
    # batch=1200 / 4 = 300，每次调用的合计（头+正文）都不超过 300。
    assert all(len(run.outcome.content) <= 300 for run in runs)
    assert all("结果治理" in run.outcome.content for run in runs)


async def test_spill_failure_is_honest(tmp_path: Path) -> None:
    """落盘失败：如实说明未保存全文，不无界返回，也不虚假宣称已落盘。"""
    blocked = tmp_path / "blocked"
    blocked.write_text("not a directory", encoding="utf-8")
    executor, _ = _build(tmp_path, single=800, spill_root=blocked / "spill")
    run = await executor.run(ToolCallBlock(id="c1", name="dump", arguments={"size": 20_000}), _ctx())

    assert len(run.outcome.content) <= 800
    assert "未保存完整原文" in run.outcome.content
    assert "全文已落盘" not in run.outcome.content
    value = run.outcome.value
    assert isinstance(value, dict)
    gov = value["$result_governance"]
    assert isinstance(gov, dict)
    assert gov["spill_ok"] is False
    assert gov["note"]


async def test_repeat_read_is_counted_not_deduplicated(tmp_path: Path) -> None:
    """重复读取只计数：第二次仍返回治理后的真实结果，不用"已读过"替代原文。"""
    executor, _ = _build(tmp_path, single=800, tool_name="read_file")
    call = ToolCallBlock(id="c1", name="read_file", arguments={"size": 20_000})
    first = await executor.run(call, _ctx())
    second = await executor.run(call, _ctx())

    first_value = first.outcome.value
    second_value = second.outcome.value
    assert isinstance(first_value, dict) and isinstance(second_value, dict)
    assert first_value["$result_governance"]["repeat_count"] == 1  # type: ignore[index]
    assert second_value["$result_governance"]["repeat_count"] == 2  # type: ignore[index]
    # 第二次仍返回真实正文，不是"已读过"占位符。
    assert "结果治理" in second.outcome.content
    assert "line 00000" in second.outcome.content or "line 003" in second.outcome.content


async def test_spill_path_not_respilled(tmp_path: Path) -> None:
    """读 spill 文件的结果不再二次落盘：避免"读文件→落盘→再读"嵌套链。"""
    executor, store = _build(tmp_path, single=300)
    first = await executor.run(ToolCallBlock(id="c1", name="dump", arguments={"size": 20_000}), _ctx())
    value = first.outcome.value
    assert isinstance(value, dict)
    spill_path = str(value["$spill"]["path"])  # type: ignore[index]

    assert store.is_spill_path(spill_path) is True
    assert store.is_spill_path("some/normal/file.txt") is False


async def test_read_file_keeps_original_path_for_recall(tmp_path: Path) -> None:
    """read_file 的原文定位指向源路径而非复制文件，重启后仍可按路径回查。"""
    executor, _ = _build(tmp_path, single=800, tool_name="read_file", policy=ResultPolicy.FILE)
    run = await executor.run(
        ToolCallBlock(
            id="c1",
            name="read_file",
            arguments={"path": "src/sample.txt", "offset": 1, "limit": 600, "size": 20_000},
        ),
        _ctx(),
    )
    value = run.outcome.value
    assert isinstance(value, dict)
    spill = value["$spill"]
    assert isinstance(spill, dict)
    assert spill["path"] == "src/sample.txt"
    assert spill["existing"] is True
    assert "src/sample.txt" in value["$result_governance"]["recall"]


def test_digest_header_cap_never_eats_body() -> None:
    """治理头有上限且永不把正文挤没：小预算下依然能看到一段正文。"""
    digest = build_digest(
        "ERROR boot failed\n" + "x" * 5_000,
        policy=ResultPolicy.LOG,
        budget_chars=60,
        tool="shell",
        arguments={},
        value={"exit_code": 1},
        is_error=True,
        code=None,
    )
    header = render_header(
        digest, spill_path=".ua/spill/a.txt", spill_ok=True, repeat_count=1, budget_chars=100
    )
    assert len(header.rstrip("\n")) <= 40  # 100 * 0.4，换行在封顶后追加
    assert "ERROR boot failed" in digest.body
    assert len(digest.body) <= 60
