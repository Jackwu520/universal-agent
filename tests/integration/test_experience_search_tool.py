"""B2：`experience_search` 作为**工具**的行为——模型真正看得见的那一层。

与 `tests/unit/test_experience_search.py` 的分工：那里验 store 的闸门，这里验
"模型读到的到底是什么"。两条都不能省——store 过滤对了但输出写成一行裸正文，
模型仍然分不清这是经验还是事实；反过来输出再漂亮，候选漏出来也是白搭。

B4（幽灵文案）也在这里收口：工具描述里承诺的能力，必须在这一层真的成立。
"""

from __future__ import annotations

import re
from pathlib import Path

from universal_agent.agent.context.memory.providers.store import (
    AppliesTo,
    ExperienceMeta,
    ExperienceStatus,
    MemoryStore,
    Origin,
    build_memory_tools,
    current_os,
)
from universal_agent.extensions.capabilities.contracts.types import (
    ToolContext,
    ToolDefinition,
    ToolOutcome,
)

_CTX = ToolContext(session_id="s_probe", turn=0, step=0)


def _tools(store: MemoryStore) -> dict[str, ToolDefinition]:
    return {tool.name: tool for tool in build_memory_tools(store)}


async def _call(tool: ToolDefinition, **kwargs: object) -> ToolOutcome:
    return await tool.handler(_CTX, tool.args_model(**kwargs))


def _seed(
    store: MemoryStore,
    text: str,
    *,
    exp_type: str = "solution",
    status: ExperienceStatus = "confirmed",
    applies: AppliesTo | None = None,
    conditions: tuple[str, ...] = (),
) -> str:
    record = store.remember(
        text,
        kind="experience",
        experience=ExperienceMeta(
            type=exp_type,  # type: ignore[arg-type]
            conditions=conditions,
            applies_to=applies or AppliesTo(),
            origin=(Origin(session_id="s_probe", seqs=(3, 4), turn=1),),
        ),
    )
    if status == "confirmed":
        store.confirm_experience(record.id)
    elif status == "rejected":
        store.reject_experience(record.id)
    return record.id


# ————————————————————————— 输出形状 —————————————————————————


async def test_result_carries_everything_needed_to_judge(tmp_path: Path) -> None:
    """一条经验要能自己回答"可信到什么程度、在什么条件下适用、从哪来的"。"""
    store = MemoryStore(tmp_path / "memory.jsonl")
    experience_id = _seed(
        store,
        "取文件之前先确认它存在；缺文件时先建再取",
        exp_type="solution",
        applies=AppliesTo(tools=("read_file",), paths=("src",)),
        conditions=("目标文件可能不存在",),
    )

    outcome = await _call(
        _tools(store)["experience_search"],
        query="读文件前要先确认存在吗",
        tools="read_file",
        paths="src/agent/loop.py",
    )

    assert not outcome.is_error
    assert f"[{experience_id}]" in outcome.content
    assert "confirmed" in outcome.content
    assert "solution" in outcome.content
    assert "取文件之前先确认它存在" in outcome.content
    assert "适用条件：目标文件可能不存在" in outcome.content
    assert "工具=read_file" in outcome.content
    assert "路径=src" in outcome.content
    assert "来源：会话 s_probe" in outcome.content
    assert outcome.value["count"] == 1  # type: ignore[index]
    assert outcome.value["ids"] == [experience_id]  # type: ignore[index]
    assert outcome.value["statuses"] == ["confirmed"]  # type: ignore[index]


async def test_result_is_compact_not_a_transcript(tmp_path: Path) -> None:
    """不要把整段历史塞给模型：一条经验的行数是有上限的。"""
    store = MemoryStore(tmp_path / "memory.jsonl")
    _seed(store, "部署失败先看日志末尾的 OOM 行", conditions=("部署失败",))

    outcome = await _call(_tools(store)["experience_search"], query="部署失败看日志")

    assert len(outcome.content.splitlines()) <= 4


# ————————————————————————— 状态与类别 —————————————————————————


async def test_candidate_and_rejected_are_invisible(tmp_path: Path) -> None:
    """审核闸门的可观测形式：候选与否决在工具输出里一个字都不能出现。"""
    store = MemoryStore(tmp_path / "memory.jsonl")
    confirmed = _seed(store, "部署失败先看日志末尾的 OOM 行")
    _seed(store, "部署失败先重启服务器", status="candidate")
    _seed(store, "部署失败先删掉缓存", status="rejected")

    outcome = await _call(_tools(store)["experience_search"], query="部署失败")

    assert confirmed in outcome.content
    assert "先重启服务器" not in outcome.content
    assert "先删掉缓存" not in outcome.content
    assert "candidate" not in outcome.content
    assert "rejected" not in outcome.content


async def test_no_status_argument_exists(tmp_path: Path) -> None:
    """参数里不许有 `status`：模型能选状态，就能把候选当事实用。"""
    tool = _tools(MemoryStore(tmp_path / "memory.jsonl"))["experience_search"]

    assert "status" not in tool.args_model.model_fields


async def test_facts_never_leak_in(tmp_path: Path) -> None:
    store = MemoryStore(tmp_path / "memory.jsonl")
    store.remember("部署用 uvicorn 起在 8000 端口", kind="fact")
    _seed(store, "部署失败先看日志末尾的 OOM 行")

    outcome = await _call(_tools(store)["experience_search"], query="部署")

    assert "uvicorn" not in outcome.content
    assert "OOM" in outcome.content


async def test_type_filter_reaches_the_tool(tmp_path: Path) -> None:
    store = MemoryStore(tmp_path / "memory.jsonl")
    _seed(store, "部署失败先看日志末尾的 OOM 行", exp_type="solution")
    _seed(store, "部署前先备份 dist 目录", exp_type="procedure")

    outcome = await _call(_tools(store)["experience_search"], query="部署", type="procedure")

    assert "备份 dist" in outcome.content
    assert "OOM" not in outcome.content


# ————————————————————————— 空结果与未校验 —————————————————————————


async def test_empty_result_says_so(tmp_path: Path) -> None:
    """空结果要明说，不能回一段"可能相关"的最近经验。"""
    store = MemoryStore(tmp_path / "memory.jsonl")
    _seed(store, "adb 连不上时先 adb kill-server 再重连")

    outcome = await _call(_tools(store)["experience_search"], query="把会议纪要整理成邮件")

    assert outcome.content == "(no matching confirmed experience)"
    assert outcome.value == {"count": 0, "ids": []}
    assert not outcome.is_error


async def test_missing_dimension_is_annotated(tmp_path: Path) -> None:
    """调用没给 tools，而记录里有工具条件：返回但标注未校验。"""
    store = MemoryStore(tmp_path / "memory.jsonl")
    _seed(store, "连接不上时先重启服务", applies=AppliesTo(tools=("adb",)))

    outcome = await _call(_tools(store)["experience_search"], query="连接不上重启服务")

    assert "范围未校验：工具" in outcome.content
    assert "是否适用需自己判断" in outcome.content


async def test_given_dimension_produces_no_annotation(tmp_path: Path) -> None:
    store = MemoryStore(tmp_path / "memory.jsonl")
    _seed(store, "连接不上时先重启服务", applies=AppliesTo(tools=("adb",)))

    outcome = await _call(_tools(store)["experience_search"], query="连接不上重启服务", tools="adb")

    assert "范围未校验" not in outcome.content


async def test_os_defaults_to_the_machine(tmp_path: Path) -> None:
    """`os` 留空时用本机系统：这一维服务端知道真相，不该让模型猜。"""
    store = MemoryStore(tmp_path / "memory.jsonl")
    _seed(store, "关机用 shutdown 命令", applies=AppliesTo(os=(current_os(),)))
    _seed(store, "关机用另一套命令", applies=AppliesTo(os=("plan9",)))

    outcome = await _call(_tools(store)["experience_search"], query="关机命令")

    assert "shutdown" in outcome.content
    assert "另一套命令" not in outcome.content


# ————————————————————————— 与 memory_search 的分工 —————————————————————————


async def test_memory_search_output_carries_kind(tmp_path: Path) -> None:
    """A2：三类记忆在检索结果里必须长得不一样。"""
    store = MemoryStore(tmp_path / "memory.jsonl")
    store.remember("禁止修改 dist 目录下的任何文件", kind="rule")
    store.remember("回答尽量简洁，不要长篇大论", kind="preference")
    store.remember("部署用 uvicorn 起在 8000 端口", kind="fact")

    outcome = await _call(_tools(store)["memory_search"], query="部署 dist 回答")

    assert "[rule]" in outcome.content
    assert "[preference]" in outcome.content
    assert "[fact]" in outcome.content
    # kind 出现在 id 之前：模型先认出"这是什么"，再决定要不要改它。
    for line in outcome.content.splitlines():
        assert re.match(r"^- \[(rule|preference|fact)\] \[m_[0-9a-f]+\] \(", line), line


async def test_memory_search_does_not_return_experience(tmp_path: Path) -> None:
    store = MemoryStore(tmp_path / "memory.jsonl")
    _seed(store, "部署失败先看日志末尾的 OOM 行")

    outcome = await _call(_tools(store)["memory_search"], query="部署失败 OOM")

    assert outcome.content == "(no matching memory)"
    assert outcome.value is None


async def test_the_two_tools_return_different_shapes(tmp_path: Path) -> None:
    """同一批词，两个入口给出两种形状：一个是"已知记忆"，一个是"试过的做法"。"""
    store = MemoryStore(tmp_path / "memory.jsonl")
    store.remember("部署用 uvicorn 起在 8000 端口", kind="fact")
    _seed(store, "部署失败先看日志末尾的 OOM 行")
    tools = _tools(store)

    memories = await _call(tools["memory_search"], query="部署")
    experiences = await _call(tools["experience_search"], query="部署")

    assert "[fact]" in memories.content
    assert "confirmed" not in memories.content
    assert "confirmed" in experiences.content
    assert "[fact]" not in experiences.content


# ————————————————————————— B3 / B4：文案与能力一致 —————————————————————————


async def test_description_teaches_when_to_search(tmp_path: Path) -> None:
    """B3：模型没有别的渠道知道"什么时候该查"，只能从工具描述里读到。"""
    tool = _tools(MemoryStore(tmp_path / "memory.jsonl"))["experience_search"]
    description = tool.description

    # 五种该查的情形，至少要点出可识别的关键词。
    for marker in ("类似任务", "设备", "报错", "流程", "坑"):
        assert marker in description, f"工具描述缺了「{marker}」这一类情形"
    # 反面也要写：否则模型会在每轮开场都查一次。
    assert "不要每轮都查" in description
    assert "普通闲聊" in description


async def test_description_does_not_promise_more_than_it_does(tmp_path: Path) -> None:
    """B4：描述里说"只返回 confirmed"，就必须真的只返回 confirmed。"""
    store = MemoryStore(tmp_path / "memory.jsonl")
    tool = _tools(store)["experience_search"]

    assert "只返回 confirmed" in tool.description

    _seed(store, "部署失败先重启服务器", status="candidate")
    outcome = await _call(tool, query="部署失败")

    assert outcome.value["count"] == 0  # type: ignore[index]


async def test_ghost_references_now_point_at_a_real_tool(tmp_path: Path) -> None:
    """B4：全仓提到 `experience_search` 的地方，工具必须真的存在。

    这条以前是**假的**——文案里五处引用它，而 `build_memory_tools` 里没有这个名字。
    """
    tools = _tools(MemoryStore(tmp_path / "memory.jsonl"))

    assert "experience_search" in tools
    assert "experience_search" in tools["memory_search"].description
    assert "experience_search" in tools["experience_write"].description
    assert "experience_search" in tools["experience_confirm"].description
