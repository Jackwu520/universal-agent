"""P2-2 偏好工具：preference_list / preference_write / preference_remove。"""

from __future__ import annotations

from pathlib import Path

import pytest

from universal_agent.memory.preferences import build_preference_tools
from universal_agent.memory.store import PREFERENCE_BUDGET_CHARS, MemoryStore
from universal_agent.tool.types import ToolContext, ToolDefinition

CTX = ToolContext(session_id="s_pref", turn=0, step=0)


def _tools(tmp_path: Path) -> tuple[MemoryStore, dict[str, ToolDefinition]]:
    store = MemoryStore(tmp_path / "memory.jsonl")
    return store, {tool.name: tool for tool in build_preference_tools(store)}


@pytest.mark.asyncio
async def test_preference_write_list_update_remove(tmp_path: Path) -> None:
    store, tools = _tools(tmp_path)

    created = await tools["preference_write"].handler(
        CTX, tools["preference_write"].args_model(text="回答尽量简短")
    )
    assert created.is_error is not True
    pid = created.value["id"]
    assert created.value["updated"] is False
    assert store.all()[0].kind == "preference"

    listed = await tools["preference_list"].handler(CTX, tools["preference_list"].args_model())
    assert pid in listed.content
    assert listed.value == {"count": 1, "ids": [pid]}

    updated = await tools["preference_write"].handler(
        CTX, tools["preference_write"].args_model(text="回答尽量简短，用中文", id=pid)
    )
    assert updated.is_error is not True
    assert updated.value == {"id": pid, "updated": True}
    assert len(store.preferences()) == 1
    assert store.all()[0].text == "回答尽量简短，用中文"

    removed = await tools["preference_remove"].handler(
        CTX, tools["preference_remove"].args_model(id=pid)
    )
    assert removed.is_error is not True
    assert removed.value == {"id": pid, "removed": True}
    assert store.preferences() == []

    empty = await tools["preference_list"].handler(CTX, tools["preference_list"].args_model())
    assert empty.value == {"count": 0, "ids": []}


@pytest.mark.asyncio
async def test_preference_update_missing_id_is_error(tmp_path: Path) -> None:
    _store, tools = _tools(tmp_path)
    outcome = await tools["preference_write"].handler(
        CTX, tools["preference_write"].args_model(text="x", id="m_nope")
    )
    assert outcome.is_error is True
    assert "m_nope" in outcome.content


@pytest.mark.asyncio
async def test_preference_too_long_rejected_and_store_unchanged(tmp_path: Path) -> None:
    store, tools = _tools(tmp_path)
    outcome = await tools["preference_write"].handler(
        CTX, tools["preference_write"].args_model(text="啰" * (PREFERENCE_BUDGET_CHARS + 50))
    )
    assert outcome.is_error is True
    assert "太长" in outcome.content
    assert store.all() == []


@pytest.mark.asyncio
async def test_preference_remove_by_text_and_ambiguous(tmp_path: Path) -> None:
    store, tools = _tools(tmp_path)
    first = store.remember("先结论后展开", (), kind="preference")
    second = store.remember("先结论后展开", (), kind="preference")

    ambiguous = await tools["preference_remove"].handler(
        CTX, tools["preference_remove"].args_model(text="先结论后展开")
    )
    assert ambiguous.is_error is True
    assert first.id in ambiguous.content and second.id in ambiguous.content

    by_id = await tools["preference_remove"].handler(
        CTX, tools["preference_remove"].args_model(id=second.id)
    )
    assert by_id.is_error is not True

    by_text = await tools["preference_remove"].handler(
        CTX, tools["preference_remove"].args_model(text="先结论后展开")
    )
    assert by_text.is_error is not True
    assert by_text.value["id"] == first.id
    assert store.preferences() == []


@pytest.mark.asyncio
async def test_preference_remove_requires_id_or_text(tmp_path: Path) -> None:
    _store, tools = _tools(tmp_path)
    outcome = await tools["preference_remove"].handler(CTX, tools["preference_remove"].args_model())
    assert outcome.is_error is True


@pytest.mark.asyncio
async def test_preference_blank_text_rejected(tmp_path: Path) -> None:
    store, tools = _tools(tmp_path)
    outcome = await tools["preference_write"].handler(
        CTX, tools["preference_write"].args_model(text="   ")
    )
    assert outcome.is_error is True
    assert store.all() == []
