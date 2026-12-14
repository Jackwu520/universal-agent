"""B1：`MemoryStore.search_experiences` —— 经历的检索闸门。

这一层的职责比 `search()` 重，因为经历比事实"更危险"：一条事实错了只是知道错了，
一条经历错了会让 Agent 照着错的做法动手。所以三条闸门都在这里，且都在**打分之前**：

1. **只要 confirmed**。候选未经用户裁决、否决已被用户否掉，两者都不能被消费。
   闸门写在 store 而不是 handler：`experience_search` 是唯一入口，但不是唯一调用者。
2. **适用范围是硬过滤**。一条"在 adb 上先 kill-server"的经验，在当前任务是读文件时
   被召回，模型会照做，而它做的是另一件事。
3. **空查询返回空**。返回全部 confirmed 等于把审核队列倒给模型。
"""

from __future__ import annotations

from pathlib import Path

from universal_agent.agent.context.memory.providers.scope import MemoryScope
from universal_agent.agent.context.memory.providers.store import (
    AppliesTo,
    ExperienceMeta,
    ExperienceStatus,
    MemoryStore,
    Origin,
    applies_to_gap,
)


def _seed(
    store: MemoryStore,
    text: str,
    *,
    exp_type: str = "solution",
    status: ExperienceStatus = "confirmed",
    applies: AppliesTo | None = None,
    conditions: tuple[str, ...] = (),
    tags: tuple[str, ...] = (),
) -> str:
    """写一条经历并推到指定状态。返回 id。

    `remember()` 无论如何都把新记录压成 candidate（`_make_candidate`），所以
    "创建一条已确认的经历"这条路在代码里不存在——这里也只能走状态机。
    """
    record = store.remember(
        text,
        tags,
        kind="experience",
        experience=ExperienceMeta(
            type=exp_type,  # type: ignore[arg-type]
            conditions=conditions,
            applies_to=applies or AppliesTo(),
            origin=(Origin(session_id="s_probe", seqs=(1,), turn=0),),
        ),
    )
    if status == "confirmed":
        store.confirm_experience(record.id)
    elif status == "rejected":
        store.reject_experience(record.id)
    return record.id


# ————————————————————————— 状态闸门 —————————————————————————


def test_only_confirmed_is_returned(tmp_path: Path) -> None:
    store = MemoryStore(tmp_path / "memory.jsonl")
    confirmed = _seed(store, "先确认文件存在再读取，缺了就先建")
    _seed(store, "先确认文件存在再删除", status="candidate")
    _seed(store, "先确认文件存在再覆盖", status="rejected")

    found = store.search_experiences("确认文件存在")

    assert [record.id for record in found] == [confirmed]
    assert {record.experience.status for record in found} == {"confirmed"}  # type: ignore[union-attr]


def test_candidate_becomes_visible_only_after_confirm(tmp_path: Path) -> None:
    """确认是唯一的开闸动作——这条把状态机与检索串起来。"""
    store = MemoryStore(tmp_path / "memory.jsonl")
    experience_id = _seed(store, "先确认文件存在再读取", status="candidate")

    assert store.search_experiences("确认文件存在") == []

    store.confirm_experience(experience_id)

    assert [record.id for record in store.search_experiences("确认文件存在")] == [experience_id]


def test_rejected_never_comes_back(tmp_path: Path) -> None:
    store = MemoryStore(tmp_path / "memory.jsonl")
    experience_id = _seed(store, "先确认文件存在再读取", status="candidate")
    store.reject_experience(experience_id)

    assert store.search_experiences("确认文件存在") == []


def test_forgotten_experience_disappears(tmp_path: Path) -> None:
    store = MemoryStore(tmp_path / "memory.jsonl")
    experience_id = _seed(store, "先确认文件存在再读取")
    store.forget(experience_id)

    assert store.search_experiences("确认文件存在") == []


# ————————————————————————— 相关性 —————————————————————————


def test_unrelated_experience_is_not_returned(tmp_path: Path) -> None:
    """不相关就空着。返回"最近几条 confirmed"等于让模型以为系统推荐了它。"""
    store = MemoryStore(tmp_path / "memory.jsonl")
    _seed(store, "adb 连不上时先 adb kill-server 再重连")

    assert store.search_experiences("帮我把会议纪要整理成邮件") == []


def test_empty_query_returns_nothing(tmp_path: Path) -> None:
    store = MemoryStore(tmp_path / "memory.jsonl")
    _seed(store, "先确认文件存在再读取")

    assert store.search_experiences("") == []
    assert store.search_experiences("，。") == []


def test_type_filter_narrows(tmp_path: Path) -> None:
    store = MemoryStore(tmp_path / "memory.jsonl")
    solution = _seed(store, "部署失败先看日志末尾的 OOM 行", exp_type="solution")
    _seed(store, "部署前先备份 dist 目录", exp_type="procedure")

    found = store.search_experiences("部署", exp_type="solution")

    assert [record.id for record in found] == [solution]


def test_conditions_participate_in_matching(tmp_path: Path) -> None:
    """正文写"先建再取"，条件写"目标文件不存在"——用户问的往往是后者。"""
    store = MemoryStore(tmp_path / "memory.jsonl")
    experience_id = _seed(
        store,
        "先建再取，别直接读",
        conditions=("目标文件可能不存在",),
    )

    found = store.search_experiences("目标文件不存在怎么办")

    assert [record.id for record in found] == [experience_id]


def test_limit_caps_the_result(tmp_path: Path) -> None:
    store = MemoryStore(tmp_path / "memory.jsonl")
    for index in range(5):
        _seed(store, f"部署失败时先看日志第 {index} 行")

    assert len(store.search_experiences("部署失败看日志", limit=2)) == 2


# ————————————————————————— 适用范围：硬过滤 —————————————————————————


def test_tools_mismatch_excludes(tmp_path: Path) -> None:
    store = MemoryStore(tmp_path / "memory.jsonl")
    _seed(store, "连接不上时先重启服务", applies=AppliesTo(tools=("adb",)))

    assert store.search_experiences("连接不上重启服务", tools=("read_file",)) == []
    assert len(store.search_experiences("连接不上重启服务", tools=("adb",))) == 1


def test_empty_dimension_means_unlimited(tmp_path: Path) -> None:
    """记录上这一维是空集合 = 不限，任何调用都能命中。"""
    store = MemoryStore(tmp_path / "memory.jsonl")
    experience_id = _seed(store, "连接不上时先重启服务", applies=AppliesTo())

    assert [r.id for r in store.search_experiences("连接不上重启服务", tools=("anything",))] == [
        experience_id
    ]


def test_worlds_mismatch_excludes(tmp_path: Path) -> None:
    store = MemoryStore(tmp_path / "memory.jsonl")
    _seed(store, "打开设置页先等动画结束", applies=AppliesTo(worlds=("mobile",)))

    assert store.search_experiences("打开设置页等动画", worlds=("computer",)) == []
    assert len(store.search_experiences("打开设置页等动画", worlds=("mobile",))) == 1


def test_os_mismatch_excludes(tmp_path: Path) -> None:
    store = MemoryStore(tmp_path / "memory.jsonl")
    _seed(store, "关机用 shutdown 命令", applies=AppliesTo(os=("linux",)))

    assert store.search_experiences("关机命令", os=("windows",)) == []
    assert len(store.search_experiences("关机命令", os=("linux",))) == 1


def test_paths_match_by_prefix_in_both_directions(tmp_path: Path) -> None:
    """记录存的是工作区相对前缀："src" 要能匹配 "src/agent/loop.py"，反过来也要成立。"""
    store = MemoryStore(tmp_path / "memory.jsonl")
    _seed(store, "改这里之前先跑一遍相关测试", applies=AppliesTo(paths=("src/agent",)))

    assert len(store.search_experiences("改这里之前跑测试", paths=("src/agent/loop.py",))) == 1
    assert len(store.search_experiences("改这里之前跑测试", paths=("src",))) == 1
    assert store.search_experiences("改这里之前跑测试", paths=("docs",)) == []


def test_paths_do_not_match_on_a_shared_string_prefix(tmp_path: Path) -> None:
    """ "src" 不能匹配 "src2/x"：按字符串前缀判会把两个不相干的目录算成一片。"""
    store = MemoryStore(tmp_path / "memory.jsonl")
    _seed(store, "改这里之前先跑一遍相关测试", applies=AppliesTo(paths=("src",)))

    assert store.search_experiences("改这里之前跑测试", paths=("src2/file.py",)) == []


def test_scope_is_respected(tmp_path: Path) -> None:
    store = MemoryStore(tmp_path / "memory.jsonl")
    _seed(store, "先确认文件存在再读取")
    store.remember(
        "先确认文件存在再读取（别的 profile）",
        kind="experience",
        scope="profile:research",
        experience=ExperienceMeta(
            type="solution",
            origin=(Origin(session_id="s_other", seqs=(1,)),),
        ),
    )

    visible = MemoryScope().visible
    found = store.search_experiences("确认文件存在", scopes=visible)

    assert len(found) == 1
    assert found[0].scope == "workspace"


# ————————————————————————— 与 fact 的隔离 —————————————————————————


def test_facts_are_never_returned(tmp_path: Path) -> None:
    """经历与事实共用一张表，但检索入口必须各走各的。"""
    store = MemoryStore(tmp_path / "memory.jsonl")
    store.remember("部署用 uvicorn 起在 8000 端口", kind="fact")
    _seed(store, "部署失败先看日志末尾的 OOM 行")

    found = store.search_experiences("部署")

    assert all(record.kind == "experience" for record in found)
    assert "uvicorn" not in "".join(record.text for record in found)


def test_rules_and_preferences_are_never_returned(tmp_path: Path) -> None:
    store = MemoryStore(tmp_path / "memory.jsonl")
    store.remember("部署前必须先跑测试", kind="rule")
    store.remember("部署相关的回答要简短", kind="preference")

    assert store.search_experiences("部署") == []


# ————————————————————————— 未校验维度 —————————————————————————


def test_missing_dimension_is_reported_not_assumed(tmp_path: Path) -> None:
    """记录里有工具条件、调用没给 tools：仍返回，但必须标"未校验"。"""
    store = MemoryStore(tmp_path / "memory.jsonl")
    experience_id = _seed(store, "连接不上时先重启服务", applies=AppliesTo(tools=("adb",)))

    found = store.search_experiences("连接不上重启服务")

    assert [record.id for record in found] == [experience_id]
    ok, gap = applies_to_gap(found[0].experience.applies_to, {})  # type: ignore[union-attr]
    assert ok
    assert gap == ("工具",)


def test_all_dimensions_given_means_no_gap(tmp_path: Path) -> None:
    applies = AppliesTo(tools=("adb",), worlds=("mobile",), os=("linux",), paths=("src",))
    ok, gap = applies_to_gap(
        applies,
        {"tools": ("adb",), "worlds": ("mobile",), "os": ("linux",), "paths": ("src/a.py",)},
    )

    assert ok
    assert gap == ()


def test_mismatch_wins_over_gap() -> None:
    """一维不符就整条排除，不再关心别的维度是否"未校验"。"""
    applies = AppliesTo(tools=("adb",), os=("linux",))

    ok, gap = applies_to_gap(applies, {"tools": ("read_file",)})

    assert not ok
    assert gap == ()
