"""`AGENTS.md` 加载器的契约测试。

守四件事，每一件坏掉都不报错、只是"模型突然不懂这个项目了"：

1. **层级**：从 cwd 往上找，越近的排在越后面（越具体）；
2. **预算**：超了先丢外层，并且**说出来**——静默少一半约定和静默少一半历史一样坏；
3. **时效**：每轮开头重读（用户改完就该生效），但不会每步都变 system；
4. **接线**：装配层真的把它挂上了，而不只是一个 class 躺在仓库里。
"""

from __future__ import annotations

from pathlib import Path

from fakes.fake_llm import FakeLlm, text_stream
from universal_agent.agent.context.builder.agents_md import AgentsMdSource
from universal_agent.agent.intelligence.routing.registry import LlmRegistry, ModelSelection
from universal_agent.platform.bootstrap.application import Runtime
from universal_agent.platform.configuration.config import Settings

SELECTION = ModelSelection(provider="fake", model="m")


def settings_for(tmp_path: Path) -> Settings:
    data = tmp_path / ".ua"
    return Settings(
        workspace=tmp_path,
        data_dir=data,
        skills_dir=data / "skills",
        memory_file=data / "memory.jsonl",
    )


# —— 层级与优先级 ——


def test_reads_the_nearest_file(tmp_path: Path) -> None:
    (tmp_path / "AGENTS.md").write_text("先读 ARCHITECTURE.md。\n", encoding="utf-8")
    block = AgentsMdSource(tmp_path).contribute()

    assert block is not None
    assert block.title == "项目约定（AGENTS.md）"
    assert "先读 ARCHITECTURE.md" in block.body


def test_walks_up_and_puts_the_nearest_last(tmp_path: Path) -> None:
    """外层是兜底、内层是特例——所以内层必须出现在后面。"""
    (tmp_path / "AGENTS.md").write_text("外层：用 ruff。\n", encoding="utf-8")
    nested = tmp_path / "src" / "pkg"
    nested.mkdir(parents=True)
    (nested / "AGENTS.md").write_text("内层：这里的测试跑 pytest -x。\n", encoding="utf-8")

    block = AgentsMdSource(nested).contribute()

    assert block is not None
    assert block.body.index("外层：用 ruff") < block.body.index("内层：这里的测试")
    # 短路径，不是一长串绝对路径。
    assert "### ../../AGENTS.md" in block.body
    assert "### AGENTS.md" in block.body


def test_agents_md_wins_over_claude_md_in_the_same_directory(tmp_path: Path) -> None:
    (tmp_path / "AGENTS.md").write_text("AGENTS 的内容\n", encoding="utf-8")
    (tmp_path / "CLAUDE.md").write_text("CLAUDE 的内容\n", encoding="utf-8")

    block = AgentsMdSource(tmp_path).contribute()

    assert block is not None
    assert "AGENTS 的内容" in block.body
    assert "CLAUDE 的内容" not in block.body


def test_claude_md_is_used_when_agents_md_is_absent(tmp_path: Path) -> None:
    (tmp_path / "CLAUDE.md").write_text("只有 CLAUDE.md\n", encoding="utf-8")
    block = AgentsMdSource(tmp_path).contribute()

    assert block is not None
    assert "只有 CLAUDE.md" in block.body
    assert block.title == "项目约定（CLAUDE.md）"


def test_missing_file_contributes_nothing(tmp_path: Path) -> None:
    """没有约定不是错误：装配层不需要为"这个项目没写 AGENTS.md"加分支。"""
    assert AgentsMdSource(tmp_path).contribute() is None


def test_empty_file_contributes_nothing(tmp_path: Path) -> None:
    (tmp_path / "AGENTS.md").write_text("  \n\n", encoding="utf-8")
    assert AgentsMdSource(tmp_path).contribute() is None


# —— 预算 ——


def test_budget_drops_outer_files_and_says_so(tmp_path: Path) -> None:
    (tmp_path / "AGENTS.md").write_text("外层" * 400, encoding="utf-8")
    nested = tmp_path / "sub"
    nested.mkdir()
    (nested / "AGENTS.md").write_text("内层约定", encoding="utf-8")

    block = AgentsMdSource(nested, max_total_chars=400).contribute()

    assert block is not None
    assert "内层约定" in block.body, "近的那份必须留下"
    assert "因预算省略" in block.body, "丢了东西必须说出来"
    assert "外层外层" not in block.body


def test_single_file_is_truncated_not_dropped(tmp_path: Path) -> None:
    (tmp_path / "AGENTS.md").write_text("x" * 5_000, encoding="utf-8")
    block = AgentsMdSource(tmp_path, max_file_chars=500).contribute()

    assert block is not None
    assert len(block.body) < 800
    assert "已截断" in block.body


# —— 时效 ——


def test_refreshes_once_per_turn(tmp_path: Path) -> None:
    target = tmp_path / "AGENTS.md"
    target.write_text("第一版\n", encoding="utf-8")
    source = AgentsMdSource(tmp_path)

    assert "第一版" in (source.contribute().body if source.contribute() else "")
    target.write_text("第二版\n", encoding="utf-8")
    # 同一轮内再问一次：仍是缓存（否则一步之内 system 会自己变）。
    assert "第一版" in (source.contribute().body if source.contribute() else "")

    source.observe("下一轮")
    refreshed = source.contribute()
    assert refreshed is not None and "第二版" in refreshed.body


# —— 接线 ——


async def test_runtime_puts_agents_md_into_the_system_prompt(tmp_path: Path) -> None:
    """最要紧的一条：它必须真的出现在请求里，而不是只被 import 过。"""
    (tmp_path / "AGENTS.md").write_text("本项目禁止直接改 dist/。\n", encoding="utf-8")
    fake = FakeLlm([text_stream("好的")])
    llm = LlmRegistry()
    llm.register(fake, name="fake", make_default=SELECTION)
    runtime = await Runtime.create(settings_for(tmp_path), llm=llm)
    try:
        log = await runtime.new_session()
        agent = runtime.agent(log)
        agent.send("你好")
        await agent.run_turn()

        assert "本项目禁止直接改 dist/" in fake.requests[0].messages[0].text
        assert "本项目禁止直接改 dist/" in (log.last_system_text() or "")
    finally:
        await runtime.close()
