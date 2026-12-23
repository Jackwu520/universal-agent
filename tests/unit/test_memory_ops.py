"""记忆操作日志的折叠语义：改、删、向后兼容、坏行、保序。

这一桶测的是 `MemoryStore` 自己的不变量，不经过工具层：
工具层把失败翻译成 `ToolOutcome` 是一层翻译，翻译对不对由集成用例守，
这里要保证的是"被翻译的那件事"本身正确。
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from universal_agent.memory import store as store_module
from universal_agent.memory.scope import (
    MemoryScope,
    normalize_scope,
)
from universal_agent.memory.store import (
    MEMORY_KINDS,
    PREFERENCE_BUDGET_CHARS,
    PREFERENCE_LIMIT,
    AppliesTo,
    Evidence,
    ExperienceMeta,
    MemoryForbidden,
    MemoryInactive,
    MemoryNotFound,
    MemoryOp,
    MemoryRecord,
    MemoryScopeMismatch,
    MemoryStore,
    Origin,
    build_memory_tools,
    norm_list,
    preference_line,
)
from universal_agent.security.permission import DangerLevel
from universal_agent.tool.types import ToolContext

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


def test_t1b_legacy_line_without_kind_loads_as_fact(tmp_path: Path) -> None:
    """T1b：`kind` 之前写下的行没有这个字段，必须当作 fact 读——不能反推成规则。

    反推的诱惑是"用户写的都算规矩"，但那是猜测：旧数据里绝大多数是事实笔记。
    猜错的代价是每条旧记忆都被无条件注入，直接把预算吃满。
    """
    path = tmp_path / "memory.jsonl"
    path.write_text(_LEGACY_LINE + "\n", encoding="utf-8")

    store = MemoryStore(path)

    assert store.all()[0].kind == "fact"
    assert store.rules() == []


def test_t1c_rule_kind_survives_reload(tmp_path: Path) -> None:
    """规则的类别是落盘的，不是进程内的标记：重启后仍必须按规则处理。"""
    path = tmp_path / "memory.jsonl"
    MemoryStore(path).remember("别动 D 盘那个备份文件夹", kind="rule")

    reloaded = MemoryStore(path)

    assert [record.text for record in reloaded.rules()] == ["别动 D 盘那个备份文件夹"]
    assert reloaded.all()[0].kind == "rule"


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


def test_t3b_update_rule_keeps_kind_unless_told_otherwise(tmp_path: Path) -> None:
    """改规则的内容不该顺手把它降级成事实：类别是独立的维度，不是文本的副产物。"""
    path = tmp_path / "memory.jsonl"
    store = MemoryStore(path)
    rule = store.remember("别动 D 盘备份", kind="rule")

    updated = store.update(rule.id, text="别动 D 盘的备份文件夹，那是我手动同步的")
    assert updated.kind == "rule"
    assert [record.id for record in store.rules()] == [rule.id]

    # 显式改类别也要能改回去，否则"记错了类别"就没有补救路径。
    demoted = store.update(rule.id, kind="fact")
    assert demoted.kind == "fact"
    assert store.rules() == []
    assert MemoryStore(path).all()[0].kind == "fact"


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
    """`MemoryOp` 不污染 `MemoryRecord`：调用方看到的是记录，不是操作日志。

    `kind` 进入形状是**有意的决定**：规则必须能和事实分开注入，而这件事只有记录
    自己知道。阶段 1 又加了 `scope` / `source` / `supersedes` 三个，同样是记账需要
    而不是顺手塞的：作用域决定可见性，替代关系决定谁退役。仍然保留这条形状断言，
    是为了让下一次想往里塞字段的人先看到这里——每多一个字段，`_load` 的折叠就要
    多解释一条历史。
    """
    record = MemoryStore(tmp_path / "memory.jsonl").remember("部署用 uvicorn", tags=("deploy",))

    assert set(MemoryRecord.model_fields) == {
        "id",
        "text",
        "tags",
        "created",
        "kind",
        "scope",
        "source",
        "supersedes",
        "experience",
    }
    assert record.kind == "fact"
    assert record.scope == "workspace"
    assert record.source == "agent"
    assert record.supersedes is None
    assert record.experience is None
    assert isinstance(record, MemoryRecord)


def test_tools_share_the_store_instance(tmp_path: Path) -> None:
    """工具集是 `build_memory_tools(store)` 的闭包：装配侧不需要知道新工具存在。

    经历工具也在这个工厂里，理由正是这一条——`_rebind_memory()` 换 store 时调的是
    `build_memory_tools(...)`，把它拆成第二个工厂就会漏掉一处重注册，而漏掉的表现是
    "切了工作区，经历还写在旧项目里"。
    """
    store = MemoryStore(tmp_path / "memory.jsonl")
    tools = {tool.name: tool for tool in build_memory_tools(store)}

    assert set(tools) == {
        "memory_write",
        "memory_search",
        "memory_update",
        "memory_forget",
        "experience_write",
        "experience_search",
        "experience_list",
        "experience_confirm",
        "experience_reject",
        "experience_update",
        "experience_forget",
    }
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


# ————————————————————— 回放与退役（supersedes / tombstone）—————————————————————


def _stamp() -> datetime:
    return datetime(2026, 5, 1, tzinfo=UTC)


def _line(**overrides: object) -> str:
    payload: dict[str, object] = {"id": "m_x", "text": "内容", "created": _stamp().isoformat()}
    payload.update(overrides)
    return MemoryOp.model_validate(payload).model_dump_json()


def _write_lines(path: Path, *lines: str) -> None:
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def test_supersede_replaces_old_record(tmp_path: Path) -> None:
    """替代是"换掉"不是"新增"：旧的那条必须从活动集合里消失。"""
    store = MemoryStore(tmp_path / "memory.jsonl")
    old = store.remember("部署用 uvicorn 起在 8000 端口")

    new = store.remember("部署改成 gunicorn + nginx", supersedes=old.id)

    assert [record.id for record in store.all()] == [new.id]
    assert new.supersedes == old.id
    assert store.retired() == {old.id}
    assert store.search("uvicorn") == []


def test_supersede_survives_reload(tmp_path: Path) -> None:
    """回放要能还原出同一个结论，否则"当前进程看不见、重启后看见"是最恶劣的分歧。"""
    path = tmp_path / "memory.jsonl"
    store = MemoryStore(path)
    old = store.remember("部署用 uvicorn 起在 8000 端口")
    new = store.remember("部署改成 gunicorn + nginx", supersedes=old.id)

    reloaded = MemoryStore(path)

    assert [record.id for record in reloaded.all()] == [new.id]
    assert reloaded.retired() == {old.id}
    assert reloaded.all()[0].supersedes == old.id


def test_replaced_record_cannot_be_updated(tmp_path: Path) -> None:
    """被替代之后再 update 旧 id：拒绝，且不留任何痕迹。

    这是"复活"最现实的入口——模型手里可能还拿着上一轮看到的 id。
    """
    path = tmp_path / "memory.jsonl"
    store = MemoryStore(path)
    old = store.remember("部署用 uvicorn 起在 8000 端口")
    new = store.remember("部署改成 gunicorn + nginx", supersedes=old.id)
    before = len(_lines(path))

    with pytest.raises(MemoryInactive):
        store.update(old.id, text="还是 uvicorn 好")

    assert [record.id for record in store.all()] == [new.id]
    assert len(_lines(path)) == before, "被拒绝的改动不许落盘"


def test_replaced_record_cannot_be_updated_after_reload(tmp_path: Path) -> None:
    """重启后同样拒绝：退役状态是回放出来的，不是进程内的一次性标记。"""
    path = tmp_path / "memory.jsonl"
    store = MemoryStore(path)
    old = store.remember("部署用 uvicorn 起在 8000 端口")
    store.remember("部署改成 gunicorn + nginx", supersedes=old.id)

    with pytest.raises(MemoryInactive):
        MemoryStore(path).update(old.id, text="复活一下")


def test_inactive_is_a_key_error(tmp_path: Path) -> None:
    """契约：`MemoryInactive` 必须仍是 `KeyError`。

    既有调用方（以及工具层的 `except KeyError`）都按"找不到"处理它；如果它退化成
    另一个异常族，那些地方会从"返回失败"变成"抛穿工具边界"。
    """
    store = MemoryStore(tmp_path / "memory.jsonl")
    record = store.remember("部署用 uvicorn")
    store.forget(record.id)

    assert issubclass(MemoryInactive, KeyError)
    assert issubclass(MemoryNotFound, KeyError)
    with pytest.raises(KeyError):
        store.forget(record.id)


def test_orphan_update_after_tombstone_is_ignored(tmp_path: Path) -> None:
    """手写的 `put / forget / update`：最后那行孤儿 update 不许复活记录。

    这一行在现实里来自"顺序错乱的旧日志"或"写到一半的会话"。回放层拒绝它，
    比指望每个写入路径都不出错可靠——文件是唯一事实，事实必须单调。
    """
    path = tmp_path / "memory.jsonl"
    _write_lines(
        path,
        _line(op="put", id="m_a", text="旧的部署方式"),
        _line(op="forget", id="m_a", text=""),
        _line(op="update", id="m_a", text="复活的部署方式"),
    )

    store = MemoryStore(path)

    assert store.all() == []
    assert store.retired() == {"m_a"}
    assert store.search("复活") == []


def test_orphan_update_after_supersede_is_ignored(tmp_path: Path) -> None:
    """被 supersedes 之后同样不许被一行迟到的 update 捞回来。"""
    path = tmp_path / "memory.jsonl"
    _write_lines(
        path,
        _line(op="put", id="m_a", text="旧部署"),
        _line(op="put", id="m_b", text="新部署", supersedes="m_a"),
        _line(op="update", id="m_a", text="又改回旧部署"),
    )

    store = MemoryStore(path)

    assert [record.id for record in store.all()] == ["m_b"]
    assert store.retired() == {"m_a"}


def test_supersede_chain_retires_only_direct_target(tmp_path: Path) -> None:
    """链式替代：只退役直接目标，不做级联推导。A←B←C 之后只剩 C。"""
    path = tmp_path / "memory.jsonl"
    store = MemoryStore(path)
    a = store.remember("部署用 uvicorn")
    b = store.remember("部署改成 gunicorn", supersedes=a.id)
    c = store.remember("部署改成 docker compose", supersedes=b.id)

    assert [record.id for record in store.all()] == [c.id]
    assert store.retired() == {a.id, b.id}
    assert MemoryStore(path).retired() == {a.id, b.id}


def test_forget_after_supersede_does_not_revive_target(tmp_path: Path) -> None:
    """替代是单向的：把新的删掉，旧的也不会回来（本阶段明确不做"撤销替代"）。"""
    path = tmp_path / "memory.jsonl"
    store = MemoryStore(path)
    old = store.remember("部署用 uvicorn")
    new = store.remember("部署改成 gunicorn", supersedes=old.id)

    store.forget(new.id)

    assert store.all() == []
    assert store.retired() == {old.id, new.id}
    with pytest.raises(MemoryInactive):
        store.update(old.id, text="回来吧")

    reloaded = MemoryStore(path)
    assert reloaded.all() == []
    assert reloaded.retired() == {old.id, new.id}


def test_supersede_does_not_reorder_existing_records(tmp_path: Path) -> None:
    """替代在末尾追加，不动其他记录的位置——`recent()` 依赖首次出现序。"""
    store = MemoryStore(tmp_path / "memory.jsonl")
    first = store.remember("第一条")
    second = store.remember("第二条")
    third = store.remember("第三条")

    replacement = store.remember("第二条的替代", supersedes=second.id)

    assert [record.id for record in store.all()] == [first.id, third.id, replacement.id]
    assert store.recent(1) == [replacement]


# ————————————————————————— scope 权限 —————————————————————————


def test_update_out_of_scope_device_is_forbidden(tmp_path: Path) -> None:
    """别的设备写下的记录：知道 id 也改不了。"""
    path = tmp_path / "memory.jsonl"
    store = MemoryStore(path)
    foreign = store.remember("另一台机器的部署方式", scope="device:other")
    before = len(_lines(path))

    with pytest.raises(MemoryForbidden):
        store.update(foreign.id, text="改掉", scopes=MemoryScope().visible)

    assert store.all()[0].text == "另一台机器的部署方式"
    assert len(_lines(path)) == before


def test_forget_out_of_scope_profile_is_forbidden(tmp_path: Path) -> None:
    """别的 profile 的记录：删不掉，也不许留下墓碑（墓碑是"我删了它"的证据）。"""
    path = tmp_path / "memory.jsonl"
    store = MemoryStore(path)
    foreign = store.remember("别的 profile 的规矩", kind="rule", scope="profile:research")

    with pytest.raises(MemoryForbidden):
        store.forget(foreign.id, scopes=MemoryScope().visible)

    assert [record.id for record in store.rules()] == [foreign.id]
    assert not any('"forget"' in line for line in _lines(path))


def test_forbidden_is_not_a_key_error() -> None:
    """越权不能被 `except KeyError` 吞成"不存在"——那会把 bug 伪装成正常返回。"""
    assert not issubclass(MemoryForbidden, KeyError)


def test_read_paths_respect_scope(tmp_path: Path) -> None:
    store = MemoryStore(tmp_path / "memory.jsonl")
    store.remember("全局事实", scope="global")
    store.remember("工作区事实", scope="workspace")
    store.remember("别的设备事实", scope="device:other")
    store.remember("别的 profile 规矩", kind="rule", scope="profile:research")

    scope = MemoryScope()
    assert {record.text for record in store.recent(10, scopes=scope.visible)} == {
        "全局事实",
        "工作区事实",
    }
    assert [record.text for record in store.rules(scopes=scope.visible)] == []
    assert [record.text for record in store.search("事实", scopes=scope.visible)] != []
    assert "别的设备事实" not in {
        record.text for record in store.search("事实", scopes=scope.visible)
    }


def test_visible_follows_profile_changes(tmp_path: Path) -> None:
    """`visible` 必须每次现算：同一个 scope 对象换 profile 之后，可见集合立刻变。

    缓存过的快照会让"这一轮换了身份，下一轮还在用旧身份的记忆"静默发生。
    """
    store = MemoryStore(tmp_path / "memory.jsonl")
    store.remember("default 身份的事", scope="profile:default")
    store.remember("research 身份的事", scope="profile:research")
    scope = MemoryScope(profile="default")

    assert {record.text for record in store.recent(10, scopes=scope.visible)} == {
        "default 身份的事"
    }

    scope.profile = "research"

    assert {record.text for record in store.recent(10, scopes=scope.visible)} == {
        "research 身份的事"
    }


def test_supersede_target_out_of_scope_is_rejected(tmp_path: Path) -> None:
    """拿一个域外 id 当替代目标：拒绝，并且**先于落盘**拒绝。"""
    path = tmp_path / "memory.jsonl"
    store = MemoryStore(path)
    foreign = store.remember("别的设备的事实", scope="device:other")
    before = len(_lines(path))

    with pytest.raises(MemoryForbidden):
        store.remember("试图顶掉它", supersedes=foreign.id, scopes=MemoryScope().visible)

    assert len(_lines(path)) == before, "越权的 put 行不许进日志"
    assert [record.id for record in store.all()] == [foreign.id]


def test_supersede_across_scope_is_rejected(tmp_path: Path) -> None:
    """目标可见但 scope 不同（global vs workspace）：第一版只允许同 scope 替代。"""
    path = tmp_path / "memory.jsonl"
    store = MemoryStore(path)
    shared = store.remember("全局的部署方式", scope="global")
    before = len(_lines(path))

    with pytest.raises(MemoryScopeMismatch):
        store.remember("工作区的部署方式", supersedes=shared.id, scopes=MemoryScope().visible)

    assert len(_lines(path)) == before
    assert [record.id for record in store.all()] == [shared.id]


def test_supersede_within_same_scope_is_allowed(tmp_path: Path) -> None:
    """同 scope 是允许的——否则上面那条就变成了"替代功能不可用"。"""
    store = MemoryStore(tmp_path / "memory.jsonl")
    shared = store.remember("全局的部署方式", scope="global")

    new = store.remember(
        "全局的部署方式改成 docker",
        scope="global",
        supersedes=shared.id,
        scopes=MemoryScope().visible,
    )

    assert [record.id for record in store.all()] == [new.id]


def test_normalize_scope_accepts_known_forms() -> None:
    assert normalize_scope("global") == "global"
    assert normalize_scope(" workspace ") == "workspace"
    assert normalize_scope("device:laptop") == "device:laptop"
    assert normalize_scope("profile:home_only") == "profile:home_only"


def test_normalize_scope_rejects_unknown_forms() -> None:
    for bad in ("", "workspaces", "device:", "profile:  ", "team:core"):
        with pytest.raises(ValueError):
            normalize_scope(bad)


# ————————————————————— 内存 / 磁盘一致性 —————————————————————


def test_remember_leaves_memory_unchanged_when_append_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """先落盘、再改内存：写失败时内存必须一点没变。

    反过来的顺序会让"这次记下了"变成一句谎话——而下次启动会诚实地告诉模型它没记下。
    """
    path = tmp_path / "memory.jsonl"
    store = MemoryStore(path)
    store.remember("第一条")
    before_lines = len(_lines(path))

    def _boom(self: MemoryStore, op: MemoryOp) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(MemoryStore, "_append", _boom)
    with pytest.raises(OSError):
        store.remember("第二条")

    assert [record.text for record in store.all()] == ["第一条"]
    assert len(_lines(path)) == before_lines


def test_update_and_forget_leave_memory_unchanged_when_append_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "memory.jsonl"
    store = MemoryStore(path)
    record = store.remember("部署用 uvicorn")
    before_lines = len(_lines(path))

    def _boom(self: MemoryStore, op: MemoryOp) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(MemoryStore, "_append", _boom)
    with pytest.raises(OSError):
        store.update(record.id, text="部署用 gunicorn")
    with pytest.raises(OSError):
        store.forget(record.id)

    assert [r.text for r in store.all()] == ["部署用 uvicorn"]
    assert store.retired() == set(), "写失败的 forget 不许把记录标成退役"
    assert len(_lines(path)) == before_lines


def test_supersede_failure_leaves_target_active(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """替代写到一半失败：旧记录必须仍是活动的那一条。"""
    store = MemoryStore(tmp_path / "memory.jsonl")
    target = store.remember("部署用 uvicorn")

    def _boom(self: MemoryStore, op: MemoryOp) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(MemoryStore, "_append", _boom)
    with pytest.raises(OSError):
        store.remember("部署改成 gunicorn", supersedes=target.id)

    assert [record.id for record in store.all()] == [target.id]
    assert store.retired() == set()


def test_partial_write_is_rolled_back_and_next_append_is_readable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """半行失败之后必须截回去，否则**下一条**记录也会跟着烂掉。

    这是"内存不变"之外的另一半：文件里留半行 JSON，下一次追加会直接接在它后面，
    于是新的一行整体非法，回放时被跳过——新写的记录凭空消失，而内存里它明明在。
    """
    path = tmp_path / "memory.jsonl"
    store = MemoryStore(path)
    store.remember("第一条")
    before = path.stat().st_size

    real_open = Path.open

    class _HalfWriter:
        def __init__(self, target: Path) -> None:
            self._target = target

        def __enter__(self) -> _HalfWriter:
            return self

        def __exit__(self, *exc: object) -> bool:
            return False

        def write(self, text: str) -> int:
            # 真的写掉前一半，然后报错：模拟磁盘写满。
            with real_open(self._target, "a", encoding="utf-8") as handle:
                handle.write(text[: len(text) // 2])
            raise OSError("disk full")

    def _fake_open(self: Path, mode: str = "r", *args: object, **kwargs: object) -> object:
        if mode == "a":
            return _HalfWriter(self)
        return real_open(self, mode, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(Path, "open", _fake_open)
    with pytest.raises(OSError):
        store.remember("第二条")
    monkeypatch.setattr(Path, "open", real_open)

    assert path.stat().st_size == before, "写入失败必须截回写入前的字节数"
    assert [record.text for record in store.all()] == ["第一条"]

    store.remember("第三条")

    assert [record.text for record in MemoryStore(path).all()] == ["第一条", "第三条"]


@pytest.mark.parametrize("tail", [b"", b'\n{"text":"\xe4\xb8'])
def test_append_after_unterminated_memory_line(tmp_path: Path, tail: bytes) -> None:
    path = tmp_path / "memory.jsonl"
    MemoryStore(path).remember("第一条")
    path.write_bytes(path.read_bytes().rstrip(b"\r\n") + tail)

    MemoryStore(path).remember("第二条")

    assert [record.text for record in MemoryStore(path).all()] == ["第一条", "第二条"]


# ————————————————————————— 旧文件兼容 —————————————————————————


def test_legacy_line_gets_default_scope_and_source(tmp_path: Path) -> None:
    """旧行没有新字段：`workspace` / `agent` / 无替代是对旧数据唯一正确的解释。"""
    path = tmp_path / "memory.jsonl"
    path.write_text(_LEGACY_LINE + "\n", encoding="utf-8")

    record = MemoryStore(path).all()[0]

    assert record.scope == "workspace"
    assert record.source == "agent"
    assert record.supersedes is None


def test_new_columns_are_appended_at_the_end(tmp_path: Path) -> None:
    """新键追加在末尾：`head -1` / `grep` 看到的前五列位置不变。"""
    op = MemoryOp(
        op="put",
        id="m_x",
        text="内容",
        tags=("a",),
        created=_stamp(),
        kind="rule",
        scope="global",
        source="user",
    )

    keys = list(json.loads(op.model_dump_json()))

    assert keys[:5] == ["op", "id", "text", "tags", "created"]
    assert keys[5:] == ["kind", "scope", "source", "supersedes", "experience"]


def test_unknown_columns_are_ignored_on_load(tmp_path: Path) -> None:
    """`MemoryOp` 是唯一放宽未知字段的模型：多一个键只意味着"来自更晚的版本"。

    保持 `extra="forbid"` 会让新文件被旧代码静默丢掉整行（`_load` 对 `ValueError`
    是 `continue`），回滚一次就"记忆变少了"，还没有任何日志。
    """
    path = tmp_path / "memory.jsonl"
    path.write_text(
        '{"op": "put", "id": "m_future", "text": "未来版本写的", '
        '"created": "2026-01-02T03:04:05Z", "future_key": 1}\n',
        encoding="utf-8",
    )

    assert [record.text for record in MemoryStore(path).all()] == ["未来版本写的"]


# ————————————————————————— id 碰撞 —————————————————————————


def test_id_collision_does_not_overwrite_a_live_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """撞上一条活着的记录时换 id，而不是覆盖它。

    覆盖是**静默**的：没有任何报错，用户只是某天发现某条记忆的内容变了。
    """
    path = tmp_path / "memory.jsonl"
    store = MemoryStore(path)
    first = store.remember("第一条")
    taken = first.id.removeprefix("m_")
    monkeypatch.setattr(store_module.secrets, "token_hex", lambda _n: next(calls))
    calls = iter([taken, "beefbeef"])

    second = store.remember("第二条")

    assert second.id != first.id
    assert [record.text for record in MemoryStore(path).all()] == ["第一条", "第二条"]


def test_id_collision_does_not_resurrect_a_retired_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """撞上一条已退役的记录时换 id：退役状态不能被一次巧合抹掉。

    抹掉的后果不是文本回来（新 put 带的是新内容），而是那条 id 重新变成"可更新"，
    于是一次改错就能把用户删掉的东西改成别的东西。
    """
    path = tmp_path / "memory.jsonl"
    store = MemoryStore(path)
    dropped = store.remember("删掉的部署方式")
    store.forget(dropped.id)
    taken = dropped.id.removeprefix("m_")
    calls = iter([taken, "cafecafe"])
    monkeypatch.setattr(store_module.secrets, "token_hex", lambda _n: next(calls))

    fresh = store.remember("新的部署方式")

    assert fresh.id != dropped.id
    assert dropped.id in store.retired()
    assert [record.text for record in MemoryStore(path).all()] == ["新的部署方式"]
    with pytest.raises(MemoryInactive):
        store.update(dropped.id, text="复活")


# ————————————————————————— 偏好（kind="preference"） —————————————————————————


def test_preference_kind_lands_in_workspace(tmp_path: Path) -> None:
    """偏好不加任何字段就能存：`kind` 是既有的裸字符串列，加一个取值不迁移数据。"""
    store = MemoryStore(tmp_path / "memory.jsonl")

    record = store.remember("回答尽量简洁", kind="preference")

    assert record.kind == "preference"
    assert record.scope == "workspace"
    assert record.source == "agent"
    # 三类互不串门：写进偏好的不能同时被 `rules()` 或 `recent(kind="fact")` 取到。
    assert store.rules() == []
    assert store.recent(kind="fact") == []
    assert [item.id for item in store.preferences()] == [record.id]


def test_preference_kind_survives_reload(tmp_path: Path) -> None:
    path = tmp_path / "memory.jsonl"
    MemoryStore(path).remember("回答尽量简洁", kind="preference")

    reloaded = MemoryStore(path)

    assert [record.text for record in reloaded.preferences()] == ["回答尽量简洁"]
    assert reloaded.all()[0].kind == "preference"


def test_memory_kinds_is_the_single_owner_of_default_scope(tmp_path: Path) -> None:
    """默认 scope 由 `MEMORY_KINDS` 决定，不是 `remember()` 的签名默认值。

    这条钉的是"改归属只改一处"：把这张表里的 preference 改成别的 scope，写入行为
    就必须跟着变，而调用方一个字都不用动。
    """
    store = MemoryStore(tmp_path / "memory.jsonl")

    for kind, policy in MEMORY_KINDS.items():
        record = store.remember(
            f"{kind} 的默认归属",
            kind=kind,
            # 经历必须带元数据才写得进去（`_make_candidate` 的约定），
            # 其余三类传了反而会被拒——两边都钉在下面。
            experience=ExperienceMeta(type="pitfall") if kind == "experience" else None,
        )
        assert record.scope == policy.scope

    # 注入方式也是表里的一等字段：事实与经历走检索，规则与偏好每轮必到。
    assert MEMORY_KINDS["fact"].inject == "search"
    assert MEMORY_KINDS["experience"].inject == "search"
    assert MEMORY_KINDS["rule"].inject == "always"
    assert MEMORY_KINDS["preference"].inject == "always"


def test_remember_rejects_unknown_kind(tmp_path: Path) -> None:
    """未知 kind 在**落盘之前**就拒绝：让它写进去，回放时就成了一条谁也筛不出的记录。"""
    store = MemoryStore(tmp_path / "memory.jsonl")

    with pytest.raises(ValueError, match="unknown memory kind"):
        store.remember("随便", kind="thought")  # type: ignore[arg-type]

    assert store.all() == []


def test_preferences_limit_takes_newest_in_write_order(tmp_path: Path) -> None:
    """`limit` 取最新 N 条，但仍按写入顺序返回。

    倒序会让模型以为"第一条最重要"，而偏好的重要性没有顺序——只有新旧。
    """
    store = MemoryStore(tmp_path / "memory.jsonl")
    for index in range(5):
        store.remember(f"偏好 {index}", kind="preference")

    assert [record.text for record in store.preferences(limit=3)] == [
        "偏好 2",
        "偏好 3",
        "偏好 4",
    ]
    assert len(store.preferences()) == 5


def test_supersede_preference_retires_the_old_one(tmp_path: Path) -> None:
    """改主意是偏好的常态，所以它必须能吃满阶段 1 的替代语义（含重启之后）。"""
    path = tmp_path / "memory.jsonl"
    store = MemoryStore(path)
    old = store.remember("用中文回答", kind="preference")

    new = store.remember("用英文回答", kind="preference", supersedes=old.id)

    assert new.supersedes == old.id
    assert [record.text for record in store.preferences()] == ["用英文回答"]
    assert old.id in store.retired()
    reloaded = MemoryStore(path)
    assert [record.text for record in reloaded.preferences()] == ["用英文回答"]
    assert old.id in reloaded.retired()
    with pytest.raises(MemoryInactive):
        reloaded.update(old.id, text="还想改回来")


def test_same_text_different_kind_are_two_records(tmp_path: Path) -> None:
    """相同文本、不同 kind 是两条记录——没有任何按文本去重的逻辑。

    "同一句话既是规矩又是偏好"是完全可能的（用户先说"别用 emoji"，后又说"我不喜欢
    emoji"）。让它们合并，等于让一个动作悄悄改掉另一类的预算归属。
    """
    store = MemoryStore(tmp_path / "memory.jsonl")

    rule = store.remember("不要用 emoji", kind="rule")
    preference = store.remember("不要用 emoji", kind="preference")

    assert rule.id != preference.id
    assert [record.id for record in store.rules()] == [rule.id]
    assert [record.id for record in store.preferences()] == [preference.id]


def test_preference_update_and_forget_respect_scope(tmp_path: Path) -> None:
    """偏好不新开一条权限路径：越权改删仍由 `_index_of` 拦下。"""
    store = MemoryStore(tmp_path / "memory.jsonl")
    record = store.remember("回答尽量简洁", kind="preference", scope="device:phone")

    with pytest.raises(MemoryForbidden):
        store.update(record.id, text="改掉", scopes={"workspace"})

    store.update(record.id, text="回答短一些", scopes={"device:phone"})
    assert store.preferences(scopes={"device:phone"})[0].text == "回答短一些"


def test_preference_line_carries_its_id() -> None:
    """注入行必须带 id，否则 `supersedes` 在偏好上永远无从上手。"""
    record = MemoryRecord(id="m_ab12cd34", text="回答尽量简洁")

    line = preference_line(record)

    assert line == "- [m_ab12cd34] 回答尽量简洁"
    # 与 `memory_search` 的输出同形：模型见过一次就认得。
    assert line.startswith("- [m_")


def test_write_tool_has_no_scope_parameter(tmp_path: Path) -> None:
    """scope 由服务端决定：`memory_write` 的参数表里根本没有这个字段。

    即使模型的输出里塞了一个 `scope`，它也进不了 `remember()`——`WriteArgs` 不声明
    它，handler 也不读它。这条用例钉的是**结构**，不是某次调用的结果。
    """
    tools = {tool.name: tool for tool in build_memory_tools(MemoryStore(tmp_path / "memory.jsonl"))}
    schema = tools["memory_write"].args_model.model_json_schema()

    assert "scope" not in schema["properties"]
    smuggled = tools["memory_write"].args_model(
        text="回答尽量简洁",
        kind="preference",
        scope="global",  # type: ignore[call-arg]
    )
    assert not hasattr(smuggled, "scope")


async def test_write_tool_rejects_overlong_preference(tmp_path: Path) -> None:
    """单条偏好超过预算就拒写：它写进去也永远不会被注入。"""
    store = MemoryStore(tmp_path / "memory.jsonl")
    tools = {tool.name: tool for tool in build_memory_tools(store)}
    tool = tools["memory_write"]

    outcome = await tool.handler(
        ToolContext(session_id="s", turn=0, step=0),
        tool.args_model(text="啰嗦" * PREFERENCE_BUDGET_CHARS, kind="preference"),
    )

    assert outcome.is_error is True
    assert "太长" in outcome.content
    assert store.all() == []


async def test_preference_over_budget_is_not_a_write_failure(tmp_path: Path) -> None:
    """与规则不同：条数满了**不**拒写，因为此时正确做法是顶掉旧的那条。

    拒写会让模型以为"偏好写不进去"，而它其实只需要先 `memory_search` 拿 id。
    """
    store = MemoryStore(tmp_path / "memory.jsonl")
    tools = {tool.name: tool for tool in build_memory_tools(store)}
    tool = tools["memory_write"]
    ctx = ToolContext(session_id="s", turn=0, step=0)

    for index in range(PREFERENCE_LIMIT + 2):
        outcome = await tool.handler(ctx, tool.args_model(text=f"偏好 {index}", kind="preference"))
        assert outcome.is_error is not True

    assert len(store.preferences()) == PREFERENCE_LIMIT + 2


# ————————————————————————— 经历（experience） —————————————————————————


def _exp(**overrides: object) -> ExperienceMeta:
    payload: dict[str, object] = {
        "type": "solution",
        "conditions": ("需要管理员权限",),
        "applies_to": AppliesTo(tools=("shell",), os=("windows",)),
        "origin": (Origin(session_id="s_1", seqs=(3, 7), turn=1),),
    }
    payload.update(overrides)
    return ExperienceMeta(**payload)  # type: ignore[arg-type]


def test_experience_lands_as_candidate_for_all_three_types(tmp_path: Path) -> None:
    """三类都能建，且**一定**是候选、一定落 workspace。

    `kind` 与 `status` 是两件事：前者回答"这是什么记忆"，后者回答"它可信到几分"。
    混成一个字段（比如 `kind="confirmed_experience"`）会让状态迁移变成一次改类别，
    而改类别又会连带改变注入策略。
    """
    store = MemoryStore(tmp_path / "memory.jsonl")

    for exp_type in ("solution", "procedure", "pitfall"):
        record = store.remember(
            f"{exp_type} 的内容", kind="experience", experience=_exp(type=exp_type)
        )
        assert record.kind == "experience"
        assert record.experience is not None
        assert record.experience.type == exp_type
        assert record.experience.status == "candidate"
        assert record.scope == "workspace"


def test_remember_cannot_create_a_confirmed_experience(tmp_path: Path) -> None:
    """服务端强制改写状态：调用方连"创建一条已确认的经历"都表达不了。

    这是整个状态机的**唯一**入口约束。一旦这里漏了，迟早会有一条谁也没确认过的
    经验被当成结论使用，而它看起来和其他经验没有任何区别。
    """
    store = MemoryStore(tmp_path / "memory.jsonl")

    record = store.remember(
        "伪造的已确认经历", kind="experience", experience=_exp(status="confirmed")
    )

    assert record.experience is not None
    assert record.experience.status == "candidate"
    assert store.experiences(status="confirmed") == []


def test_experience_metadata_is_required_and_exclusive(tmp_path: Path) -> None:
    """两个方向都要拒：经历缺元数据 → 跑不了状态机；非经历带元数据 → 永远没人读。"""
    store = MemoryStore(tmp_path / "memory.jsonl")

    with pytest.raises(ValueError, match="requires experience metadata"):
        store.remember("没有元数据的经历", kind="experience")
    with pytest.raises(ValueError, match="only allowed on kind='experience'"):
        store.remember("带元数据的事实", kind="fact", experience=_exp())

    assert store.all() == []


def test_confirm_and_reject_only_accept_candidates(tmp_path: Path) -> None:
    """两步迁移都只从 candidate 出发。已确认的不能"再确认"，也不能被否决。"""
    store = MemoryStore(tmp_path / "memory.jsonl")
    record = store.remember("一条经验", kind="experience", experience=_exp())

    confirmed = store.confirm_experience(record.id)
    assert confirmed.experience is not None
    assert confirmed.experience.status == "confirmed"
    assert confirmed.experience.updated_at is not None

    with pytest.raises(ValueError, match="only a candidate can be confirmed"):
        store.confirm_experience(record.id)
    with pytest.raises(ValueError, match="only a candidate can be rejected"):
        store.reject_experience(record.id)


def test_rejected_experience_is_kept_and_cannot_be_reactivated(tmp_path: Path) -> None:
    """否决是"留下记录"，不是"删掉"。留着才能避免同一个候选被反复提出。

    同时也是"不允许系统自动把 rejected 拉回 candidate"的回归守卫：`confirm` 与
    `update` 都不接受它，唯一出路是 `forget`。
    """
    store = MemoryStore(tmp_path / "memory.jsonl")
    record = store.remember("被用户否掉的经验", kind="experience", experience=_exp())
    store.reject_experience(record.id)

    rejected = store.experiences(status="rejected")
    assert [item.id for item in rejected] == [record.id]
    assert rejected[0].experience is not None
    assert rejected[0].experience.status == "rejected"

    with pytest.raises(ValueError, match="only a candidate can be confirmed"):
        store.confirm_experience(record.id)
    with pytest.raises(ValueError, match="was rejected"):
        store.update_experience(record.id, text="偷偷改一下")

    assert (
        MemoryStore(tmp_path / "memory.jsonl").experiences(status="rejected")[0].experience.status
        == "rejected"
    )


def test_update_experience_keeps_status_and_edits_scope(tmp_path: Path) -> None:
    """改内容不等于改信任级别：一次措辞修正不该顺手把候选提成已确认。"""
    store = MemoryStore(tmp_path / "memory.jsonl")
    record = store.remember("旧说法", kind="experience", experience=_exp())

    updated = store.update_experience(
        record.id,
        text="新说法",
        exp_type="pitfall",
        conditions=("只在离线时",),
        applies_to=AppliesTo(tools=("shell",), os=("linux",)),
    )

    assert updated.text == "新说法"
    assert updated.experience is not None
    assert updated.experience.type == "pitfall"
    assert updated.experience.conditions == ("只在离线时",)
    assert updated.experience.applies_to.os == ("linux",)
    assert updated.experience.status == "candidate"
    assert updated.created == record.created


def test_update_experience_leaves_old_record_on_write_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "memory.jsonl"
    store = MemoryStore(path)
    original = store.remember("原文", kind="experience", experience=_exp())

    def fail_append(self: MemoryStore, op: MemoryOp) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(MemoryStore, "_append", fail_append)
    with pytest.raises(OSError):
        store.update_experience(original.id, text="改写后的内容")

    assert store.get(original.id) == MemoryStore(path).get(original.id) == original


def test_kind_cannot_be_flipped_away_from_experience(tmp_path: Path) -> None:
    """`memory_update` 不能把经历改成事实，也不能把事实改成经历。

    两种互转都会造出坏记录：有元数据的 fact（元数据永远没人读）与没有元数据的
    experience（`confirm_experience` 当场炸）。
    """
    store = MemoryStore(tmp_path / "memory.jsonl")
    record = store.remember("一条经验", kind="experience", experience=_exp())
    fact = store.remember("一条事实")

    with pytest.raises(ValueError, match="cannot change the kind of an experience"):
        store.update(record.id, kind="fact")
    with pytest.raises(ValueError, match="cannot change the kind of an experience"):
        store.update(fact.id, kind="experience")


def test_experience_survives_reload_with_all_metadata(tmp_path: Path) -> None:
    """落盘再读回来必须一模一样：applies_to / origin / evidence 一个都不能丢。

    这是"只加一个字段、不迁移文件"这个决定成立的前提——一旦往返有损，
    旧文件就真的需要迁移了。
    """
    path = tmp_path / "memory.jsonl"
    store = MemoryStore(path)
    record = store.remember(
        "adb 报 device offline 时先重启 adb server",
        kind="experience",
        experience=_exp(
            evidence=Evidence(successes=2, failures=1),
            applies_to=AppliesTo(
                tools=("shell", "adb"), worlds=("mobile",), os=("windows",), paths=("src/app",)
            ),
        ),
    )
    store.confirm_experience(record.id)

    reloaded = MemoryStore(path).get(record.id)

    assert reloaded.experience == store.get(record.id).experience
    assert reloaded.experience is not None
    assert reloaded.experience.evidence.successes == 2
    assert reloaded.experience.origin[0].seqs == (3, 7)
    assert reloaded.experience.status == "confirmed"


def test_experiences_filter_by_status_and_type_in_write_order(tmp_path: Path) -> None:
    """筛选只收窄，不改次序：审核列表每次刷新都换一个排序，用户就没法从头过一遍。"""
    store = MemoryStore(tmp_path / "memory.jsonl")
    first = store.remember("第一条", kind="experience", experience=_exp(type="pitfall"))
    second = store.remember("第二条", kind="experience", experience=_exp(type="solution"))
    store.confirm_experience(second.id)

    assert [item.id for item in store.experiences()] == [first.id, second.id]
    assert [item.id for item in store.experiences(status="candidate")] == [first.id]
    assert [item.id for item in store.experiences(status="confirmed")] == [second.id]
    assert [item.id for item in store.experiences(exp_type="pitfall")] == [first.id]


def test_norm_list_lowercases_and_dedupes() -> None:
    """四维条件各写一遍归一，迟早有一个忘了小写，于是 `Windows` 与 `windows` 都不命中。"""
    assert norm_list(" Windows , windows ,LINUX,") == ("windows", "linux")
    assert norm_list(["Mobile", "mobile", " "]) == ("mobile",)
    assert norm_list("") == ()


def test_legacy_jsonl_replays_after_the_new_column(tmp_path: Path) -> None:
    """加字段不迁移文件：没有 `experience` 键的旧行必须照常读出来，且为 None。"""
    path = tmp_path / "memory.jsonl"
    path.write_text(
        '{"op": "put", "id": "m_old", "text": "旧版本写的规则", '
        '"created": "2026-01-02T03:04:05Z", "kind": "rule"}\n',
        encoding="utf-8",
    )

    record = MemoryStore(path).get("m_old")

    assert record.kind == "rule"
    assert record.experience is None
    assert record.scope == "workspace"
