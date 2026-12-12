"""记忆三工具端到端：write → search 拿 id → update → forget。

写在集成桶而不是 `tests/e2e/test_product.py`：那边守的是"Runtime 装配后工具真的被调起来"，
一个用例就够；这里要的是**工具之间的接力**——search 给的 id 必须能被 update/forget 吃进去，
而这条链条只有把四个 handler 串起来才看得见。
"""

from __future__ import annotations

import re
from pathlib import Path

from universal_agent.agent.context.memory.providers.store import (
    MemorySource,
    MemoryStore,
    build_memory_tools,
)
from universal_agent.extensions.capabilities.contracts.types import (
    ToolContext,
    ToolDefinition,
    ToolOutcome,
)
from universal_agent.security.policy.permission import DangerLevel

_CTX = ToolContext(session_id="s_test", turn=0, step=0)


def _tools(tmp_path: Path) -> dict[str, ToolDefinition]:
    return {tool.name: tool for tool in build_memory_tools(MemoryStore(tmp_path / "memory.jsonl"))}


async def _call(tool: ToolDefinition, **kwargs: object) -> ToolOutcome:
    return await tool.handler(_CTX, tool.args_model(**kwargs))


async def test_t9_search_output_carries_ids(tmp_path: Path) -> None:
    """T9：模型看得见 id，才指得出要改哪一条。`value["ids"]` 给 UI/后续步骤用。"""
    tools = _tools(tmp_path)
    await _call(tools["memory_write"], text="部署用 uvicorn 起在 8000 端口", tags="deploy")
    await _call(tools["memory_write"], text="部署用 docker 打包", tags="deploy")

    outcome = await _call(tools["memory_search"], query="部署")

    ids = outcome.value["ids"]  # type: ignore[index]
    assert outcome.value["count"] == 2  # type: ignore[index]
    assert len(ids) == 2
    for memory_id in ids:
        assert f"[{memory_id}]" in outcome.content
        assert f"[{memory_id}] (" in outcome.content
    assert "8000 端口" in outcome.content


async def test_t9b_search_ids_respect_limit(tmp_path: Path) -> None:
    """`limit` 之外不许漏 id：多给的 id 会让模型去改一条它没看到的记忆。"""
    tools = _tools(tmp_path)
    for index in range(3):
        await _call(tools["memory_write"], text=f"部署方式 {index}")

    outcome = await _call(tools["memory_search"], query="部署", limit=1)

    assert outcome.value["count"] == 1  # type: ignore[index]
    assert len(outcome.value["ids"]) == 1  # type: ignore[index]
    assert outcome.content.count("\n") == 0


async def test_t11_write_search_update_forget_roundtrip(tmp_path: Path) -> None:
    """T11：一条记忆的完整生命周期。id 只能从 search 的文本里来——模型看到的就是那段文本，
    它能复制粘贴 id 才说明这条链真的通（`value["ids"]` 是给 UI 的，模型读不到）。"""
    tools = _tools(tmp_path)

    written = await _call(tools["memory_write"], text="部署用 uvicorn 起在 8000 端口", tags="deploy")
    written_id = written.value["id"]  # type: ignore[index]

    found = await _call(tools["memory_search"], query="部署")
    matched = re.search(r"\[(m_[0-9a-f]{8})\]", found.content)
    assert matched is not None, found.content
    memory_id = matched.group(1)
    assert memory_id == written_id
    assert memory_id in found.value["ids"]  # type: ignore[operator]

    updated = await _call(tools["memory_update"], id=memory_id, text="部署用 uvicorn 起在 8080 端口")
    assert not updated.is_error
    assert updated.content == f"updated {memory_id}"

    after_update = await _call(tools["memory_search"], query="部署")
    assert "8080" in after_update.content
    assert "8000" not in after_update.content
    assert after_update.value["ids"] == [memory_id]  # type: ignore[index]

    forgotten = await _call(tools["memory_forget"], id=memory_id)
    assert not forgotten.is_error
    assert forgotten.content == f"forgot {memory_id}"
    assert forgotten.value == {"id": memory_id}

    after_forget = await _call(tools["memory_search"], query="部署")
    assert after_forget.content == "(no matching memory)"
    assert after_forget.value is None


async def test_t11b_update_can_change_only_tags(tmp_path: Path) -> None:
    tools = _tools(tmp_path)
    memory_id = (await _call(tools["memory_write"], text="部署用 uvicorn", tags="deploy")).value[
        "id"
    ]  # type: ignore[index]

    await _call(tools["memory_update"], id=memory_id, tags="deploy,ops")

    outcome = await _call(tools["memory_search"], query="ops")
    assert outcome.value["ids"] == [memory_id]  # type: ignore[index]
    assert "部署用 uvicorn" in outcome.content


async def test_t11c_forget_twice_second_is_failure(tmp_path: Path) -> None:
    tools = _tools(tmp_path)
    written = await _call(tools["memory_write"], text="部署用 uvicorn")
    memory_id = written.value["id"]  # type: ignore[index]
    await _call(tools["memory_forget"], id=memory_id)
    again = await _call(tools["memory_forget"], id=memory_id)

    assert again.is_error
    assert again.content == f"memory not found: {memory_id}"
    assert again.value == {"ok": False}


async def test_t12_contribute_skips_forgotten_memory(tmp_path: Path) -> None:
    """T12：遗忘必须在**注入侧**生效——否则文件干净了，错误事实仍旧每轮进 prompt。"""
    store = MemoryStore(tmp_path / "memory.jsonl")
    source = MemorySource(store)
    kept = store.remember("部署用 docker 打包", tags=("deploy",))
    dropped = store.remember("部署用 uvicorn 起在 8000 端口", tags=("deploy",))

    source.observe("部署端口")
    before = source.contribute()
    assert before is not None
    assert "8000" in before.body

    store.forget(dropped.id)
    after = source.contribute()
    assert after is not None
    assert "8000" not in after.body
    assert "docker" in after.body
    assert kept.id not in after.body  # 注入格式里不许出现 id：只浪费 token。

    # 进程重启后同样不能回来：注入过滤必须建立在 `_load` 的折叠之上。
    restarted = MemorySource(MemoryStore(store.path))
    restarted.observe("部署端口")
    reloaded = restarted.contribute()
    assert reloaded is not None
    assert "8000" not in reloaded.body
    assert "docker" in reloaded.body


async def test_t12b_contribute_is_none_when_everything_forgotten(tmp_path: Path) -> None:
    store = MemoryStore(tmp_path / "memory.jsonl")
    source = MemorySource(store)
    record = store.remember("部署用 uvicorn 起在 8000 端口")
    source.observe("部署端口")
    assert source.contribute() is not None

    store.forget(record.id)

    assert source.contribute() is None


async def test_tools_are_all_registered_with_expected_danger(tmp_path: Path) -> None:
    """装配的兜底：工具集由 `build_memory_tools` 返回，新工具必须真的在列表里。"""
    tools = _tools(tmp_path)

    assert set(tools) == {"memory_write", "memory_search", "memory_update", "memory_forget"}
    assert tools["memory_write"].danger is DangerLevel.WRITE
    assert tools["memory_update"].danger is DangerLevel.WRITE
    assert tools["memory_forget"].danger is DangerLevel.WRITE
    assert tools["memory_search"].danger is DangerLevel.READ
