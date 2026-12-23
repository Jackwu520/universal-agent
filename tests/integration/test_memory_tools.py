"""记忆三工具端到端：write → search 拿 id → update → forget。

写在集成桶而不是 `tests/e2e/test_product.py`：那边守的是"Runtime 装配后工具真的被调起来"，
一个用例就够；这里要的是**工具之间的接力**——search 给的 id 必须能被 update/forget 吃进去，
而这条链条只有把四个 handler 串起来才看得见。
"""

from __future__ import annotations

import re
from pathlib import Path

from universal_agent.memory.scope import MemoryScope
from universal_agent.memory.store import (
    AppliesTo,
    ExperienceMeta,
    MemorySource,
    MemoryStore,
    Origin,
    build_memory_tools,
    memory_line,
)
from universal_agent.security.permission import DangerLevel
from universal_agent.tool.types import (
    ToolContext,
    ToolDefinition,
    ToolOutcome,
)

_CTX = ToolContext(session_id="s_test", turn=0, step=0)


async def _stub_origin(
    *, session_id: str, seqs: tuple[int, ...], turn: int | None
) -> tuple[Origin, ...]:
    """这个文件关心的是**工具之间的接力**，不是来源校验本身。

    校验的真实语义（存在性、事件类型、轮次、父子会话）由
    `tests/integration/test_experience_origin.py` 端到端守；这里给一个"无条件通过"的
    替身，让本文件的断言只描述"写入之后落了什么"。
    """
    return (Origin(session_id=session_id, seqs=seqs, turn=turn),)


async def _stub_evidence(*, session_id: str, seqs: tuple[int, ...], quote: str) -> None:
    """引用校验的替身，理由同上。真实语义由 `tests/unit/test_experience_evidence.py` 守。"""
    del session_id, seqs, quote


def _tools(
    tmp_path: Path, scope: MemoryScope | None = None, *, store: MemoryStore | None = None
) -> dict[str, ToolDefinition]:
    memory = store if store is not None else MemoryStore(tmp_path / "memory.jsonl")
    return {
        tool.name: tool
        for tool in build_memory_tools(
            memory,
            scope=scope,
            verify_origin=_stub_origin,
            verify_evidence=_stub_evidence,
        )
    }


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

    written = await _call(
        tools["memory_write"], text="部署用 uvicorn 起在 8000 端口", tags="deploy"
    )
    written_id = written.value["id"]  # type: ignore[index]

    found = await _call(tools["memory_search"], query="部署")
    matched = re.search(r"\[(m_[0-9a-f]{8})\]", found.content)
    assert matched is not None, found.content
    memory_id = matched.group(1)
    assert memory_id == written_id
    assert memory_id in found.value["ids"]  # type: ignore[operator]

    updated = await _call(
        tools["memory_update"], id=memory_id, text="部署用 uvicorn 起在 8080 端口"
    )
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
    """第二次遗忘必须是失败，且说法要能解释"为什么找不到"。

    文案从"not found"变成"not active"是**更准确**而不是更宽松：墓碑还在文件里，
    这条记忆确实存在过。把它说成"不存在"会让模型以为 id 打错了，于是重试一次。
    """
    tools = _tools(tmp_path)
    written = await _call(tools["memory_write"], text="部署用 uvicorn")
    memory_id = written.value["id"]  # type: ignore[index]
    await _call(tools["memory_forget"], id=memory_id)
    again = await _call(tools["memory_forget"], id=memory_id)

    assert again.is_error
    assert again.content == f"memory not active: {memory_id} (forgotten or superseded)"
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
    assert tools["memory_write"].danger is DangerLevel.WRITE
    assert tools["memory_update"].danger is DangerLevel.WRITE
    assert tools["memory_forget"].danger is DangerLevel.WRITE
    assert tools["memory_search"].danger is DangerLevel.READ
    # 检索是只读的：它不该要审批，也不该串行化。
    assert tools["experience_search"].danger is DangerLevel.READ
    assert tools["experience_search"].concurrency_safe


# ———————————————————— A1：别再为同一件事查一遍 ————————————————————


def test_memory_search_description_points_at_what_is_already_injected(tmp_path: Path) -> None:
    """A1：system 里已经有「相关记忆」一节。

    真实模型对照里最常见的浪费是"同一件事查两遍"：相关事实已经注入，它还要调一次
    `memory_search` 确认。减少这类重复只能靠说明里那句"先看你已经拿到的"——
    改检索算法会连带损害"事实没进初始上下文"的那条路径。
    """
    description = _tools(tmp_path)["memory_search"].description

    # 指路：告诉它先去哪儿看。
    assert "相关记忆" in description
    # 结论：那儿有的别再查。
    assert "不要为了同一件事再查一遍" in description


def test_the_description_still_leaves_the_retrieval_path_open(tmp_path: Path) -> None:
    """ "少查"不能变成"别查"。

    三种该查的情形必须写全，否则模型会走向另一个极端：事实没进初始上下文时也硬答。
    手上没有 id 就改不了、删不了，这条硬需求同样不能被"别查了"的思路抹掉。
    """
    description = _tools(tmp_path)["memory_search"].description

    for marker in ("没有你需要的信息", "不够具体", "核实"):
        assert marker in description, f"少了该查的情形：{marker}"
    assert "id" in description
    assert "memory_update" in description and "memory_forget" in description


# ———————————————————— 规则与事实的分流（T13~T18） ————————————————————

_RULE_HEAD = "必须遵守的规则（用户明确要求长期遵守）"
_FACT_HEAD = "相关记忆"


def _split(body: str) -> dict[str, str]:
    """把注入正文按小节切开：{"必须遵守的规则…": "…", "相关记忆": "…"}。"""
    sections: dict[str, str] = {}
    for part in body.split("\n\n"):
        head, sep, rest = part.partition("：\n")
        if sep:
            sections[head] = rest
    return sections


async def test_t13_rule_injected_when_query_has_zero_overlap(tmp_path: Path) -> None:
    """T13：查询词与规则零重合时，规则仍必须注入。

    这是关键词检索的结构性缺口：「今天天气怎么样」与「别动 D 盘备份」一个实词都不共有，
    `search()` 会返回空。规则走的是另一条路——不检索，按写入顺序全量取。
    """
    store = MemoryStore(tmp_path / "memory.jsonl")
    store.remember("别动 D 盘那个备份文件夹", kind="rule")
    store.remember("部署用 uvicorn 起在 8000 端口", kind="fact")
    source = MemorySource(store)

    source.observe("今天天气怎么样")
    block = source.contribute()

    assert block is not None
    sections = _split(block.body)
    assert "别动 D 盘那个备份文件夹" in sections[_RULE_HEAD]


async def test_t14_rules_and_facts_are_separated(tmp_path: Path) -> None:
    """T14：两类互不干扰——规则不占事实的条数额度，事实也不混进规则节。"""
    store = MemoryStore(tmp_path / "memory.jsonl")
    rule = store.remember("别动 D 盘的备份文件夹", tags=("备份",), kind="rule")
    for index in range(6):
        store.remember(
            f"部署细节 {index}：uvicorn 起在 {8000 + index}", tags=("部署",), kind="fact"
        )

    source = MemorySource(store, limit=4)
    source.observe("部署")
    block = source.contribute()

    assert block is not None
    sections = _split(block.body)
    facts = [line for line in sections[_FACT_HEAD].splitlines() if line.startswith("- ")]
    assert len(facts) == 4  # 规则没有占掉事实的额度
    assert rule.text not in sections[_FACT_HEAD]  # 规则不在事实里重复出现
    assert "uvicorn" not in sections[_RULE_HEAD]  # 事实不混进规则节


async def test_t15_updated_rule_replaces_old_text(tmp_path: Path) -> None:
    """T15：改完规则，旧文本不能再出现——否则新旧两条会同时在 prompt 里打架。"""
    store = MemoryStore(tmp_path / "memory.jsonl")
    rule = store.remember("别动 D 盘备份", kind="rule")
    source = MemorySource(store)
    source.observe("随便什么")

    store.update(rule.id, text="D 盘备份可以读，但不许写入")
    block = source.contribute()

    assert block is not None
    assert "不许写入" in block.body
    assert "别动 D 盘备份" not in block.body


async def test_t16_forgotten_rule_not_injected(tmp_path: Path) -> None:
    """T16：删掉的规则不再注入；最后一条规则删完后，整节消失（不留空标题）。"""
    store = MemoryStore(tmp_path / "memory.jsonl")
    keep = store.remember("不要自己装系统依赖", kind="rule")
    drop = store.remember("别动 D 盘备份", kind="rule")
    source = MemorySource(store)
    source.observe("随便什么")

    store.forget(drop.id)
    block = source.contribute()
    assert block is not None
    assert "别动 D 盘备份" not in block.body
    assert "不要自己装系统依赖" in block.body

    store.forget(keep.id)
    assert source.contribute() is None


async def test_t17_rule_budget_overflow_is_announced(tmp_path: Path) -> None:
    """T17：规则超预算时不许静默截断——必须说出还有几条、id 是什么。

    静默截断会把「有规则但没注入」和「根本没有规则」变成同一件事，
    而那正是用户最难发现的一类失效。
    """
    store = MemoryStore(tmp_path / "memory.jsonl")
    for index in range(30):
        store.remember(f"规则 {index}：" + "不许动这个目录" * 4, kind="rule")
    source = MemorySource(store)
    source.observe("随便什么")

    block = source.contribute()

    assert block is not None
    sections = _split(block.body)
    assert "另有" in sections[_RULE_HEAD]
    assert "未展开" in sections[_RULE_HEAD]
    assert "memory_search" in sections[_RULE_HEAD]

    # 给出的 id 必须是真的：模型要能拿它去查。
    ids = {record.id for record in store.rules()}
    assert any(memory_id in sections[_RULE_HEAD] for memory_id in ids)


async def test_t18_rule_write_rejected_when_budget_full(tmp_path: Path) -> None:
    """T18：规则写进来就一定进 prompt，所以放不下时必须在**写入侧**就失败。

    写成功却注入不了，等于让用户以为规矩立住了。允许写入 + 注入时静默丢弃，
    是把一次明确的失败换成一次永久的错觉。
    """
    store = MemoryStore(tmp_path / "memory.jsonl")
    tools = {tool.name: tool for tool in build_memory_tools(store)}

    outcomes = []
    for index in range(40):
        outcome = await _call(
            tools["memory_write"], text=f"规则 {index}：" + "不许动这个目录" * 4, kind="rule"
        )
        outcomes.append(outcome)
        if outcome.is_error:
            break

    assert outcomes[-1].is_error
    assert "预算已满" in outcomes[-1].content
    before = len(store.rules())

    # 被拒之后不能再往文件里补一行：失败必须是干净的。
    rejected = await _call(
        tools["memory_write"], text="再来一条规则：" + "还不许动" * 50, kind="rule"
    )
    assert rejected.is_error
    assert len(store.rules()) == before


async def test_t19_rule_matching_query_is_injected_once(tmp_path: Path) -> None:
    """T19：规则命中查询词时也只出现一次——在规则节，不在相关记忆节。

    T14 之所以能过，是因为那条查询（"部署"）与规则零重合，`search()` 根本捞不到它。
    只要用户问的是"备份怎么办"，规则就会同时命中两条路径：prompt 里出现两遍，
    并且挤掉一条本该给事实的额度。收窄必须落在检索层（`kind="fact"`），
    不能靠查询词碰巧不重合。
    """
    store = MemoryStore(tmp_path / "memory.jsonl")
    rule = store.remember("别动 D 盘的备份文件夹", tags=("备份",), kind="rule")
    fact = store.remember("备份用 robocopy 增量同步", tags=("备份",), kind="fact")
    source = MemorySource(store, limit=4)
    source.observe("备份怎么做")

    block = source.contribute()
    assert block is not None
    sections = _split(block.body)
    assert rule.text in sections[_RULE_HEAD]
    assert rule.text not in sections[_FACT_HEAD]
    assert fact.text in sections[_FACT_HEAD]


async def test_t20_memory_search_tool_still_sees_rules(tmp_path: Path) -> None:
    """T20：注入侧收窄，检索工具不收窄。

    模型要能看见规则才能改它/删它。`kind` 表达的是**注入策略**，不是检索能力——
    两者混为一谈的后果是规则写进去之后就再也改不掉了。
    """
    store = MemoryStore(tmp_path / "memory.jsonl")
    tools = {tool.name: tool for tool in build_memory_tools(store)}
    await _call(tools["memory_write"], text="别动 D 盘的备份文件夹", tags="备份", kind="rule")

    outcome = await _call(tools["memory_search"], query="备份")

    assert outcome.value["count"] == 1  # type: ignore[index]
    assert "别动 D 盘的备份文件夹" in outcome.content


# ————————————————————————— 作用域：注入与工具两侧 —————————————————————————


def _split_scoped(store: MemoryStore, scope: MemoryScope) -> MemorySource:
    source = MemorySource(store, scope=scope)
    source.observe("部署")
    return source


async def test_out_of_scope_record_is_not_injected(tmp_path: Path) -> None:
    """域外记录不进 prompt：`visible` 是注入侧的第一道筛子。"""
    store = MemoryStore(tmp_path / "memory.jsonl")
    store.remember("另一台机器的部署用 uvicorn", scope="device:other")
    store.remember("本机的部署用 gunicorn", scope="workspace")

    block = _split_scoped(store, MemoryScope(device="local")).contribute()

    assert block is not None
    assert "gunicorn" in block.body
    assert "uvicorn" not in block.body


async def test_out_of_scope_rule_does_not_consume_budget(tmp_path: Path) -> None:
    """域外规则不占预算：探针与注入侧必须用**同一个** scope 集合。

    两侧集合不一致时，错的方向是"统计偏小 → 写成功的规则其实注入不了"，也就是
    `RULE_BUDGET_CHARS` 存在的唯一理由被悄悄破坏。
    """
    store = MemoryStore(tmp_path / "memory.jsonl")
    for index in range(30):
        store.remember(
            f"别的 profile 的规矩 {index}：这一条很长很长很长很长",
            kind="rule",
            scope="profile:research",
        )
    scope = MemoryScope(profile="default")
    tools = _tools(tmp_path, scope, store=store)

    outcome = await _call(tools["memory_write"], text="本 profile 的规矩：别动 D 盘", kind="rule")

    assert outcome.is_error is False, outcome.content
    block = _split_scoped(store, scope).contribute()
    assert block is not None
    assert "别动 D 盘" in block.body
    assert "别的 profile 的规矩" not in block.body


async def test_memory_search_hides_out_of_scope_records(tmp_path: Path) -> None:
    """检索默认有界：域外记录既不出现，也不占 `count`。"""
    store = MemoryStore(tmp_path / "memory.jsonl")
    store.remember("本机部署用 gunicorn", scope="workspace")
    store.remember("别的设备部署用 uvicorn", scope="device:other")
    tools = _tools(tmp_path, MemoryScope(device="local"), store=store)

    outcome = await _call(tools["memory_search"], query="部署")

    assert outcome.value["count"] == 1  # type: ignore[index]
    assert "gunicorn" in outcome.content
    assert "uvicorn" not in outcome.content


async def test_tools_reject_out_of_scope_update_and_forget(tmp_path: Path) -> None:
    """工具层把越权翻成 `is_error`，且不泄露记录内容。"""
    store = MemoryStore(tmp_path / "memory.jsonl")
    foreign = store.remember("别的 profile 的机密部署方式", scope="profile:research")
    tools = _tools(tmp_path, MemoryScope(profile="default"), store=store)

    updated = await _call(tools["memory_update"], id=foreign.id, text="改掉")
    assert updated.is_error
    assert updated.content == f"memory not accessible from the current scope: {foreign.id}"
    assert updated.value == {"ok": False}
    assert "机密" not in updated.content

    forgot = await _call(tools["memory_forget"], id=foreign.id)
    assert forgot.is_error
    assert forgot.content == f"memory not accessible from the current scope: {foreign.id}"

    assert [record.text for record in store.all()] == ["别的 profile 的机密部署方式"]


async def test_out_of_scope_record_is_reported_as_inactive_not_found(tmp_path: Path) -> None:
    """两种失败说法必须不同：改一条已退役的 vs 改一条不存在的。"""
    tools = _tools(tmp_path)
    memory_id = (await _call(tools["memory_write"], text="部署用 uvicorn")).value["id"]  # type: ignore[index]
    await _call(tools["memory_forget"], id=memory_id)

    inactive = await _call(tools["memory_update"], id=memory_id, text="改掉")
    missing = await _call(tools["memory_update"], id="m_00000000", text="改掉")

    assert inactive.is_error and missing.is_error
    assert inactive.content == f"memory not active: {memory_id} (forgotten or superseded)"
    assert missing.content == "memory not found: m_00000000"


async def test_memory_write_supersedes_via_tool(tmp_path: Path) -> None:
    """工具层的替代链路：拿 search 给的 id 去 write(supersedes=...)。"""
    store = MemoryStore(tmp_path / "memory.jsonl")
    tools = _tools(tmp_path, store=store)
    old = await _call(tools["memory_write"], text="部署用 uvicorn 起在 8000")

    new = await _call(
        tools["memory_write"],
        text="部署改成 gunicorn",
        supersedes=old.value["id"],  # type: ignore[index]
    )

    assert new.is_error is False
    assert (await _call(tools["memory_search"], query="uvicorn")).value is None
    updated = await _call(tools["memory_update"], id=old.value["id"], text="还是 uvicorn")  # type: ignore[index]
    assert updated.is_error
    assert updated.content.startswith("memory not active:")


# ————————————————————————— 偏好：独立预算与带 id 注入 —————————————————————————

_PREF_HEAD = "用户偏好"


def test_preference_section_carries_short_id(tmp_path: Path) -> None:
    """注入行带 id，模型才能在下一轮用 `supersedes` 指认"要顶掉哪一条"。"""
    store = MemoryStore(tmp_path / "memory.jsonl")
    record = store.remember("回答尽量简洁", kind="preference")

    block = MemorySource(store).contribute()

    assert block is not None
    sections = _split(block.body)
    assert sections[_PREF_HEAD] == f"- [{record.id}] 回答尽量简洁"


def test_rule_and_preference_budgets_are_independent(tmp_path: Path) -> None:
    """规则与偏好各算各的预算：偏好多到装不下时，规则一条都不许让位。

    构造上刻意让"合计超 1200 而各自都没超"：共享一个池子时，排在后面的偏好会被
    前面三条长规则挤光——那正是引入独立预算要修的那件事。
    """
    store = MemoryStore(tmp_path / "memory.jsonl")
    rules = [store.remember(f"规则 {i}：" + "不许动" * 110, kind="rule") for i in range(3)]
    preferences = [store.remember(f"偏好 {i}：" + "简短" * 40, kind="preference") for i in range(3)]

    block = MemorySource(store).contribute()

    assert block is not None
    for record in (*rules, *preferences):
        assert record.text in block.body, record.text[:12]
    rule_chars = len(_split(block.body)[_RULE_HEAD])
    pref_chars = len(_split(block.body)[_PREF_HEAD])
    assert rule_chars <= 1_200
    assert pref_chars <= 400


def test_preference_count_overflow_is_reported(tmp_path: Path) -> None:
    """超过条数上限时明说还有几条，不静默消失——静默会让"没注入"等于"没记过"。"""
    store = MemoryStore(tmp_path / "memory.jsonl")
    for index in range(5):
        store.remember(f"偏好 {index}：" + "简短" * 20, kind="preference")

    block = MemorySource(store).contribute()

    assert block is not None
    section = _split(block.body)[_PREF_HEAD]
    assert "另有 2 条偏好未展开" in section
    assert section.count("- [m_") == 3
    assert "偏好 0：" not in section
    assert "偏好 1：" not in section
    assert section.index("偏好 2：") < section.index("偏好 3：") < section.index("偏好 4：")


def test_preference_budget_includes_overflow_notice(tmp_path: Path) -> None:
    store = MemoryStore(tmp_path / "memory.jsonl")
    for index in range(50):
        store.remember(f"偏好 {index}：" + "简短" * 20, kind="preference")

    block = MemorySource(store).contribute()

    assert block is not None
    assert len(_split(block.body)[_PREF_HEAD]) <= 400


def test_oversized_fact_does_not_hide_other_relevant_facts(tmp_path: Path) -> None:
    store = MemoryStore(tmp_path / "memory.jsonl")
    short = store.remember("部署使用 uvicorn")
    store.remember("部署使用 uvicorn gateway " + "背景" * 400)
    source = MemorySource(store, max_chars=100)
    source.observe("部署 uvicorn gateway")

    block = source.contribute()

    assert block is not None
    assert short.text in block.body


def test_no_preference_keeps_the_other_sections_byte_identical(tmp_path: Path) -> None:
    """不写偏好时，注入正文与引入这个功能之前**逐字一致**。

    这是"新增一类记忆不能改变既有 prompt"的硬保证：少一个字节，整条 system 前缀
    缓存就作废，而那个代价是静默的（只是每轮都变慢一点）。
    """
    store = MemoryStore(tmp_path / "memory.jsonl")
    rule = store.remember("别动 D 盘的备份文件夹", kind="rule")
    fact = store.remember("部署用 uvicorn", tags=("部署",), kind="fact")
    source = MemorySource(store)
    source.observe("部署")

    block = source.contribute()

    assert block is not None
    assert block.body == (
        "必须遵守的规则（用户明确要求长期遵守）：\n"
        + memory_line(rule)
        + "\n\n相关记忆：\n"
        + memory_line(fact)
    )
    assert _PREF_HEAD not in block.body


def test_empty_preference_produces_no_section(tmp_path: Path) -> None:
    """零条偏好时不能留下空标题——它会凭空多出一段不承载信息的 prompt。"""
    store = MemoryStore(tmp_path / "memory.jsonl")
    store.remember("部署用 uvicorn", kind="fact")

    block = MemorySource(store).contribute()

    assert block is not None
    assert _PREF_HEAD not in block.body
    assert "\n\n\n" not in block.body


def test_preference_does_not_leak_into_fact_section(tmp_path: Path) -> None:
    """偏好已经由 `_preference_section` 全量注入，检索层不能再捞一次。

    重复注入的代价不是"模型读两遍更听话"，而是事实的条数额度被偏好挤占——`search()`
    的 `kind="fact"` 收窄就是为这件事存在的。
    """
    store = MemoryStore(tmp_path / "memory.jsonl")
    store.remember("回答尽量简洁", tags=("部署",), kind="preference")
    store.remember("部署用 uvicorn", tags=("部署",), kind="fact")
    source = MemorySource(store)
    source.observe("部署")

    block = source.contribute()

    assert block is not None
    sections = _split(block.body)
    assert "回答尽量简洁" in sections[_PREF_HEAD]
    assert "回答尽量简洁" not in sections[_FACT_HEAD]


async def test_preference_supersede_end_to_end(tmp_path: Path) -> None:
    """完整链路：写偏好 → 注入里看见 id → 新偏好顶掉旧的 → 注入里只剩新的。

    这条用例走的是**模型真实能走的路**：id 只能从 `memory_search` 的文本或注入行里
    来，不能从 `value["ids"]`（模型读不到那个）。
    """
    store = MemoryStore(tmp_path / "memory.jsonl")
    tools = _tools(tmp_path, store=store)
    old = await _call(tools["memory_write"], text="用中文回答", kind="preference")

    found = await _call(tools["memory_search"], query="中文")
    kept_id = re.search(r"\[(m_[0-9a-f]+)\]", found.content)
    assert kept_id is not None
    assert kept_id.group(1) == old.value["id"]  # type: ignore[index]

    await _call(
        tools["memory_write"], text="用英文回答", kind="preference", supersedes=kept_id.group(1)
    )

    block = MemorySource(store).contribute()
    assert block is not None
    assert "用英文回答" in block.body
    assert "用中文回答" not in block.body
    # 检索侧同样只剩新的：中文按字切分，"文"这一个字仍会命中"用英文回答"，
    # 所以断言的是"旧的那条搜不到了"，而不是"搜不到任何东西"。
    after = await _call(tools["memory_search"], query="回答")
    assert "用英文回答" in after.content
    assert "用中文回答" not in after.content


async def test_memory_write_ignores_a_smuggled_scope(tmp_path: Path) -> None:
    """参数里塞 `scope` 也改不了落点：`WriteArgs` 不声明它，handler 也不读它。

    断言的是"落在哪"而不是"报没报错"——不报错也不生效，正是"服务端决定"的形态。
    """
    store = MemoryStore(tmp_path / "memory.jsonl")
    tools = _tools(tmp_path, store=store)
    args = tools["memory_write"].args_model(text="回答尽量简洁", kind="preference", scope="global")

    outcome = await tools["memory_write"].handler(_CTX, args)

    assert outcome.is_error is False
    assert store.all()[0].scope == "workspace"
    assert store.all()[0].kind == "preference"


# ———————————————————— 经历：候选、确认与不注入 ————————————————————

_EXP_TOOLS = (
    "experience_write",
    "experience_list",
    "experience_confirm",
    "experience_reject",
    "experience_update",
    "experience_forget",
)


def _seed_experience(store: MemoryStore, text: str = "先重启 adb server 再重试") -> str:
    """直接走 store 造一条候选：工具层的用例只关心工具，不重复验证写入路径。"""
    return store.remember(
        text,
        kind="experience",
        experience=ExperienceMeta(
            type="solution",
            conditions=("设备未授权",),
            applies_to=AppliesTo(tools=("shell",), os=("windows",)),
            origin=(Origin(session_id="s_seed", seqs=(3,), turn=1),),
        ),
    ).id


async def test_experience_write_is_always_a_candidate_with_the_current_session(
    tmp_path: Path,
) -> None:
    """`origin.session_id` 由 `ToolContext` 给，不由模型给——模型编得出 id，编不出当前会话。"""
    tools = _tools(tmp_path)

    outcome = await _call(
        tools["experience_write"],
        text="adb 报 device offline 时先重启 adb server",
        type="solution",
        observed="error: device offline",
        conditions="设备未授权,已连 USB",
        tools="shell",
        os="Windows",
        seqs="3, 7",
    )

    assert not outcome.is_error
    assert outcome.value["status"] == "candidate"  # type: ignore[index]
    record = next(iter(_store_of(tools).experiences()))
    assert record.experience is not None
    assert record.experience.origin[0].session_id == "s_test"
    assert record.experience.origin[0].seqs == (3, 7)
    # 引用原文要落下来：审核者在"确认"这一刻要看的就是它，而不是再回会话里翻。
    assert record.experience.observed == "error: device offline"
    # 归一在写入侧完成：`Windows` 与 `windows` 不能变成两个条件。
    assert record.experience.applies_to.os == ("windows",)
    assert record.experience.conditions == ("设备未授权", "已连 usb")


def _store_of(tools: dict[str, ToolDefinition]) -> MemoryStore:
    """从工具闭包里取回 store：插件的公开接口只有工具列表，测试需要看落盘结果。"""
    from universal_agent.memory import store as store_module

    holders = [
        cell.cell_contents
        for cell in tools["experience_write"].handler.__closure__ or ()
        if isinstance(cell.cell_contents, store_module.MemoryStore)
    ]
    assert holders, "experience_write should close over the MemoryStore"
    return holders[0]


async def test_experience_write_rejects_bad_seq_list(tmp_path: Path) -> None:
    """序号不是整数就拒：静默丢掉一条证据，事后追查时分不清"少一条"与"没这条"。"""
    tools = _tools(tmp_path)

    outcome = await _call(
        tools["experience_write"],
        text="一条经验",
        type="pitfall",
        observed="device offline",
        seqs="3,x",
    )

    assert outcome.is_error
    assert "comma separated integers" in outcome.content
    assert _store_of(tools).experiences() == []


async def test_experience_list_defaults_to_the_review_queue(tmp_path: Path) -> None:
    """默认列 candidate：用户要做的是"集中过一遍待审核的"，不是"翻全部历史"。"""
    store = MemoryStore(tmp_path / "memory.jsonl")
    first = _seed_experience(store, "候选一")
    second = _seed_experience(store, "候选二")
    store.confirm_experience(second)
    tools = _tools(tmp_path, store=store)

    queue = await _call(tools["experience_list"])
    assert [record_id in queue.content for record_id in (first, second)] == [True, False]

    everything = await _call(tools["experience_list"], status="all")
    assert first in everything.content
    assert second in everything.content
    assert "confirmed" in everything.content


async def test_experience_confirm_and_reject_only_move_one_step(tmp_path: Path) -> None:
    """确认与否决都是**单步**迁移：已确认的不能被否决，已否决的不能被确认。"""
    store = MemoryStore(tmp_path / "memory.jsonl")
    to_confirm = _seed_experience(store, "要被确认的")
    to_reject = _seed_experience(store, "要被否决的")
    tools = _tools(tmp_path, store=store)

    confirmed = await _call(tools["experience_confirm"], id=to_confirm)
    rejected = await _call(tools["experience_reject"], id=to_reject)

    assert not confirmed.is_error
    assert confirmed.value["status"] == "confirmed"  # type: ignore[index]
    assert not rejected.is_error
    assert rejected.value["status"] == "rejected"  # type: ignore[index]

    again = await _call(tools["experience_confirm"], id=to_reject)
    assert again.is_error
    assert "only a candidate can be confirmed" in again.content


async def test_memory_search_never_returns_experience(tmp_path: Path) -> None:
    """`memory_search` 排除经历：一条没人确认过的经验被当成事实照做，是这个系统最坏的失败。"""
    store = MemoryStore(tmp_path / "memory.jsonl")
    store.remember("部署用 uvicorn", tags=("deploy",))
    _seed_experience(store, "部署时 uvicorn 端口被占就先杀掉旧进程")
    tools = _tools(tmp_path, store=store)

    outcome = await _call(tools["memory_search"], query="部署 uvicorn 端口")

    assert outcome.value["count"] == 1  # type: ignore[index]
    assert "杀掉旧进程" not in outcome.content
    assert "uvicorn" in outcome.content


async def test_memory_source_never_injects_experience(tmp_path: Path) -> None:
    """System Prompt 里不出现经历——三段各自写死了自己的 kind，这是结构上的保证。

    同时钉住"只有经历时 `contribute()` 返回 None"：否则会在 system 里留下一个
    只承载空白的标题。
    """
    store = MemoryStore(tmp_path / "memory.jsonl")
    _seed_experience(store, "这条经验不该出现在系统提示里")
    source = MemorySource(store)

    source.observe("部署 uvicorn 端口冲突")

    assert source.contribute() is None

    store.remember("部署用 uvicorn", tags=("deploy",))
    block = source.contribute()
    assert block is not None
    assert "这条经验不该出现在系统提示里" not in block.body


async def test_experience_tools_expose_no_scope_and_no_status(tmp_path: Path) -> None:
    """两层结构的第一层：schema 里根本没有 `scope`，也没有 `status`。

    模型看不见的能力，它才不会去猜着用。`status` 尤其关键——可填就等于可以
    自己把候选提成已确认。
    """
    tools = _tools(tmp_path)

    for name in _EXP_TOOLS:
        fields = set(tools[name].args_model.model_fields)
        assert "scope" not in fields, name
        assert "status" not in fields or name == "experience_list", name
        assert "session_id" not in fields, name
        assert "evidence" not in fields, name


async def test_experience_tools_reject_out_of_scope_ids(tmp_path: Path) -> None:
    """越权与不存在的说法必须不同：前者是 bug，后者是模型该换个 id。"""
    store = MemoryStore(tmp_path / "memory.jsonl")
    foreign = store.remember(
        "别的 profile 的经验",
        scope="profile:research",
        kind="experience",
        experience=ExperienceMeta(type="solution"),
    )
    tools = _tools(tmp_path, MemoryScope(profile="default"), store=store)

    for name in ("experience_confirm", "experience_reject", "experience_forget"):
        outcome = await _call(tools[name], id=foreign.id)
        assert outcome.is_error, name
        assert outcome.content == f"memory not accessible from the current scope: {foreign.id}"

    assert store.get(foreign.id).experience.status == "candidate"  # type: ignore[union-attr]


async def test_experience_update_via_tool_does_not_change_status(tmp_path: Path) -> None:
    """工具层同样不能顺手改状态：`experience_update` 只改内容。"""
    store = MemoryStore(tmp_path / "memory.jsonl")
    memory_id = _seed_experience(store, "旧说法")
    tools = _tools(tmp_path, store=store)

    outcome = await _call(
        tools["experience_update"], id=memory_id, text="新说法", conditions="只在离线时"
    )

    assert not outcome.is_error
    record = store.get(memory_id)
    assert record.text == "新说法"
    assert record.experience is not None
    assert record.experience.status == "candidate"
    assert record.experience.conditions == ("只在离线时",)
    # 没传的维度保持原样，不能被"没传"清空。
    assert record.experience.applies_to.tools == ("shell",)


async def test_experience_forget_retires_it_everywhere(tmp_path: Path) -> None:
    """退役后两个列表都查不到，且旧经验不会因为退役而复活。"""
    store = MemoryStore(tmp_path / "memory.jsonl")
    memory_id = _seed_experience(store)
    tools = _tools(tmp_path, store=store)

    outcome = await _call(tools["experience_forget"], id=memory_id)

    assert not outcome.is_error
    assert store.experiences() == []
    assert store.experiences(status="all") == []
    assert memory_id in store.retired()
