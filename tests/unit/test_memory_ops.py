"""记忆操作日志的折叠语义：改、删、向后兼容、坏行、保序。

这一桶测的是 `MemoryStore` 自己的不变量，不经过工具层：
工具层把失败翻译成 `ToolOutcome` 是一层翻译，翻译对不对由集成用例守，
这里要保证的是"被翻译的那件事"本身正确。
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

from universal_agent.agent.context.memory.providers.store import (
    MemoryOp,
    MemoryRecord,
    MemoryStore,
    build_memory_tools,
)
from universal_agent.extensions.capabilities.contracts.types import ToolContext
from universal_agent.security.policy.permission import DangerLevel

_LEGACY_LINE = (
    '{"id": "m_legacy", "text": "部署用 uvicorn", "tags": ["deploy"], '
    '"created": "2026-01-02T03:04:05Z"}'
)


def _lines(path: Path) -> list[str]:
    return [line for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def test_t1_legacy_line_without_op_loads_as_put(tmp_path: Path) -> None:
    """T1：`MemoryOp` 之前的行没有 `op` 字段，必须原样当作 put 读进来。"""
    path = tmp_path / "memory.jsonl"
    path.write_text(_LEGACY_LINE + "\n", encoding="utf-8")

    store = MemoryStore(path)

    records = store.all()
    assert [record.id for record in records] == ["m_legacy"]
    assert records[0].text == "部署用 uvicorn"
    assert records[0].tags == ("deploy",)
    assert records[0].created == datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)


def test_t2_forget_hides_record_from_all_and_search(tmp_path: Path) -> None:
    """T2：forget 之后，`all()` 与 `search()` 都看不到它——注入侧靠的正是这两条。"""
    path = tmp_path / "memory.jsonl"
    store = MemoryStore(path)
    kept = store.remember("部署用 docker 打包", tags=("deploy",))
    dropped = store.remember("部署用 uvicorn 起在 8000 端口", tags=("deploy",))

    store.forget(dropped.id)

    assert [record.id for record in store.all()] == [kept.id]
    assert store.search("uvicorn") == []
    assert [record.id for record in store.search("部署")] == [kept.id]

    # 关键在**重启后**：遗忘只在内存里生效是不够的，下个会话 `_load` 必须回放出墓碑。
    reloaded = MemoryStore(path)
    assert [record.id for record in reloaded.all()] == [kept.id]
    assert reloaded.search("uvicorn") == []


def test_t3_update_keeps_id_and_created_but_changes_text(tmp_path: Path) -> None:
    """T3：改的是内容，不是身份，也不是"何时记下的"。"""
    path = tmp_path / "memory.jsonl"
    store = MemoryStore(path)
    original = store.remember("部署用 uvicorn", tags=("deploy",))

    updated = store.update(original.id, text="部署用 uvicorn:8000")

    assert updated.id == original.id
    assert updated.created == original.created
    assert updated.text == "部署用 uvicorn:8000"
    assert updated.tags == ("deploy",)
    # 落盘行若把 created 写成"此刻"，重新加载出来的 created 就会漂——这正是要防的。
    assert MemoryStore(path).all()[0].created == original.created


def test_t4_update_missing_id_raises_and_creates_nothing(tmp_path: Path) -> None:
    """T4：id 不存在就抛，不许顺手新建——"改错一条"不能变成"多出一条"。"""
    path = tmp_path / "memory.jsonl"
    store = MemoryStore(path)
    store.remember("部署用 uvicorn")
    before = len(_lines(path))

    with pytest.raises(KeyError):
        store.update("m_nope", text="随便什么")

    assert len(store.all()) == 1
    assert len(_lines(path)) == before


def test_t4b_update_without_fields_raises_value_error(tmp_path: Path) -> None:
    store = MemoryStore(tmp_path / "memory.jsonl")
    record = store.remember("部署用 uvicorn")

    with pytest.raises(ValueError, match="nothing to update"):
        store.update(record.id)


def test_t5_forget_missing_id_raises_and_writes_no_tombstone(tmp_path: Path) -> None:
    """T5：对不存在的 id forget 不该留下墓碑——墓碑是"曾经存在过"的证据。"""
    path = tmp_path / "memory.jsonl"
    store = MemoryStore(path)
    store.remember("部署用 uvicorn")
    before = len(_lines(path))

    with pytest.raises(KeyError):
        store.forget("m_nope")

    assert len(_lines(path)) == before
    assert not any('"forget"' in line for line in _lines(path))


def test_t6_broken_line_is_skipped_without_losing_others(tmp_path: Path) -> None:
    """T6：坏行只损失自己。记忆是辅助信息，一条烂行不该让整个 store 起不来。"""
    path = tmp_path / "memory.jsonl"
    path.write_text(
        _LEGACY_LINE
        + "\n{oops\n"
        + '{"id": "m_second", "text": "用 docker 打包", "created": "2026-01-03T00:00:00Z"}\n',
        encoding="utf-8",
    )

    store = MemoryStore(path)

    assert [record.id for record in store.all()] == ["m_legacy", "m_second"]


def test_t7_order_is_first_appearance_and_recent_stays_reversed(tmp_path: Path) -> None:
    """T7：`recent()` 依赖文件里的出现顺序；折叠与 update 都不能改动这个顺序。"""
    path = tmp_path / "memory.jsonl"
    store = MemoryStore(path)
    first = store.remember("第一条")
    second = store.remember("第二条")
    third = store.remember("第三条")

    assert [record.id for record in store.recent(2)] == [third.id, second.id]

    store.update(first.id, text="第一条改过")
    assert [record.id for record in store.all()] == [first.id, second.id, third.id]
    assert MemoryStore(path).all()[0].id == first.id


def test_t8_forget_appends_tombstone_and_keeps_original_text(tmp_path: Path) -> None:
    """T8：墓碑留在文件里，原文也留在文件里——这正是 forget 不升 DESTRUCTIVE 的依据。"""
    path = tmp_path / "memory.jsonl"
    store = MemoryStore(path)
    record = store.remember("部署用 uvicorn 起在 8000 端口")
    before = len(_lines(path))

    store.forget(record.id)

    after = _lines(path)
    assert len(after) == before + 1
    assert MemoryOp.model_validate_json(after[-1]).op == "forget"
    assert any("部署用 uvicorn 起在 8000 端口" in line for line in after)


def test_t8b_forget_twice_second_call_raises(tmp_path: Path) -> None:
    store = MemoryStore(tmp_path / "memory.jsonl")
    record = store.remember("部署用 uvicorn")

    store.forget(record.id)
    with pytest.raises(KeyError):
        store.forget(record.id)


def test_t10_new_tools_are_write_danger_not_read(tmp_path: Path) -> None:
    """T10：改与删都必须显式定档。漏了 danger 就是默认 READ，等于不审批就能删记忆。"""
    tools = {tool.name: tool for tool in build_memory_tools(MemoryStore(tmp_path / "memory.jsonl"))}

    assert tools["memory_update"].danger is DangerLevel.WRITE
    assert tools["memory_forget"].danger is DangerLevel.WRITE


def test_memory_op_defaults_allow_tombstone_rows() -> None:
    """墓碑行只带 op/id/created，其余字段靠默认值——否则 forget 行写不出来。"""
    op = MemoryOp(op="forget", id="m_x", created=datetime.now(UTC))

    assert op.text == ""
    assert op.tags == ()
    assert MemoryOp(id="m_y", created=datetime.now(UTC)).op == "put"


def test_memory_record_shape_unchanged(tmp_path: Path) -> None:
    """`MemoryOp` 不污染 `MemoryRecord`：调用方看到的仍是四字段的记录。"""
    record = MemoryStore(tmp_path / "memory.jsonl").remember("部署用 uvicorn", tags=("deploy",))

    assert set(MemoryRecord.model_fields) == {"id", "text", "tags", "created"}
    assert isinstance(record, MemoryRecord)


def test_tools_share_the_store_instance(tmp_path: Path) -> None:
    """工具集是 `build_memory_tools(store)` 的闭包：装配侧不需要知道新工具存在。"""
    store = MemoryStore(tmp_path / "memory.jsonl")
    tools = {tool.name: tool for tool in build_memory_tools(store)}

    assert set(tools) == {"memory_write", "memory_search", "memory_update", "memory_forget"}
    assert tools["memory_forget"].handler.__closure__ is not None


async def test_update_tool_reports_failure_instead_of_raising(tmp_path: Path) -> None:
    """失败必须转成 `ToolOutcome`：抛穿工具边界会让整个 turn 挂掉。"""
    store = MemoryStore(tmp_path / "memory.jsonl")
    tools = {tool.name: tool for tool in build_memory_tools(store)}
    ctx = ToolContext(session_id="s_test", turn=0, step=0)

    missing = await tools["memory_update"].handler(
        ctx, tools["memory_update"].args_model(id="m_nope", text="x")
    )
    assert missing.is_error
    assert missing.content == "memory not found: m_nope"
    assert missing.value == {"ok": False}

    record = store.remember("部署用 uvicorn")
    nothing = await tools["memory_update"].handler(
        ctx, tools["memory_update"].args_model(id=record.id)
    )
    assert nothing.is_error
    assert nothing.content == "nothing to update"
    assert nothing.value == {"ok": False}

    assert store.all()[0].text == "部署用 uvicorn"


async def test_forget_tool_reports_failure_instead_of_raising(tmp_path: Path) -> None:
    store = MemoryStore(tmp_path / "memory.jsonl")
    tools = {tool.name: tool for tool in build_memory_tools(store)}
    ctx = ToolContext(session_id="s_test", turn=0, step=0)

    outcome = await tools["memory_forget"].handler(ctx, tools["memory_forget"].args_model(id="m_x"))

    assert outcome.is_error
    assert outcome.content == "memory not found: m_x"
    assert outcome.value == {"ok": False}
