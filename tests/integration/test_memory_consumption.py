"""四类长期记忆的**联合验收**：一条链从用户输入走到四类消费入口。

与单类测试的分工：那些证明"某一类能工作"，这个证明"四类同时在场时互不串台"。
串台才是真问题——规则被当成偏好、事实混进经历检索、经历漏进 system，三种错都
不会报错，只会让模型在不该动手的时候动手。

走**真实 Runtime**：`Runtime.create` 装配的注册表、`Agent` 的 system 组装、
`ToolExecutor` 的工具调用、`MemoryStore` 的落盘，只把模型换成脚本。这样"工具已注册"
才等于"模型真的能调到"，而不是"函数能跑"。

四类各自的期望消费方式（本文件逐条钉住）：

| 类别 | 入口 | 期望 |
|---|---|---|
| rule | system 注入 | 每轮都在，与查询无关 |
| preference | system 注入 | 每轮都在，与查询无关 |
| fact | `memory_search` | 只按查询命中，不因时间新而入 |
| experience | `experience_search` | 只 confirmed，不进 system，不进 `memory_search` |
"""

from __future__ import annotations

from pathlib import Path

from fakes.fake_llm import FakeLlm, text_stream, tool_stream
from universal_agent.agent.context.memory.providers.store import (
    AppliesTo,
    ExperienceMeta,
    MemoryStore,
    Origin,
)
from universal_agent.agent.intelligence.contracts.types import (
    LlmRequest,
    ToolResultMessage,
)
from universal_agent.agent.intelligence.routing.registry import LlmRegistry, ModelSelection
from universal_agent.extensions.capabilities.contracts.types import ToolContext
from universal_agent.platform.bootstrap.application import Runtime
from universal_agent.platform.configuration.config import Settings
from universal_agent.security.policy.permission import PermissionMode

SELECTION = ModelSelection(provider="fake", model="m")

RULE = "禁止修改 dist/ 目录下的任何文件"
PREFERENCE = "回答尽量简洁，不要长篇大论"
FACT = "部署用 uvicorn 起在 8000 端口"
EXPERIENCE = "端口被占用时先杀掉旧进程再重启服务"

# 一句与三类记忆**零词面重合**的用户输入：它不会把任何事实"顺带"注入，
# 于是"事实只能靠检索拿到"这条才有意义。
NEUTRAL_TASK = "帮我看看这个任务该怎么处理"


def _settings(tmp_path: Path) -> Settings:
    data = tmp_path / ".ua"
    return Settings(
        workspace=tmp_path,
        data_dir=data,
        skills_dir=data / "skills",
        memory_file=data / "memory.jsonl",
        permission=PermissionMode.ALLOW,
        experience_extract="off",
    )


async def _runtime(tmp_path: Path, script: list[list]) -> tuple[Runtime, FakeLlm]:
    fake = FakeLlm(script)
    registry = LlmRegistry()
    registry.register(fake, name="fake", make_default=SELECTION)
    runtime = await Runtime.create(_settings(tmp_path), llm=registry)
    return runtime, fake


async def _call(runtime: Runtime, name: str, **kwargs: object) -> object:
    tool = runtime.tools.require(name)
    return await tool.handler(ToolContext("s_probe", 0, 0), tool.args_model(**kwargs))


def _system(request: LlmRequest) -> str:
    return request.messages[0].text


def _tool_texts(request: LlmRequest) -> list[str]:
    return [message.text for message in request.messages if isinstance(message, ToolResultMessage)]


def _tool_body(text: str) -> str:
    """去掉模型可见工具结果的 [seq=N] 定位前缀，保留原始正文。"""
    prefix, sep, rest = text.partition("] ")
    return rest if prefix.startswith("[seq=") and sep else text


def _seed_experience(store: MemoryStore, text: str, *, status: str = "confirmed") -> str:
    """直接落一条经历并推到目标状态。

    生产端（发现 → 候选 → 用户确认）由 `test_experience_loop.py` 端到端守着；
    这里要验的是**消费**，用最短路径造出数据，避免把两个关注点缠在一起。
    """
    record = store.remember(
        text,
        kind="experience",
        experience=ExperienceMeta(
            type="solution",
            conditions=("端口被占用",),
            applies_to=AppliesTo(),
            origin=(Origin(session_id="s_probe", seqs=(1,), turn=0),),
        ),
    )
    if status == "confirmed":
        store.confirm_experience(record.id)
    return record.id


async def _seed_all(runtime: Runtime) -> str:
    await _call(runtime, "memory_write", text=RULE, kind="rule")
    await _call(runtime, "memory_write", text=PREFERENCE, kind="preference")
    await _call(runtime, "memory_write", text=FACT, kind="fact")
    return _seed_experience(runtime.memory, EXPERIENCE)


# ————————————————————————— 场景一：四类同时在场 —————————————————————————


async def test_four_kinds_are_consumed_through_four_distinct_paths(tmp_path: Path) -> None:
    script = [
        tool_stream(
            [
                ("c1", "memory_search", {"query": "部署 uvicorn 端口"}),
                ("c2", "experience_search", {"query": "部署端口被占用了怎么办"}),
            ]
        ),
        text_stream("好了"),
    ]
    runtime, fake = await _runtime(tmp_path, script)
    try:
        experience_id = await _seed_all(runtime)

        log = await runtime.new_session(title="四类联合")
        agent = runtime.agent(log)
        agent.send(NEUTRAL_TASK)
        await agent.run_turn()

        # ① 规则与偏好自动注入，与查询无关。
        system = _system(fake.requests[0])
        assert RULE in system
        assert PREFERENCE in system
        # ② 经历不进 system——候选、已确认都一样。
        assert EXPERIENCE not in system
        # ③ 事实这一轮没命中查询，所以也不在：注入是检索式，不是"最近几条"。
        assert FACT not in system

        # ④ 两个检索工具各返回各的类别。
        tool_texts = _tool_texts(fake.requests[1])
        assert len(tool_texts) == 2
        memories, experiences = tool_texts[0], tool_texts[1]

        assert "[fact]" in memories and FACT in memories
        assert "experience" not in memories and EXPERIENCE not in memories

        assert experience_id in experiences
        assert "confirmed" in experiences and EXPERIENCE in experiences
        assert "[fact]" not in experiences and FACT not in experiences
    finally:
        await runtime.close()


# ————————————————————————— 场景二：候选不可消费 —————————————————————————


async def test_a_candidate_experience_is_invisible_everywhere(tmp_path: Path) -> None:
    """候选既不进 system，也进不了检索——审核闸门在消费侧的可观测形式。"""
    script = [
        tool_stream([("c1", "experience_search", {"query": "端口被占用了怎么办"})]),
        text_stream("没找到"),
    ]
    runtime, fake = await _runtime(tmp_path, script)
    try:
        candidate = _seed_experience(runtime.memory, EXPERIENCE, status="candidate")

        log = await runtime.new_session(title="候选")
        agent = runtime.agent(log)
        agent.send(NEUTRAL_TASK)
        await agent.run_turn()

        assert EXPERIENCE not in _system(fake.requests[0])
        assert _tool_body(_tool_texts(fake.requests[1])[0]) == "(no matching confirmed experience)"
        assert candidate not in _tool_texts(fake.requests[1])[0]

        # 确认之后同一个查询立刻能找到——对照组成立，说明上面不是"整个检索都没生效"。
        runtime.memory.confirm_experience(candidate)
        found = await _call(runtime, "experience_search", query="端口被占用了怎么办")
        assert EXPERIENCE in found.content  # type: ignore[attr-defined]
    finally:
        await runtime.close()


# ————————————————————————— 场景三：更新与遗忘 —————————————————————————


async def test_update_and_forget_reach_every_consumer(tmp_path: Path) -> None:
    """改一条、忘一条之后，下一轮的 system 与检索都必须反映出来。

    四种"改了但没生效"都发生过：注入侧缓存了旧列表、检索侧读了旧文件、
    更新写进了新 id、遗忘只改了内存。这条把它们一起钉住。
    """
    script = [
        tool_stream([("c1", "memory_search", {"query": "部署 uvicorn 端口"})]),
        text_stream("第一轮"),
        tool_stream([("c2", "memory_search", {"query": "部署 uvicorn 端口"})]),
        text_stream("第二轮"),
    ]
    runtime, fake = await _runtime(tmp_path, script)
    try:
        await _seed_all(runtime)
        rule_id = (await _call(runtime, "memory_search", query="dist")).value["ids"][0]  # type: ignore[index]
        fact_id = (await _call(runtime, "memory_search", query="uvicorn")).value["ids"][0]  # type: ignore[index]

        log = await runtime.new_session(title="更新")
        agent = runtime.agent(log)

        agent.send(NEUTRAL_TASK)
        await agent.run_turn()
        assert RULE in _system(fake.requests[0])
        assert FACT in _tool_texts(fake.requests[1])[0]

        await _call(runtime, "memory_update", id=rule_id, text="禁止修改 dist/ 与 build/ 目录")
        await _call(runtime, "memory_forget", id=fact_id)

        agent.send(NEUTRAL_TASK)
        await agent.run_turn()

        second = _system(fake.requests[2])
        assert "禁止修改 dist/ 与 build/ 目录" in second
        assert RULE not in second, "旧规则还在注入"
        # `[-1]` 而不是 `[0]`：请求里带的是**整段历史**，第 0 条工具结果是上一轮的。
        assert _tool_body(_tool_texts(fake.requests[3])[-1]) == "(no matching memory)"
    finally:
        await runtime.close()


# ————————————————————————— 场景四：互不串台 —————————————————————————


async def test_the_two_search_tools_never_cross_categories(tmp_path: Path) -> None:
    """同一批词打进两个入口，各自只返回自己的类别。"""
    script = [
        tool_stream(
            [
                ("c1", "memory_search", {"query": "端口 占用 部署"}),
                ("c2", "experience_search", {"query": "端口 占用 部署"}),
            ]
        ),
        text_stream("好了"),
    ]
    runtime, fake = await _runtime(tmp_path, script)
    try:
        await _seed_all(runtime)

        log = await runtime.new_session(title="串台")
        agent = runtime.agent(log)
        agent.send(NEUTRAL_TASK)
        await agent.run_turn()

        memories, experiences = _tool_texts(fake.requests[1])
        assert "[fact]" in memories
        assert "experience" not in memories
        assert "confirmed" in experiences
        assert "[fact]" not in experiences
    finally:
        await runtime.close()


async def test_experience_never_enters_the_system_prompt_after_confirmation(
    tmp_path: Path,
) -> None:
    """确认前后都不注入：经历的价值在"按需取用"，不在"每轮提醒"。"""
    script = [text_stream("第一轮"), text_stream("第二轮")]
    runtime, fake = await _runtime(tmp_path, script)
    try:
        await _call(runtime, "memory_write", text=RULE, kind="rule")
        await _call(runtime, "memory_write", text=PREFERENCE, kind="preference")
        candidate = _seed_experience(runtime.memory, EXPERIENCE, status="candidate")

        log = await runtime.new_session(title="不注入")
        agent = runtime.agent(log)

        agent.send(NEUTRAL_TASK)
        await agent.run_turn()
        assert EXPERIENCE not in _system(fake.requests[0])

        runtime.memory.confirm_experience(candidate)

        agent.send(NEUTRAL_TASK)
        await agent.run_turn()
        system = _system(fake.requests[1])
        assert EXPERIENCE not in system
        # 对照组：普通记忆照旧注入，否则"没出现"可能只是整个注入没生效。
        assert RULE in system
        assert PREFERENCE in system
    finally:
        await runtime.close()
