"""A3：`ExperienceHintSource` —— "有货可查"这句话的契约。

它要做的事只有一件：让模型知道"这里有已确认经验，去查一下"，但**不能说多**。
所以这里盯的不是"格式对不对"，而是四件一旦松动就会出事的东西：

1. **只数 confirmed**。candidate 还没经过用户点头、rejected 是用户否掉的：把它们算进
   "本工作区有 N 条"，模型就会去搜一个搜不到的东西，然后怀疑自己搜错了词。
2. **不注入正文**。正文一旦进 system 就变成"每轮必现的背景"，同时绕过 `applies_to`
   的适用范围核对与用户审核。这条用"正文里的特征词一个都不许出现"钉死。
3. **放不下就整节不出现，不截半句**。"本工作区有 5 条已确认实践经验（解" 比没有更糟：
   占着预算、还暗示经验只有一种类型。
4. **渲染必须确定**。这段文本在 system 最前面，每轮抖动一次就废掉 provider 的前缀缓存。

`contribute()` 也没有副作用可测——它不该写文件、不该改状态。测试用真 `MemoryStore`
（临时目录），不替身：这一层的价值恰恰在于"它数的是 store 真给的那批记录"。
"""

from __future__ import annotations

from pathlib import Path

from universal_agent.agent.context.experience.hint import (
    HINT_MAX_CHARS,
    TOOL_LIMIT,
    ExperienceHintSource,
)
from universal_agent.agent.context.memory.providers.scope import MemoryScope
from universal_agent.agent.context.memory.providers.store import (
    AppliesTo,
    ExperienceMeta,
    ExperienceStatus,
    MemoryStore,
    Origin,
)


def _seed(
    store: MemoryStore,
    text: str,
    *,
    exp_type: str = "solution",
    status: ExperienceStatus = "confirmed",
    tools: tuple[str, ...] = (),
    scope: str | None = None,
) -> str:
    """写一条经历并推到指定状态。返回 id。

    `remember()` 一律压成 candidate（`_make_candidate`），所以"直接造一条已确认经历"
    这条路不存在；这里走状态机，和真实链路一致。
    """
    record = store.remember(
        text,
        (),
        kind="experience",
        scope=scope,
        experience=ExperienceMeta(
            type=exp_type,  # type: ignore[arg-type]
            applies_to=AppliesTo(tools=tools),
            origin=(Origin(session_id="s_hint", seqs=(1,), turn=0),),
        ),
    )
    if status == "confirmed":
        store.confirm_experience(record.id)
    elif status == "rejected":
        store.reject_experience(record.id)
    return record.id


def _source(store: MemoryStore, **kwargs: object) -> ExperienceHintSource:
    return ExperienceHintSource(store, **kwargs)  # type: ignore[arg-type]


# ————————————————————————— 什么时候不出现 —————————————————————————


def test_no_experience_at_all_produces_no_block(tmp_path: Path) -> None:
    """ "本工作区有 0 条经验"是纯噪声：不存在就不要提。"""
    assert _source(MemoryStore(tmp_path / "memory.jsonl")).contribute() is None


def test_a_candidate_does_not_count(tmp_path: Path) -> None:
    """候选还没生效。数进去等于告诉模型"去查，有一条"——而它搜不到。"""
    store = MemoryStore(tmp_path / "memory.jsonl")
    _seed(store, "先确认文件存在再读取", status="candidate")

    assert _source(store).contribute() is None


def test_a_rejected_experience_does_not_count(tmp_path: Path) -> None:
    """用户明确否掉的更不该出现：它既不能被消费，也不该被提醒。"""
    store = MemoryStore(tmp_path / "memory.jsonl")
    _seed(store, "先确认文件存在再读取", status="rejected")

    assert _source(store).contribute() is None


def test_a_non_experience_record_does_not_count(tmp_path: Path) -> None:
    """事实与规则不是经验。`experiences()` 若退化成"所有记录"，这里会第一个响。"""
    store = MemoryStore(tmp_path / "memory.jsonl")
    store.remember("备份目录在 D:\\bak", (), kind="fact")
    store.remember("先看再改", (), kind="rule")

    assert _source(store).contribute() is None


# ————————————————————————— 出现时说什么 —————————————————————————


def test_confirmed_experiences_produce_a_count_and_a_hint(tmp_path: Path) -> None:
    store = MemoryStore(tmp_path / "memory.jsonl")
    _seed(store, "先确认文件存在再读取，缺了就先建", tools=("read_file",))
    _seed(store, "wsl 下路径要先转成 /mnt/c", exp_type="pitfall", tools=("shell",))

    block = _source(store).contribute()

    assert block is not None
    assert block.body.count("2 条") >= 1
    assert "解法 1 条" in block.body and "坑 1 条" in block.body
    assert "experience_search" in block.body
    # 工具名是"大概关于什么"的唯一线索，没有它模型无法判断与本次任务是否相关。
    assert "read_file" in block.body and "shell" in block.body


def test_the_experience_body_is_never_injected(tmp_path: Path) -> None:
    """存在性提示只报数量与领域，不报内容——正文要靠 `experience_search` 取。"""
    store = MemoryStore(tmp_path / "memory.jsonl")
    _seed(store, "在 WSL 下手动拼接 ZQX 路径一定会失败", tools=("shell",))

    block = _source(store).contribute()

    assert block is not None
    assert "ZQX" not in block.body
    assert "拼接" not in block.body


def test_the_block_keeps_a_stable_title(tmp_path: Path) -> None:
    """标题会落进 `_SOURCE_SLOTS` 对应的那一节；改名等于改 prompt 结构。"""
    store = MemoryStore(tmp_path / "memory.jsonl")
    _seed(store, "先确认文件存在再读取")

    block = _source(store).contribute()

    assert block is not None
    assert block.title == "已确认经验"


def test_the_block_respects_its_own_budget(tmp_path: Path) -> None:
    store = MemoryStore(tmp_path / "memory.jsonl")
    for index in range(12):
        _seed(store, f"经验 {index} 先确认文件存在再读取", tools=("shell",))

    block = _source(store).contribute()

    assert block is not None
    assert len(block.body) <= HINT_MAX_CHARS


# ————————————————————————— 预算 —————————————————————————


def test_a_tight_budget_falls_back_to_the_short_sentence(tmp_path: Path) -> None:
    """字数紧张时退到最短的完整句：仍然是完整句，仍然给出数量与入口。

    45 字卡在"完整句放不下、短句（41 字）放得下"之间。
    """
    store = MemoryStore(tmp_path / "memory.jsonl")
    _seed(store, "先确认文件存在再读取", tools=("read_file",))

    block = _source(store, max_chars=45).contribute()

    assert block is not None
    assert len(block.body) <= 45
    assert "1 条" in block.body and "experience_search" in block.body


def test_a_budget_below_the_short_sentence_drops_the_block_entirely(tmp_path: Path) -> None:
    """两档都放不下就整节不出现，**不截半句**。"""
    store = MemoryStore(tmp_path / "memory.jsonl")
    _seed(store, "先确认文件存在再读取", tools=("read_file",))

    assert _source(store, max_chars=10).contribute() is None


def test_there_is_no_half_sentence_at_any_budget(tmp_path: Path) -> None:
    """把预算从 1 一路放到 300：出现的每一档都必须是完整句。

    半句的危险不是难看，而是它会被当成完整信息读："本工作区有 5 条已确认实践经验（解"
    让模型以为经验只有"解"这一种。
    """
    store = MemoryStore(tmp_path / "memory.jsonl")
    _seed(store, "先确认文件存在再读取", tools=("read_file",))
    source_store = store

    for budget in range(1, 301):
        block = _source(source_store, max_chars=budget).contribute()
        if block is None:
            continue
        assert block.body.endswith("。"), (budget, block.body)
        assert len(block.body) <= budget


# ————————————————————————— 作用域 —————————————————————————


def test_only_the_visible_scope_is_counted(tmp_path: Path) -> None:
    """别的 profile 的经验不能算进"本工作区有 N 条"：数了就会搜不到。"""
    store = MemoryStore(tmp_path / "memory.jsonl")
    _seed(store, "先确认文件存在再读取")
    _seed(store, "别处的经验也要算进去吗", scope="profile:other")

    block = _source(store, scope=MemoryScope(profile="default")).contribute()

    assert block is not None
    assert "1 条" in block.body and "2 条" not in block.body


def test_the_profile_is_re_read_on_every_turn(tmp_path: Path) -> None:
    """`MemoryScope.profile` 每轮被覆写：source 若在构造期缓存可见集合，换身份后
    提示会继续按旧身份计数——这正是隔离漏洞的表现形式。"""
    store = MemoryStore(tmp_path / "memory.jsonl")
    _seed(store, "先确认文件存在再读取", scope="profile:other")
    scope = MemoryScope(profile="default")
    source = _source(store, scope=scope)

    assert source.contribute() is None

    scope.profile = "other"
    block = source.contribute()

    assert block is not None and "1 条" in block.body


# ————————————————————————— 确定性 —————————————————————————


def test_two_renders_of_the_same_store_are_byte_identical(tmp_path: Path) -> None:
    """system 前缀缓存的全部前提：同样的输入必须产出同样的字节。"""
    store = MemoryStore(tmp_path / "memory.jsonl")
    for index in range(6):
        _seed(store, f"经验 {index}", tools=("shell", "read_file", "write_file"))

    source = _source(store)
    first = source.contribute()
    second = source.contribute()

    assert first is not None and second is not None
    assert first.body == second.body


def test_tools_are_ranked_by_count_then_by_name(tmp_path: Path) -> None:
    """次数降序、同次数按名字升序：不做第二关键字的话，同分项的顺序取决于插入顺序。"""
    store = MemoryStore(tmp_path / "memory.jsonl")
    _seed(store, "经验一", tools=("shell", "adb"))
    _seed(store, "经验二", tools=("shell", "read_file"))
    _seed(store, "经验三", tools=("shell", "adb"))

    block = _source(store).contribute()

    assert block is not None
    assert "shell、adb、read_file" in block.body


def test_the_tool_list_is_capped(tmp_path: Path) -> None:
    """点太多工具名，这句话就从提示变成清单，反而挤掉真正有信息量的部分。"""
    store = MemoryStore(tmp_path / "memory.jsonl")
    _seed(store, "经验一", tools=("a_tool", "b_tool", "c_tool", "d_tool", "e_tool"))

    block = _source(store).contribute()

    assert block is not None
    assert "a_tool、b_tool、c_tool" in block.body
    assert "d_tool" not in block.body and "e_tool" not in block.body
    assert TOOL_LIMIT == 3


def test_type_labels_are_always_in_the_fixed_order(tmp_path: Path) -> None:
    """按固定枚举顺序数，不按出现顺序：否则同一集合两次渲染可能给出不同文本。"""
    store = MemoryStore(tmp_path / "memory.jsonl")
    _seed(store, "坑一", exp_type="pitfall")
    _seed(store, "流程一", exp_type="procedure")
    _seed(store, "解法一", exp_type="solution")

    block = _source(store).contribute()

    assert block is not None
    assert block.body.index("解法") < block.body.index("流程") < block.body.index("坑")
