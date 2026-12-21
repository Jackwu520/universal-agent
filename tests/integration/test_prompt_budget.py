"""system 的分段预算：五部分记账、按优先级降级、注入侧上限。

这个文件守的是四类**不会自己报错**的坏法：

1. **额度算错**：`max_chars` 小的时候 system 额度反而比总预算大，"统一预算"变成
   "system 优先"；或者额度小于硬规则本身，于是规则被当成可裁的。
2. **降级顺序错**：从某一端删，删掉的是规则或者关键约束，而日志里一切正常。
3. **降级不可见**：模型看到的内容和配置里写的不一样，却没有任何地方记录。
4. **记账只算一个容器**：当前任务横跨 system 与消息列表，只算一边就永远算不对。

`_RULES_TEXT` 那几条断言特意用了**逐字**比较而不是 `in`：降级最坏的形态就是"看起来
还在、其实被砍了一半"。
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from fakes.fake_llm import FakeLlm, text_stream
from universal_agent.agent import loop as loop_module
from universal_agent.agent.loop import (
    Agent,
    AgentConfig,
    _annotate_tool_result_seq,
)
from universal_agent.bootstrap.application import build_default_tools
from universal_agent.context.agents_md import AgentsMdSource
from universal_agent.context.builder import ContextBuilder
from universal_agent.context.compact import (
    SECTION_DECISIONS,
    SECTION_UNFINISHED,
    SUMMARY_MARK,
    compress_summary,
)
from universal_agent.kernel.clock import FrozenClock
from universal_agent.kernel.ids import new_session_id
from universal_agent.memory.store import (
    MemorySource,
    MemoryStore,
)
from universal_agent.model import prompt as prompt_module
from universal_agent.model.prompt import (
    IDENTITY,
    MEMORY_FACT_HEAD,
    PREFERENCE_HEAD,
    PRIORITY_FACTS,
    PRIORITY_HARD,
    PRIORITY_PREFERENCE,
    RULES,
    ContextSource,
    PromptBuilder,
    PromptContext,
    SourceBlock,
    has_critical_rule,
    is_critical_rule,
    part_group,
    summary_inject_limit,
    system_budget_for,
)
from universal_agent.model.registry import (
    LlmRegistry,
    ModelSelection,
)
from universal_agent.model.retry import RetryPolicy
from universal_agent.model.types import (
    Message,
    SystemMessage,
    TextBlock,
    ToolResultMessage,
    UserMessage,
)
from universal_agent.security.permission import (
    PermissionMode,
    Policy,
)
from universal_agent.session.events import SessionEventType
from universal_agent.session.log import SessionLog
from universal_agent.session.store import JsonlStore
from universal_agent.tool.execution.local import (
    LocalExecution,
    Workspace,
)
from universal_agent.tool.executor import ToolExecutor
from universal_agent.tool.registry import ToolRegistry

SELECTION = ModelSelection(provider="fake", model="test-model")
START = datetime(2026, 12, 3, 12, 0, tzinfo=UTC)
_LOGGER = "universal_agent.agent.loop_support"


def _ctx(**kwargs: object) -> PromptContext:
    base = {
        "cwd": "/repo",
        "model": "test-model",
        "provider": "fake",
        "now": "2026-12-13",
        "platform": "test",
    }
    base.update(kwargs)
    return PromptContext(**base)  # type: ignore[arg-type]


def _block(title: str, body: str, name: str) -> SourceBlock:
    return SourceBlock(title=title, body=body, name=name)


class _Static(ContextSource):
    """测试用的固定来源。真装配里是 `AgentsMdSource` / `SkillSource` 这些。"""

    def __init__(self, block: SourceBlock) -> None:
        self._block = block
        self.name = block.name

    def contribute(self) -> SourceBlock | None:
        return self._block


# —— 1. 额度 ——


def test_system_budget_never_exceeds_the_total_or_starves_the_rest() -> None:
    """两道边界都要在场：比例下限不能突破总预算，也不能把非 system 侧挤成 0。"""
    for max_chars in (800, 2_000, 10_000, 50_000, 160_000, 200_000):
        budget = system_budget_for(max_chars)
        assert 0 <= budget <= max_chars, f"max_chars={max_chars} 时额度 {budget} 越界"
        # 大预算下必须给摘要和近期对话留下空间。小预算（< 800×2）本就装不下任何东西，
        # 那时额度为 0 是"别动"，不是"全删"（见 `_fit` 的第一条规则）。
        if max_chars >= 2_000:
            assert budget <= max_chars - 800, f"max_chars={max_chars} 时非 system 侧被吃光"


def test_system_budget_keeps_the_ratio_once_the_budget_is_big() -> None:
    assert system_budget_for(160_000) == 40_000
    assert system_budget_for(200_000) == 50_000
    # 10k 时 16_000 的下限必须被总预算边界的 8_500 压回来，否则额度比总预算还大。
    assert system_budget_for(10_000) == 8_500
    assert system_budget_for(2_000) == 1_200


def test_core_rules_fit_the_small_budget_configurations_used_by_tests() -> None:
    """`max_chars=2_000` 是现有测试的默认小预算：核心 + 一份小计划必须还放得下。

    这条不是凑数——如果额度算到比"规则 + 环境"还低，`_fit` 会整段不动，于是计划被
    无声地挤掉，而 `test_todo_plan_survives_compaction` 会以"计划消失"的形式变红。
    """
    budget = system_budget_for(2_000)
    core = (
        len(IDENTITY)
        + len(RULES)
        + len(
            "运行环境：\n工作目录：/repo\n平台：test\n当前时间：2026-12-13\n模型：fake/test-model"
        )
    )
    assert core < budget, "小预算下核心本身已经超额度，计划就没有位置了"
    assert budget - core >= 200


# —— 2. 五部分记账 ——


def test_all_source_sections_are_named_and_accounted() -> None:
    builder = PromptBuilder()
    prompt = builder.build(
        _ctx(
            goal_note="有一个未完成的目标（执行中）。内容用 get_goal 读。",
            plan_note="（0/2 已完成）\n- [>] 改配置\n- [ ] 跑测试",
            sources=(
                _block(
                    "项目约定（AGENTS.md）", "### AGENTS.md\n本仓库禁止直接改 dist/。", "agents_md"
                ),
                _block("已激活技能：部署", "按 build.sh 的顺序来。", "skills"),
                _block("必须遵守的规则（用户明确要求长期遵守）", "- 别动 D 盘备份", "memory"),
                _block("住宅设备", "你负责住宅设备。", "profile"),
            ),
        ),
        system_budget=system_budget_for(160_000),
    )
    keys = [part.key for part in prompt.parts]
    assert keys == [
        "identity",
        "rules",
        "env",
        "goal",
        "plan",
        "agents_md",
        "skills",
        "memory",
        "profile",
    ]
    assert prompt.degraded == ()
    for group in ("rules", "task", "memory"):
        assert prompt.group_chars(group) > 0, f"{group} 没有被记账"
    # 每节都有自己的实际字符数，供日志与断言使用。
    assert all(part.chars > 0 for part in prompt.parts)


def test_part_groups_cover_the_five_parts() -> None:
    assert part_group("identity") == "rules"
    assert part_group("rules") == "rules"
    assert part_group("extra_rules") == "rules"
    assert part_group("env") == "rules"
    assert part_group("goal") == "task"
    assert part_group("plan") == "task"
    assert part_group("memory") == "memory"
    assert part_group("agents_md") == "memory"
    assert part_group("skills") == "memory"
    assert part_group("profile") == "memory"
    # 没登记的外部来源算记忆，不能算成规则——算成规则就永远不会被裁。
    assert part_group("some_connector") == "memory"


def test_built_context_counts_task_and_history_separately() -> None:
    """同一个容器里的两件事必须分开算，否则"任务占多少"永远是猜的。"""
    system = SystemMessage(content=[TextBlock(text="sys")])
    nodes: list[tuple[int, Message]] = [(0, system)]
    for index in range(4):
        nodes.append((index * 2 + 1, UserMessage(content=[TextBlock(text="旧问题" + "x" * 100)])))
        nodes.append((index * 2 + 2, UserMessage(content=[TextBlock(text="旧回答" + "y" * 100)])))
    nodes.append((99, UserMessage(content=[TextBlock(text="当前任务" + "z" * 30)])))

    built = ContextBuilder(max_chars=160_000).build(nodes)
    assert built.task_chars > 0
    assert built.history_chars > built.task_chars
    assert built.task_chars < 200, "任务组只有一条消息，别把历史算进来"


# —— 3. 降级顺序 ——


def test_skills_degrade_before_rules() -> None:
    builder = PromptBuilder()
    prompt = builder.build(
        _ctx(sources=(_block("已激活技能：部署", "步骤。" * 800, "skills"),)),
        system_budget=system_budget_for(2_000),
    )
    assert "skills" in prompt.degraded
    text = prompt.text
    # 规则逐字完整——降级砍的是技能说明，不是规则。
    assert RULES in text
    assert "…（此处省略" in text
    assert prompt.chars <= prompt.budget + 200


def test_facts_degrade_before_rules_and_rules_memory_survives() -> None:
    """记忆的降级粒度是段落：事实整段摘掉，规则一条不砍。"""
    facts = "\n".join(f"- 第 {index} 条事实：用户偏好某种输出格式" for index in range(30))
    memory_body = (
        "必须遵守的规则（用户明确要求长期遵守）：\n- 别动 D 盘备份\n\n"
        + MEMORY_FACT_HEAD
        + "\n"
        + facts
    )
    builder = PromptBuilder()
    prompt = builder.build(
        _ctx(sources=(_block("记忆", memory_body, "memory"),)),
        system_budget=system_budget_for(2_000),
    )
    assert "memory" in prompt.degraded
    assert "别动 D 盘备份" in prompt.text, "规则段被砍了"
    assert "用户偏好某种输出格式" not in prompt.text, "事实段没让位"
    assert "（相关记忆已省略：上下文预算不足）" in prompt.text


def test_plan_is_left_alone_when_it_fits() -> None:
    plan = "（2/3 已完成；[>] 是当前正在做的那一项）\n- [x] 列目录\n- [>] 改配置\n- [ ] 跑测试"
    builder = PromptBuilder()
    prompt = builder.build(_ctx(plan_note=plan), system_budget=system_budget_for(160_000))
    assert prompt.degraded == ()
    assert plan in prompt.text


def test_plan_only_loses_completed_items() -> None:
    """计划降级只碰已完成项，并且必须说出丢了几项。"""
    rows = ["（12/14 已完成）"] + [f"- [x] 已完成项 {index}" for index in range(12)]
    rows += ["- [>] 正在改配置", "- [ ] 最后要跑测试"]
    plan = "\n".join(rows)
    builder = PromptBuilder()
    room = builder.build(_ctx()).chars + 120
    prompt = builder.build(_ctx(plan_note=plan), system_budget=room)
    assert "plan" in prompt.degraded
    # 进行中与未开始的一个字都不许动。
    assert "[>] 正在改配置" in prompt.text
    assert "[ ] 最后要跑测试" in prompt.text
    # 已完成项从尾部开始让位，并且明说条数。
    assert "已完成项 11" not in prompt.text
    assert "项已完成因预算未展开" in prompt.text


def test_plan_with_nothing_but_open_items_is_not_truncated() -> None:
    """计划里全是要做的事时，原样保留并让调用方告警，绝不砍尾。

    这里断言 `degraded` 是空的：一个字都没删却说"我压过了"，会让日志再也解释不了
    为什么请求还超预算。
    """
    rows = [f"- [>] 正在做的第 {index} 件事" for index in range(20)]
    builder = PromptBuilder()
    room = builder.build(_ctx()).chars + 60
    prompt = builder.build(_ctx(plan_note="\n".join(rows)), system_budget=room)
    assert "plan" not in prompt.degraded
    assert "- [>] 正在做的第 0 件事" in prompt.text
    assert "- [>] 正在做的第 19 件事" in prompt.text
    assert prompt.chars > prompt.budget


def test_core_is_never_truncated_even_when_the_budget_is_absurd() -> None:
    """额度比核心还小时**整体不动**：砍完照样超，只会让模型连规则都失去。"""
    builder = PromptBuilder()
    prompt = builder.build(_ctx(), system_budget=200)
    assert prompt.degraded == ()
    assert RULES in prompt.text
    assert IDENTITY in prompt.text


def test_zero_budget_means_no_limiting_not_wipe() -> None:
    builder = PromptBuilder()
    prompt = builder.build(_ctx(), system_budget=0)
    assert prompt.degraded == ()
    assert RULES in prompt.text


# —— 4. AGENTS.md：关键约束的区分与保护 ——


def test_critical_line_detection_is_conservative() -> None:
    assert is_critical_rule("禁止直接修改 dist/ 目录下的产物。")
    assert is_critical_rule("MUST NOT touch the generated files.")
    # 太短的行不判断：判错的代价大于省下的那几个字。
    assert not is_critical_rule("注意")
    assert not is_critical_rule("这是一段普通的项目背景说明。")
    assert has_critical_rule("随便写点什么。\n不要动生产配置。")
    assert not has_critical_rule("随便写点什么。\n这里讲的是目录结构。")


def test_agents_md_drops_ordinary_lines_but_keeps_constraints() -> None:
    body = "\n".join(
        [f"这是一段普通的项目说明第 {index} 行。" for index in range(20)]
        + ["禁止直接修改 dist/ 目录下的产物。"]
    )
    builder = PromptBuilder()
    prompt = builder.build(
        _ctx(sources=(_block("项目约定（AGENTS.md）", body, "agents_md"),)),
        system_budget=1_150,
    )
    assert "agents_md" in prompt.degraded
    assert "禁止直接修改 dist/ 目录下的产物。" in prompt.text, "关键约束被丢掉了"
    assert "已省略" in prompt.text
    assert "关键约束已全部保留" in prompt.text or "关键约束超出预算仍保留" in prompt.text


def test_agents_md_all_constraints_is_kept_whole_and_left_over_budget() -> None:
    """一行普通说明都没有时，宁可超预算也不截断——并且**不谎称降级过**。

    这条守的是"保守保留"的另一半：保守保留意味着"什么都没删"，所以 `degraded` 必须
    是空的。说"我压过了"而实际上一个字没少，比不压更糟——日志会再也解释不了
    为什么请求还是超预算。
    """
    body = "\n".join(
        f"禁止修改第 {index} 个目录下的任何文件，这条没有商量。" for index in range(20)
    )
    builder = PromptBuilder()
    prompt = builder.build(
        _ctx(sources=(_block("项目约定（AGENTS.md）", body, "agents_md"),)),
        system_budget=1_000,
    )
    assert prompt.degraded == ()
    assert prompt.chars > prompt.budget, "这条用例要的就是超预算"
    for index in (0, 9, 19):
        assert f"禁止修改第 {index} 个目录下的任何文件" in prompt.text


def test_agents_md_file_with_constraints_is_not_dropped_wholesale(tmp_path: Path) -> None:
    """`max_total_chars` 很小也不许整份丢掉带关键约束的文件。"""
    (tmp_path / "AGENTS.md").write_text(
        "禁止直接修改 dist/ 目录下的产物，改完先跑 build.sh。\n", encoding="utf-8"
    )
    source = AgentsMdSource(tmp_path, max_total_chars=10)
    block = source.contribute()
    assert block is not None
    assert "禁止直接修改 dist/" in block.body
    assert "含关键约束而超预算保留" in block.body


def test_agents_md_file_without_constraints_is_still_dropped(tmp_path: Path) -> None:
    """没有关键约束时，原有的"整份丢 + 明示"照旧——不能因为这次改动就永不丢。"""
    (tmp_path / "AGENTS.md").write_text("这里讲的是目录结构，一共三层。\n" * 5, encoding="utf-8")
    source = AgentsMdSource(tmp_path, max_total_chars=10)
    assert source.contribute() is None


def test_agents_md_line_duplicating_rules_is_omitted() -> None:
    """规则与项目约定重复时只留一份，并把省略的条数说出来。"""
    duplicated = RULES.splitlines()[3]
    body = f"### AGENTS.md\n{duplicated}\n本仓库禁止直接改 dist/。"
    builder = PromptBuilder()
    prompt = builder.build(
        _ctx(sources=(_block("项目约定（AGENTS.md）", body, "agents_md"),)),
        system_budget=system_budget_for(160_000),
    )
    assert prompt.text.count(duplicated.strip()) == 1, "同一行规则进了两次"
    assert "行与工作规则重复，已省略" in prompt.text


# —— 5. 摘要注入侧的上限 ——


def _summary(long: str = "") -> str:
    return (
        f"{SUMMARY_MARK}以下是更早对话的摘要，原始消息已省略。\n\n"
        "【进展】\n- 读完了配置" + long + "\n"
        "【未完成】\n- 跑完整回归\n"
        "【关键决定】\n- 预算是字符数，不是 token"
    )


def test_summary_injection_limit_shrinks_with_the_budget() -> None:
    assert summary_inject_limit(160_000) == 2_400
    assert summary_inject_limit(2_000) == 500
    assert summary_inject_limit(0) == 2_400


def test_summary_within_the_limit_is_left_alone() -> None:
    text = _summary()
    assert compress_summary(text, 10_000) == (text, False)


def test_summary_over_the_limit_keeps_decisions_and_unfinished_verbatim() -> None:
    text = _summary("细节" * 400)
    compressed, changed = compress_summary(text, 400)
    assert changed
    assert len(compressed) < len(text)
    # 前缀必须在：模型的"这不是用户刚说的话"全靠它。
    assert compressed.startswith(SUMMARY_MARK)
    # 两段关键内容逐字保留——压缩之后它们从别处再也读不到。
    assert SECTION_UNFINISHED in compressed
    assert "- 跑完整回归" in compressed
    assert SECTION_DECISIONS in compressed
    assert "- 预算是字符数，不是 token" in compressed
    assert "【进展】因上下文预算省略" in compressed


def test_summary_compression_lets_critical_sections_exceed_the_limit() -> None:
    """关键两段本身就超额度时让它们超，只摘掉【进展】。"""
    text = _summary("细节" * 400)
    compressed, _ = compress_summary(text, 60)
    assert "- 跑完整回归" in compressed
    assert "- 预算是字符数，不是 token" in compressed


# —— 6. 接进 loop 之后仍然成立 ——


class _Harness:
    """最小装配：一个 agent、一份小预算、可选的额外来源。"""

    def __init__(
        self,
        tmp_path: Path,
        *,
        max_chars: int = 160_000,
        sources: tuple[object, ...] = (),
        task: str = "你好",
        prompt_cwd: str | None = None,
    ) -> None:
        self.tmp_path = tmp_path
        self.max_chars = max_chars
        self.sources = sources
        self.task = task
        # 工作区仍是真实 tmp_path；只把写进 system 的"工作目录"描述固定成确定值，
        # 避免临时目录/用户名/盘符长度影响预算边界。
        self.prompt_cwd = prompt_cwd

    async def build(self) -> tuple[Agent, FakeLlm, SessionLog]:
        clock = FrozenClock(start=START)
        store = JsonlStore(self.tmp_path / "sessions")
        log = await SessionLog.create(
            store,
            clock,
            session_id=new_session_id(),
            cwd=self.prompt_cwd if self.prompt_cwd is not None else str(self.tmp_path),
        )
        log.user_message(self.task)
        await log.flush(durable=True)

        fake = FakeLlm([text_stream("好的")])
        llm = LlmRegistry()
        llm.register(fake, name="fake", make_default=SELECTION)
        execution = LocalExecution(Workspace(self.tmp_path))
        registry = ToolRegistry()
        registry.extend(build_default_tools(execution))
        executor = ToolExecutor(registry, Policy(mode=PermissionMode.ALLOW), clock=clock)
        agent = Agent(
            log=log,
            llm=llm,
            executor=executor,
            selection=SELECTION,
            clock=clock,
            sources=[
                _Static(item) if isinstance(item, SourceBlock) else item for item in self.sources
            ],  # type: ignore[list-item]
            config=AgentConfig(
                max_chars=self.max_chars,
                retry=RetryPolicy(max_attempts=1, base_delay=0.0, max_delay=0.0),
            ),
        )
        return agent, fake, log


@pytest.mark.asyncio
async def test_degraded_system_is_written_to_the_log_and_says_which_part(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """降级必须可审计：日志里的 system 正文变了，而且能指出是哪一节让的位。

    这条守的是"不覆盖原始配置"。降级只改**渲染出来的那一段文本**，来源对象一个字节
    都没动——同一次装配再跑一遍，读到的技能说明还是全文。
    """
    skill = _block("已激活技能：部署", "步骤。" * 3_000, "skills")
    harness = _Harness(tmp_path, max_chars=2_000, sources=(skill,))
    agent, _fake, log = await harness.build()

    with caplog.at_level(logging.WARNING, logger=_LOGGER):
        agent._messages(agent._llm.prepare(SELECTION))

    system = log.last_system_text() or ""
    assert "已激活技能：部署" in system
    assert "…（此处省略" in system, "技能说明没被压"
    assert RULES in system, "规则被压了"
    assert any("degraded to fit budget" in record.getMessage() for record in caplog.records)
    assert any("skills" in record.getMessage() for record in caplog.records)
    # 来源本身没被改：同一份 block 仍然完整。
    assert len(skill.body) == len("步骤。" * 3_000)


@pytest.mark.asyncio
async def test_degraded_system_is_not_written_twice(tmp_path: Path) -> None:
    """同样的内容不许反复写：`system/message` 是"规则什么时候变过"的凭据。"""
    skill = _block("已激活技能：部署", "步骤。" * 3_000, "skills")
    agent, _fake, log = await _Harness(tmp_path, max_chars=2_000, sources=(skill,)).build()
    spec = agent._llm.prepare(SELECTION)
    agent._messages(spec)
    before = [event for event in log.events if event.type is SessionEventType.SYSTEM_MESSAGE]
    agent._messages(spec)
    after = [event for event in log.events if event.type is SessionEventType.SYSTEM_MESSAGE]
    assert len(before) == len(after) == 1


@pytest.mark.asyncio
async def test_usage_is_logged_once_per_change_not_once_per_step(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    agent, _fake, _log = await _Harness(tmp_path, max_chars=160_000).build()
    spec = agent._llm.prepare(SELECTION)
    with caplog.at_level(logging.DEBUG, logger=_LOGGER):
        agent._messages(spec)
        first = sum(1 for r in caplog.records if "context usage:" in r.getMessage())
        agent._messages(spec)
        second = sum(1 for r in caplog.records if "context usage:" in r.getMessage())
    assert first == 1
    assert second == 1, "上下文没变却又记了一条，日志会被刷满"


@pytest.mark.asyncio
async def test_roomy_budget_degrades_nothing_and_does_not_warn(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    skill = _block("已激活技能：部署", "步骤。" * 20, "skills")
    agent, _fake, log = await _Harness(tmp_path, max_chars=160_000, sources=(skill,)).build()
    with caplog.at_level(logging.WARNING, logger=_LOGGER):
        agent._messages(agent._llm.prepare(SELECTION))
    assert not any("degraded" in record.getMessage() for record in caplog.records)
    assert not any("system prompt is" in record.getMessage() for record in caplog.records)
    assert "步骤。" * 20 in (log.last_system_text() or "")


@pytest.mark.asyncio
async def test_summary_over_limit_is_compressed_at_injection(tmp_path: Path) -> None:
    """注入侧的上限必须真的生效，且必须留着【未完成】与【关键决定】。"""
    clock = FrozenClock(start=START)
    store = JsonlStore(tmp_path / "sessions")
    log = await SessionLog.create(store, clock, session_id=new_session_id(), cwd=str(tmp_path))
    log.user_message("旧问题")
    log.assistant_message(
        __import__(
            "universal_agent.model.types", fromlist=["AssistantMessage"]
        ).AssistantMessage(content=[TextBlock(text="旧回答")])
    )
    await log.flush(durable=True)
    # 摘要按最大生成长度造：`summary_chars=1_800` 的产物在 `max_chars=2_000` 下就超了注入上限。
    log.compaction(
        "【进展】\n- " + "细节" * 900 + "\n【未完成】\n- 跑完整回归\n【关键决定】\n- 预算是字符数",
        start_seq=1,
        end_seq=1,
        before_chars=100,
    )
    await log.flush(durable=True)

    fake = FakeLlm([text_stream("好的")])
    llm = LlmRegistry()
    llm.register(fake, name="fake", make_default=SELECTION)
    execution = LocalExecution(Workspace(tmp_path))
    registry = ToolRegistry()
    registry.extend(build_default_tools(execution))
    agent = Agent(
        log=log,
        llm=llm,
        executor=ToolExecutor(registry, Policy(mode=PermissionMode.ALLOW), clock=clock),
        selection=SELECTION,
        clock=clock,
        config=AgentConfig(
            max_chars=2_000,
            retry=RetryPolicy(max_attempts=1, base_delay=0.0, max_delay=0.0),
            compaction=False,
        ),
    )

    messages = agent._messages(agent._llm.prepare(SELECTION))
    summary = messages[1]
    assert summary.text.startswith(SUMMARY_MARK)
    assert len(summary.text) <= summary_inject_limit(2_000) + 200
    assert "- 跑完整回归" in summary.text
    assert "- 预算是字符数" in summary.text
    assert "【进展】因上下文预算省略" in summary.text


def test_memory_fact_head_matches_the_store(tmp_path: Path) -> None:
    """`MEMORY_FACT_HEAD` 是跨层常量，两边必须逐字一致，否则记忆降级会失效。

    查询词必须**真的命中**那条事实：检索无命中时事实段整段不出现（A3 的改动），
    这里就无从比对段标题了。这条用例验的是"标题字面一致"，不是召回率。
    """
    store = MemoryStore(tmp_path / "memory.jsonl")
    store.remember("用户偏好简洁的输出格式", kind="fact")
    source = MemorySource(store)
    source.observe("输出格式")
    block = source.contribute()
    assert block is not None
    assert MEMORY_FACT_HEAD in block.body, "记忆源的段标题与本文件的常量不一致"
    assert MEMORY_FACT_HEAD == "相关记忆："


def test_preference_head_matches_the_store(tmp_path: Path) -> None:
    """偏好段的标题同样是跨层常量：不一致的话降级第一步就找不到切点。"""
    store = MemoryStore(tmp_path / "memory.jsonl")
    store.remember("回答尽量简洁", kind="preference")
    block = MemorySource(store).contribute()
    assert block is not None
    assert PREFERENCE_HEAD in block.body, "记忆源的段标题与本文件的常量不一致"
    assert PREFERENCE_HEAD == "用户偏好："
    assert PREFERENCE_HEAD != MEMORY_FACT_HEAD


def test_preference_is_lower_than_rules_and_higher_than_facts() -> None:
    """优先级常量本身要能读出这个次序，而不是只写在注释里。"""
    assert PRIORITY_HARD < PRIORITY_PREFERENCE
    assert PRIORITY_FACTS < PRIORITY_PREFERENCE, "偏好必须比事实晚让位"
    assert PRIORITY_PREFERENCE != PRIORITY_HARD, "偏好一旦进了硬档就再也不会被裁"


def _memory_body(facts: int, preferences: int = 0) -> str:
    """手搭一段记忆正文：规则 + 可选偏好 + 事实，顺序与 `MemorySource` 一致。"""
    parts = ["必须遵守的规则（用户明确要求长期遵守）：\n- 别动 D 盘备份"]
    if preferences:
        lines = [f"- [m_{index:08x}] 偏好第 {index} 条：简洁" for index in range(preferences)]
        parts.append(PREFERENCE_HEAD + "\n" + "\n".join(lines))
    facts_text = "\n".join(f"- 第 {index} 条事实：用户偏好某种输出格式" for index in range(facts))
    parts.append(MEMORY_FACT_HEAD + "\n" + facts_text)
    return "\n\n".join(parts)


def test_facts_degrade_before_preferences() -> None:
    """事实先让位，偏好留下：用户亲口说的习惯不该先于检索撞上的事实被丢掉。"""
    prompt = PromptBuilder().build(
        _ctx(sources=(_block("记忆", _memory_body(facts=30, preferences=3), "memory"),)),
        system_budget=system_budget_for(2_000),
    )

    assert "memory" in prompt.degraded
    assert "别动 D 盘备份" in prompt.text, "规则段被砍了"
    assert PREFERENCE_HEAD in prompt.text, "偏好段被事实挤掉了"
    assert "偏好第 0 条" in prompt.text
    assert "第 29 条事实" not in prompt.text, "事实段没让位"
    assert "（相关记忆已省略：上下文预算不足）" in prompt.text


def test_preferences_degrade_before_rules() -> None:
    """事实都丢完还放不下时，轮到偏好——但规则一条不砍。"""
    prompt = PromptBuilder().build(
        _ctx(sources=(_block("记忆", _memory_body(facts=30, preferences=40), "memory"),)),
        system_budget=system_budget_for(2_000),
    )
    assert "memory" in prompt.degraded
    assert "别动 D 盘备份" in prompt.text, "规则段被砍了"
    assert "偏好第 0 条" not in prompt.text, "偏好段没让位"
    assert "（用户偏好与相关记忆已省略：上下文预算不足）" in prompt.text


# —— 6b. 经验存在性提示（A3）——
#
# 这一节短、每轮都在、而且**不能被截半句**。三件事分开守：槽位登记（它会落到哪张桌子）、
# 整句放得下时不动它、放不下时整条换成省略说明。

_EXPERIENCE_HINT = (
    "本工作区有 5 条已确认实践经验（解法 3 条、坑 2 条），涉及 shell、read_file。"
    "执行相关任务前可用 experience_search 查一下，别只凭印象动手。"
)


def test_the_experience_hint_gets_its_own_slot_next_to_facts() -> None:
    """与事实同档，但**单独一个 key**。

    同档：它只是一句线索，没有它模型少条线索但不会做错事，而它占的正是事实那张桌子。
    单独 key：`_shrink_memory` 对记忆段是"按行删"，套在提示上就会留下半句。
    """
    assert prompt_module._SOURCE_SLOTS["experience"] == ("experience", PRIORITY_FACTS)
    assert prompt_module._SOURCE_SLOTS["memory"][0] != "experience"


def test_a_fitting_experience_hint_is_left_byte_identical() -> None:
    prompt = PromptBuilder().build(
        _ctx(sources=(_block("已确认经验", _EXPERIENCE_HINT, "experience"),)),
        system_budget=system_budget_for(160_000),
    )

    assert _EXPERIENCE_HINT in prompt.text
    assert prompt.degraded == ()


def test_an_experience_hint_that_does_not_fit_is_dropped_whole() -> None:
    """放不下就整条不出现：半句提示比没有更糟（占预算，还暗示经验只有一类）。"""
    long_hint = _EXPERIENCE_HINT + "补充说明" * 80
    prompt = PromptBuilder().build(
        _ctx(
            sources=(
                _block("必须遵守的规则（用户明确要求长期遵守）", "- 别动 D 盘备份", "memory"),
                _block("已确认经验", long_hint, "experience"),
            )
        ),
        system_budget=system_budget_for(2_000),
    )

    assert "experience" in prompt.degraded
    assert "别动 D 盘备份" in prompt.text, "规则被经验提示挤掉了"
    assert "（本节已省略：上下文预算不足）" in prompt.text
    # 一个字都不留：不能出现"本工作区有 5 条已确认实践经验（解"这种半句。
    assert "已确认实践经验" not in prompt.text


# —— 7. 降级之后到底有没有放下（P1：over_budget）——
#
# 这一组守的是"降级了 ≠ 放下了"。`degraded` 只说动过哪几节，超限说的是动完还放不
# 放得下；两者同时为真是最坏的形态——日志上一句"已适配预算"，实际请求却超了几百字。


def _constrained(lines: int) -> str:
    """只有关键约束、没有任何可删的普通说明。"""
    return "\n".join(f"禁止修改第 {i} 个目录下的任何文件，这条没有商量。" for i in range(lines))


def test_exactly_at_budget_is_not_over_but_one_more_char_is() -> None:
    """边界必须逐字对：`chars == budget` 不算超，多一个字才算。"""
    builder = PromptBuilder()
    base = builder.build(_ctx())
    at = builder.build(_ctx(), system_budget=base.chars)
    assert at.chars == base.chars
    assert at.over_budget is False
    assert at.overflow_chars == 0

    over = builder.build(_ctx(), system_budget=base.chars - 1)
    assert over.chars == base.chars, "全是硬节，额度不够时也该原样不动"
    assert over.over_budget is True
    assert over.overflow_chars == 1


def test_zero_and_negative_budget_are_not_over_budget() -> None:
    """额度为 0 是"这个概念不适用"，不是"什么都放不下"。

    判错会让 `max_chars=800`（`system_budget_for` 算出 0）每次都报预算冲突，而那里
    本来就一个字都不该动。
    """
    builder = PromptBuilder()
    for budget in (0, -1, -10_000):
        prompt = builder.build(_ctx(), system_budget=budget)
        assert prompt.budget == budget
        assert prompt.over_budget is False, f"budget={budget} 被当成了超限"
        assert prompt.overflow_chars == 0
    assert system_budget_for(800) == 0


def test_degraded_and_fitting_is_not_over_budget() -> None:
    """情况 A：降级了，也真的放下了。"""
    builder = PromptBuilder()
    prompt = builder.build(
        _ctx(sources=(_block("已激活技能：部署", "步骤。" * 800, "skills"),)),
        system_budget=1_200,
    )
    assert "skills" in prompt.degraded
    assert prompt.chars <= prompt.budget
    assert prompt.over_budget is False
    assert prompt.overflow_chars == 0


def test_degraded_but_still_over_budget_is_flagged() -> None:
    """情况 B：普通行删光了，剩下的全是要保的东西——必须明确报超。"""
    builder = PromptBuilder()
    budget = builder.build(_ctx()).chars + 400
    prompt = builder.build(
        _ctx(
            sources=(
                _block("已激活技能：部署", "步骤。" * 800, "skills"),
                _block("项目约定（AGENTS.md）", _constrained(20), "agents_md"),
            )
        ),
        system_budget=budget,
    )
    assert prompt.degraded, "这条用例要的是压过但没压下去"
    assert prompt.chars > prompt.budget
    assert prompt.over_budget is True
    assert prompt.overflow_chars == prompt.chars - prompt.budget
    assert prompt.overflow_chars > 0
    # 冲突不许靠删约束来消除。
    for index in (0, 9, 19):
        assert f"禁止修改第 {index} 个目录下的任何文件" in prompt.text


def test_over_budget_without_any_degradation_is_flagged() -> None:
    """情况 D：能砍的一节都没有，`degraded` 为空但仍然超。

    它与情况 B 必须能被区分：一个是"压过了没用"，一个是"无处可压"。只按 `degraded`
    判的旧实现会把这一态当成"正常"。
    """
    builder = PromptBuilder()
    prompt = builder.build(
        _ctx(sources=(_block("项目约定（AGENTS.md）", _constrained(20), "agents_md"),)),
        system_budget=builder.build(_ctx()).chars + 50,
    )
    assert prompt.degraded == ()
    assert prompt.chars > prompt.budget
    assert prompt.over_budget is True
    assert prompt.overflow_chars == prompt.chars - prompt.budget
    assert "禁止修改第 19 个目录下的任何文件" in prompt.text


def test_overflow_is_measured_on_the_rendered_prompt() -> None:
    """口径必须落在真正送出去的文本上，不是配置上限、也不是带 +24 的估算值。"""
    builder = PromptBuilder()
    prompt = builder.build(
        _ctx(sources=(_block("项目约定（AGENTS.md）", _constrained(12), "agents_md"),)),
        system_budget=1_150,
    )
    assert prompt.chars == len(prompt.text)
    assert prompt.chars == sum(part.chars for part in prompt.parts) + 2 * (len(prompt.parts) - 1)
    assert prompt.overflow_chars == max(0, len(prompt.text) - prompt.budget)


def test_over_budget_never_leaks_into_degraded() -> None:
    """`degraded` 只放节的 key。混进 `over_budget` 会让两件事再也分不开。"""
    builder = PromptBuilder()
    prompt = builder.build(
        _ctx(
            sources=(
                _block("已激活技能：部署", "步骤。" * 800, "skills"),
                _block("项目约定（AGENTS.md）", _constrained(20), "agents_md"),
            )
        ),
        system_budget=builder.build(_ctx()).chars + 400,
    )
    assert prompt.over_budget is True
    assert "over_budget" not in prompt.degraded
    keys = {part.key for part in prompt.parts}
    assert set(prompt.degraded) <= keys


# —— 8. 两种状态在日志里必须分得开 ——


async def test_degradation_and_conflict_are_logged_differently(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """降级成功报"已适配"，降级后仍超报"冲突"——同一句话会让人以为已经处理完了。"""
    ok = _Harness(
        tmp_path / "ok",
        max_chars=2_000,
        sources=(_block("已激活技能：部署", "步骤。" * 800, "skills"),),
    )
    agent, _fake, _log = await ok.build()
    with caplog.at_level(logging.WARNING, logger=_LOGGER):
        agent._messages(agent._llm.prepare(SELECTION))
    assert agent._last_prompt.over_budget is False
    messages = [record.getMessage() for record in caplog.records]
    assert any("degraded to fit budget" in line for line in messages)
    assert not any("budget conflict" in line for line in messages)

    caplog.clear()
    bad = _Harness(
        tmp_path / "bad",
        max_chars=2_000,
        sources=(
            _block("已激活技能：部署", "步骤。" * 100, "skills"),
            _block("项目约定（AGENTS.md）", _constrained(20), "agents_md"),
        ),
    )
    agent2, _fake2, _log2 = await bad.build()
    with caplog.at_level(logging.WARNING, logger=_LOGGER):
        agent2._messages(agent2._llm.prepare(SELECTION))
    assert agent2._last_prompt.over_budget is True
    messages = [record.getMessage() for record in caplog.records]
    assert any("budget conflict" in line for line in messages)
    assert any("still over budget after degrading" in line for line in messages)
    assert not any("degraded to fit budget" in line for line in messages)


class _Toggle(ContextSource):
    """可切换内容的来源，用来验证"状态恢复后再次冲突还能重新记录"。"""

    name = "agents_md"

    def __init__(self) -> None:
        self.lines = 0

    def contribute(self) -> SourceBlock | None:
        return SourceBlock("项目约定（AGENTS.md）", _constrained(self.lines), self.name)


async def test_conflict_is_logged_once_and_again_after_it_comes_back(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """同一状态不许每步刷屏；但它恢复之后再次冲突，必须能重新记一条。

    固定与预算语义无关的运行时元数据（工作目录、平台、shell 描述）：env 节本就计入
    1200 字额度，它们随用户名/盘符/临时目录编号/平台文字长度变化，会让 `lines=4`
    这档"明显未超限"在不同机器上漂移。文件工作区仍是真实 tmp_path。
    """
    caplog.clear()
    monkeypatch.setattr(
        loop_module,
        "platform_module",
        SimpleNamespace(system=lambda: "TestOS", release=lambda: "1.0"),
    )
    monkeypatch.setattr(
        loop_module,
        "detect_shell_environment",
        lambda: SimpleNamespace(describe=lambda: "Shell：test"),
    )
    source = _Toggle()
    source.lines = 30
    agent, _fake, _log = await _Harness(
        tmp_path, max_chars=2_000, sources=(source,), prompt_cwd="/workspace/demo"
    ).build()
    spec = agent._llm.prepare(SELECTION)

    def conflicts() -> int:
        return sum(1 for record in caplog.records if "budget conflict" in record.getMessage())

    with caplog.at_level(logging.WARNING, logger=_LOGGER):
        agent._messages(spec)
        assert conflicts() == 1
        agent._messages(spec)
        assert conflicts() == 1, "内容没变却又记了一条"

        source.lines = 4  # 冲突消失（4 条约束远低于预算；环境元数据已固定）
        agent._messages(spec)
        assert agent._last_prompt.over_budget is False
        assert conflicts() == 1

        source.lines = 30  # 又超了：状态变了，必须再记
        agent._messages(spec)
        assert conflicts() == 2


async def test_rules_and_task_survive_a_budget_conflict(
    tmp_path: Path,
) -> None:
    """超限可以被报出来，但不许通过删规则、任务或约束来"解决"。"""
    task = "把构建配置里的 Python 版本从 3.12 升到 3.13"
    source = _Toggle()
    source.lines = 30
    agent, _fake, _log = await _Harness(
        tmp_path, max_chars=2_000, sources=(source,), task=task
    ).build()
    messages = agent._messages(agent._llm.prepare(SELECTION))
    system = messages[0].text

    assert agent._last_prompt.over_budget is True
    assert RULES in system
    assert any(task in message.text for message in messages)
    assert "禁止修改第 0 个目录下的任何文件" in system
    assert "禁止修改第 29 个目录下的任何文件" in system


# —— 8. 只有规则时不许按字符截断（A1）——
#
# 这一组补的是一个**测试盲区**：上面所有记忆降级的用例都构造了事实段（或偏好段），
# 于是 `_shrink_memory` 总能找到切点、走"整段摘掉"的路。而当记忆节里**只有规则**时，
# 两个切点都 `find` 不到，旧代码退化到 `_shrink_tail`——按字符砍尾部。
# 实测：20 条规则、budget=1200 时只剩 6 条，末尾是一句"…（此处省略 670 字）"。
#
# 更坏的是它的**触发条件与内容无关**：同样一批规则，加一条事实之后反而全部保留。
# 也就是说"规则会不会被砍"取决于旁边有没有别的东西，这在任何配置下都说不通。


def _rules_only(count: int) -> str:
    lines = [f"- 禁止修改第 {index} 个目录下的任何文件（长期有效）" for index in range(count)]
    return "必须遵守的规则（用户明确要求长期遵守）：\n" + "\n".join(lines)


def test_rules_only_go_over_budget_instead_of_being_cut() -> None:
    """只有规则 + 小预算：整节超预算，规则逐字完整，不许出现省略标记。"""
    body = _rules_only(20)
    prompt = PromptBuilder().build(
        _ctx(sources=(_block("长期记忆", body, "memory"),)),
        system_budget=system_budget_for(2_000),
    )

    assert prompt.over_budget is True, "超限必须可见——它要进 `_report_budget_state` 的告警"
    # 一条都没被砍：首尾两条都要在，而且必须逐字完整。
    for index in range(20):
        assert f"禁止修改第 {index} 个目录下的任何文件（长期有效）" in prompt.text
    assert "…（此处省略" not in prompt.text, "规则被按字符截断了"
    assert "已省略" not in prompt.text


def test_rules_only_is_not_reported_as_degraded() -> None:
    """没降级就是没降级：`degraded` 说"动过哪几节"，这里一节都没动。"""
    prompt = PromptBuilder().build(
        _ctx(sources=(_block("长期记忆", _rules_only(20), "memory"),)),
        system_budget=system_budget_for(2_000),
    )

    assert prompt.degraded == ()
    assert prompt.overflow_chars > 0


def test_rules_survive_while_facts_still_give_way() -> None:
    """规则 + 事实：事实整段让位（这是设计），规则一条不动。"""
    facts = "\n".join(f"- 第 {index} 条事实：部署用 uvicorn" for index in range(30))
    body = _rules_only(20) + "\n\n" + MEMORY_FACT_HEAD + "\n" + facts
    prompt = PromptBuilder().build(
        _ctx(sources=(_block("长期记忆", body, "memory"),)),
        system_budget=system_budget_for(2_000),
    )

    assert "memory" in prompt.degraded
    assert "禁止修改第 0 个目录下的任何文件（长期有效）" in prompt.text
    assert "禁止修改第 19 个目录下的任何文件（长期有效）" in prompt.text
    assert "第 29 条事实" not in prompt.text, "事实段没让位"
    assert "（相关记忆已省略：上下文预算不足）" in prompt.text


def test_preference_only_degrades_by_section_not_by_char() -> None:
    """只有偏好：整段让位并留一句说明，不是砍半条偏好。"""
    lines = [f"- [m_{index:08x}] 偏好第 {index} 条：回答尽量简洁" for index in range(20)]
    body = PREFERENCE_HEAD + "\n" + "\n".join(lines)
    prompt = PromptBuilder().build(
        _ctx(sources=(_block("长期记忆", body, "memory"),)),
        system_budget=system_budget_for(2_000),
    )

    assert "偏好第 0 条" not in prompt.text
    assert "用户偏好与相关记忆已省略" in prompt.text
    assert "…（此处省略" not in prompt.text


def test_many_rules_are_never_partially_cut_under_any_small_budget() -> None:
    """换几档小预算，结论都一样：要么全在，要么超预算，不会出现"只剩前半截"。"""
    body = _rules_only(40)
    for max_chars in (1_000, 2_000, 4_000, 8_000):
        prompt = PromptBuilder().build(
            _ctx(sources=(_block("长期记忆", body, "memory"),)),
            system_budget=system_budget_for(max_chars),
        )
        assert "…（此处省略" not in prompt.text, f"max_chars={max_chars} 时规则被截断"
        assert "禁止修改第 0 个目录下的任何文件（长期有效）" in prompt.text
        # 只要没超限，就必须一条不少；超限时也不许少。
        assert "禁止修改第 39 个目录下的任何文件（长期有效）" in prompt.text


def test_default_budget_is_unchanged() -> None:
    """默认 160k 预算下什么都不该发生：这条钉住"改动只影响小预算场景"。"""
    body = _rules_only(20)
    prompt = PromptBuilder().build(
        _ctx(sources=(_block("长期记忆", body, "memory"),)),
        system_budget=system_budget_for(160_000),
    )

    assert prompt.degraded == ()
    assert prompt.over_budget is False
    assert body in prompt.text


def test_rule_update_and_forget_are_reflected_under_pressure(tmp_path: Path) -> None:
    """预算吃紧时，更新与遗忘仍然即时生效——超限不是"冻结旧内容"的借口。"""
    store = MemoryStore(tmp_path / "memory.jsonl")
    rule = store.remember("禁止修改第 0 个目录下的任何文件（长期有效）", kind="rule")
    for index in range(1, 20):
        store.remember(f"禁止修改第 {index} 个目录下的任何文件（长期有效）", kind="rule")
    source = MemorySource(store)

    def build():  # type: ignore[no-untyped-def]
        return PromptBuilder().build(
            _ctx(sources=(_block("长期记忆", source.contribute().body, "memory"),)),  # type: ignore[union-attr]
            system_budget=system_budget_for(2_000),
        )

    store.update(rule.id, text="禁止修改第 0 个目录下的任何文件（已放宽为只读）")
    assert "已放宽为只读" in build().text

    store.forget(rule.id)
    after = build().text
    assert "已放宽为只读" not in after
    assert "禁止修改第 1 个目录下的任何文件（长期有效）" in after


@pytest.mark.asyncio
async def test_rebind_keeps_tool_discovery_services(tmp_path: Path) -> None:
    """rebind 换每轮 services 时不能丢掉 Agent 自持的 tool_load/tool_discover。

    否则 model 想用 experience_write 等按需工具时会先 tool_load，而 handler 报
    "未装配"，经验写入卡在工具发现而非 span 校验。
    """
    agent, _fake, _log = await _Harness(tmp_path).build()
    assert callable(agent._services.get("tool_load"))
    assert callable(agent._services.get("tool_discover"))

    # 模拟装配层传入每轮 services（memory/attachments 等），不带发现服务。
    memory, attachments = object(), object()
    agent.rebind(services={"memory": memory, "attachments": attachments})
    assert agent._services["memory"] is memory
    assert agent._services["attachments"] is attachments
    assert callable(agent._services.get("tool_load")), "rebind 后 tool_load 服务丢失"
    assert callable(agent._services.get("tool_discover")), "rebind 后 tool_discover 服务丢失"


def test_tool_result_seq_is_visible_to_model_without_mutating_log() -> None:
    """工具结果要带可引用的 seq，且重复折叠不能叠加前缀。

    经验写入要求至少一条本轮证据，模型此前看不到工具结果的事件序号，只能猜
    turn/start 这类非法事件。定位前缀只加在模型可见副本上，日志正文保持原样。
    """
    original = ToolResultMessage(
        tool_call_id="call_1", content=[TextBlock(text="项目代号：XR-EXP-CLEAN-42")]
    )
    seq, annotated = _annotate_tool_result_seq((33, original))
    assert seq == 33
    assert annotated.text == "[seq=33] 项目代号：XR-EXP-CLEAN-42"
    assert original.text == "项目代号：XR-EXP-CLEAN-42", "不得改写日志里的原始消息"

    _, again = _annotate_tool_result_seq((33, annotated))
    assert again.text == "[seq=33] 项目代号：XR-EXP-CLEAN-42", "重复折叠叠加了前缀"

    user = (3, UserMessage(content=[TextBlock(text="hi")]))
    assert _annotate_tool_result_seq(user) is user
