"""技能安装与容错的契约测试。

四件会静默坏掉的事：

1. **脏文件先落盘再报错**：磁盘上留下一个坏 SKILL.md，下次启动时整个智能体起不来；
2. **解析成功但不热加载**：模型说"装好了"，用户重启才发现在列表里根本没有；
3. **同名覆盖不问**：用户手写的技能被一次下载悄悄换掉；
4. **http 明文放行**：技能正文直接进 system prompt，中间人可以决定模型以后怎么做事。
"""

from __future__ import annotations

from pathlib import Path

from universal_agent.skill.install import (
    InstallSkillArgs,
    build_skill_tools,
)
from universal_agent.skill.skill import (
    SkillRegistry,
    SkillSource,
    parse_skill_markdown,
)
from universal_agent.tool.types import ToolContext

GOOD = """---
name: demo-skill
description: 演示用的技能
when: 演示, 试试
---

按这个顺序做：先看，再改，最后验证。
"""

BROKEN_NAME = """---
name: Demo_Skill
description: 名字不合规
---

正文。
"""

BROKEN_YAML = """---
name: broken-yaml
description: |
  多行块
---

正文。
"""


def _ctx() -> ToolContext:
    return ToolContext(session_id="s_test", turn=1, step=1)


def _installer(root: Path, text: str):
    """装配一个 installer，并把下载那一步换成固定内容（其余逻辑保持真实）。"""
    registry = SkillRegistry.load_dir(root)

    async def fake_fetch(url: str) -> str:
        return text

    handler = build_skill_tools(registry, fetch=fake_fetch)[0].handler
    return registry, handler


# —— 加载容错 ——


def test_broken_skill_does_not_break_loading(tmp_path: Path) -> None:
    (tmp_path / "good").mkdir()
    (tmp_path / "good" / "SKILL.md").write_text(GOOD, encoding="utf-8")
    (tmp_path / "bad").mkdir()
    (tmp_path / "bad" / "SKILL.md").write_text(BROKEN_NAME, encoding="utf-8")

    registry = SkillRegistry.load_dir(tmp_path)

    assert registry.names == ("demo-skill",)
    assert len(registry.errors) == 1
    assert "invalid skill name" in registry.errors[0].message


def test_yaml_block_is_parsed_not_rejected(tmp_path: Path) -> None:
    """标准 YAML 多行块（`description: |`）应被正确解析为多行描述，而不是崩掉。"""
    (tmp_path / "block").mkdir()
    (tmp_path / "block" / "SKILL.md").write_text(BROKEN_YAML, encoding="utf-8")

    registry = SkillRegistry.load_dir(tmp_path)

    assert registry.names == ("broken-yaml",)
    assert registry.errors == ()
    skill = registry.get("broken-yaml")
    assert skill is not None
    assert "多行块" in skill.description


def test_duplicate_name_keeps_first_and_reports(tmp_path: Path) -> None:
    for folder in ("a-first", "b-second"):
        (tmp_path / folder).mkdir()
        (tmp_path / folder / "SKILL.md").write_text(GOOD, encoding="utf-8")

    registry = SkillRegistry.load_dir(tmp_path)

    assert registry.names == ("demo-skill",)
    assert len(registry.errors) == 1
    assert "duplicate skill name" in registry.errors[0].message
    # 保留的是路径排序在前的那个，不能随机。
    assert registry.get("demo-skill") is not None
    assert registry.get("demo-skill").path.parent.name == "a-first"


# —— 安装 ——


async def test_install_writes_and_hot_loads(tmp_path: Path) -> None:
    registry, handler = _installer(tmp_path, GOOD)

    outcome = await handler(_ctx(), InstallSkillArgs(url="https://example.com/SKILL.md"))

    assert not outcome.is_error
    assert registry.names == ("demo-skill",)  # 热加载：不等重启
    installed = tmp_path / "demo-skill" / "SKILL.md"
    assert installed.read_text(encoding="utf-8") == GOOD
    assert "demo-skill" in outcome.content


async def test_bad_source_leaves_no_file(tmp_path: Path) -> None:
    _registry, handler = _installer(tmp_path, BROKEN_NAME)

    outcome = await handler(_ctx(), InstallSkillArgs(url="https://example.com/SKILL.md"))

    assert outcome.is_error
    assert not (tmp_path / "demo-skill").exists()
    # 报错要点名改哪里，不能只丢一句 invalid name。
    assert "name" in outcome.content


async def test_existing_skill_needs_overwrite(tmp_path: Path) -> None:
    (tmp_path / "demo-skill").mkdir()
    (tmp_path / "demo-skill" / "SKILL.md").write_text(GOOD, encoding="utf-8")
    registry, handler = _installer(tmp_path, GOOD)

    blocked = await handler(_ctx(), InstallSkillArgs(url="https://example.com/SKILL.md"))
    assert blocked.is_error
    assert "overwrite" in blocked.content

    allowed = await handler(
        _ctx(), InstallSkillArgs(url="https://example.com/SKILL.md", overwrite=True)
    )
    assert not allowed.is_error
    assert registry.names == ("demo-skill",)


async def test_plain_http_rejected_except_loopback(tmp_path: Path) -> None:
    _registry, handler = _installer(tmp_path, GOOD)

    denied = await handler(_ctx(), InstallSkillArgs(url="http://example.com/SKILL.md"))
    assert denied.is_error
    assert "https" in denied.content

    local = await handler(_ctx(), InstallSkillArgs(url="http://127.0.0.1:8080/SKILL.md"))
    assert not local.is_error


async def test_rename_overrides_frontmatter(tmp_path: Path) -> None:
    registry, handler = _installer(tmp_path, GOOD)

    outcome = await handler(
        _ctx(), InstallSkillArgs(url="https://example.com/SKILL.md", name="renamed")
    )

    assert not outcome.is_error
    assert registry.names == ("renamed",)
    assert (tmp_path / "renamed" / "SKILL.md").exists()


# —— 工具收窄 ——


def test_skill_source_narrows_tools() -> None:
    skill = parse_skill_markdown(
        """---
name: narrow
description: 只要文件工具
when: 窄
---

正文。
""",
        origin=Path("x/SKILL.md"),
    )
    source = SkillSource(SkillRegistry([skill]))
    available = ["read_file", "write_file", "mobile_tap"]

    # 没激活 → 一个都不动。
    assert source.filter_tools(available) == available


def test_skill_with_unknown_tool_names_falls_back(tmp_path: Path) -> None:
    """工具名拼错时不能把工具集收成空——那会让模型以为自己没有读写能力。"""
    skill = parse_skill_markdown(
        """---
name: typo
description: 工具名全是错的
when: 拼错
tools: read_flie, wrte_file
---

正文。
""",
        origin=tmp_path / "SKILL.md",
    )
    source = SkillSource(SkillRegistry([skill]))
    source.activate("typo")
    available = ["read_file", "write_file"]

    assert source.filter_tools(available) == available


def test_skill_glob_narrows_tools(tmp_path: Path) -> None:
    skill = parse_skill_markdown(
        """---
name: mobile-only
description: 只要手机工具
when: 手机
tools: mobile_*
---

正文。
""",
        origin=tmp_path / "SKILL.md",
    )
    source = SkillSource(SkillRegistry([skill]))
    source.activate("mobile-only")
    available = ["read_file", "mobile_tap", "mobile_swipe"]

    assert source.filter_tools(available) == ["mobile_tap", "mobile_swipe"]


async def test_real_fetch_failure_becomes_outcome(tmp_path: Path) -> None:
    """走真实 httpx：连不上时必须是给模型看的说明，而不是抛穿整个工具调用。

    这里刻意不注入 fetch —— 上面几条测的是校验与落盘，这条测的是网络那一层。
    """
    registry = SkillRegistry.load_dir(tmp_path)
    handler = build_skill_tools(registry)[0].handler

    outcome = await handler(_ctx(), InstallSkillArgs(url="http://127.0.0.1:9/SKILL.md"))

    assert outcome.is_error
    assert "下载失败" in outcome.content
    assert registry.names == ()
