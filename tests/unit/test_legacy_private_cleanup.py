"""UA-CLEAN-02A：三处私有旧包装清理后的契约。

- `Agent._compactor_for_spec` 已删；压缩器由 `_maybe_compact` 按
  `_effective_capability(spec)` 现造；
- `install._fetch_text` 已删；`_fetch_bytes` 与 `install_from_url` 仍是下载/安装路径；
- `skill._explicit_skill` 已删；显式技能解析统一走复数版 `_explicit_skills`。
"""

from __future__ import annotations

from pathlib import Path

from universal_agent.agent import loop as loop_module
from universal_agent.skill import install as install_module
from universal_agent.skill import skill as skill_module


def test_legacy_private_wrappers_are_removed() -> None:
    assert not hasattr(loop_module.Agent, "_compactor_for_spec")
    assert not hasattr(install_module, "_fetch_text")
    assert not hasattr(skill_module, "_explicit_skill")


def test_replacement_entry_points_remain() -> None:
    assert hasattr(loop_module.Agent, "_effective_capability")
    assert hasattr(loop_module.Agent, "_maybe_compact")
    assert callable(install_module._fetch_bytes)
    assert callable(install_module.install_from_url)
    assert callable(skill_module._explicit_skills)


def test_explicit_skills_plural_parsing() -> None:
    assert skill_module._explicit_skills("/alpha /beta 处理任务") == ["alpha", "beta"]
    assert skill_module._explicit_skills("路径里的 /alpha 不是技能") == []
    assert skill_module._explicit_skills("/alpha /alpha 去重") == ["alpha"]


async def test_install_from_url_still_uses_single_fetch_path(tmp_path: Path) -> None:
    registry = skill_module.SkillRegistry.load_dir(tmp_path / "skills")
    text = "---\nname: clean02\ndescription: 清理回归\n---\n正文。\n"

    async def fake_fetch(url: str) -> str:
        return text

    skill = await install_module.install_from_url(
        registry, "https://example.com/SKILL.md", fetch_text=fake_fetch
    )
    assert skill.name == "clean02"
    assert (tmp_path / "skills" / "clean02" / "SKILL.md").read_text(encoding="utf-8") == text
