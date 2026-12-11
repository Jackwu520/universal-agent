"""Skill：可被激活的指令包。

与"工具"的区别必须一开始就分清，否则会长成一个包含 20 个 `if skill == ...` 的怪物：

- **Tool 是能力**：模型通过 function call 显式调用，有参数、有返回值。
- **Skill 是知识**：一段写给人（模型）看的流程说明，激活后进入 system prompt，
  让模型知道"这类任务该怎么做、该用哪些工具、有哪些项目约定"。

所以 Skill 不执行代码，它改变的是模型的行为方式。这也是为什么它必须是**指令**而不是脚本：
用户能读、能改、能 diff，才谈得上"可维护"。

格式（SKILL.md）：

    ---
    name: coding
    description: 修改代码时的工程约定
    when: 代码, 重构, bug
    tools: read_file, edit_file, shell
    ---
    这里是给模型看的完整说明……
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from fnmatch import fnmatchcase
from pathlib import Path

from universal_agent.agent.intelligence.prompting.prompt import ContextSource, SourceBlock
from universal_agent.agent.kernel.exceptions.errors import AgentError, ErrorCode

_NAME = re.compile(r"^[a-z][a-z0-9-]{1,63}$")


class SkillError(AgentError):
    code = ErrorCode.SKILL_INVALID


@dataclass(frozen=True, slots=True)
class Skill:
    name: str
    description: str
    instructions: str
    when: tuple[str, ...] = ()
    tools: tuple[str, ...] = ()
    path: Path | None = None

    def matches(self, text: str) -> bool:
        lowered = text.lower()
        return any(keyword.lower() in lowered for keyword in self.when)


@dataclass(slots=True)
class _Frontmatter:
    values: dict[str, str] = field(default_factory=dict)


def parse_skill_markdown(source: str, *, origin: Path | None = None) -> Skill:
    """解析 SKILL.md。frontmatter 只支持 `key: value` 与逗号分隔列表。

    **不支持完整 YAML** 是刻意的：引入 PyYAML 只为解析 6 个键不值得，
    而"半吊子 YAML"比明确的小格式更危险（用户会以为 `|` 多行块能用）。
    需要多行说明时写在 frontmatter 之后的正文里——那里本来就是自由文本。
    """
    text = source.lstrip("\ufeff")
    if not text.startswith("---"):
        raise SkillError(f"skill markdown must start with frontmatter: {origin}")
    parts = text.split("---", 2)
    if len(parts) < 3:
        raise SkillError(f"unterminated frontmatter: {origin}")
    raw_meta, body = parts[1], parts[2].strip()
    meta = _parse_frontmatter(raw_meta, origin)

    name = meta.get("name", "").strip()
    if not _NAME.match(name):
        raise SkillError(
            f"invalid skill name {name!r} (expect ^[a-z][a-z0-9-]{{1,63}}$)",
            details={"origin": str(origin)},
        )
    description = meta.get("description", "").strip()
    if not description:
        raise SkillError(f"skill {name} has no description")
    if not body:
        raise SkillError(f"skill {name} has no instructions")

    return Skill(
        name=name,
        description=description,
        instructions=body,
        when=_split_list(meta.get("when", "")),
        tools=_split_list(meta.get("tools", "")),
        path=origin,
    )


def _parse_frontmatter(raw: str, origin: Path | None) -> dict[str, str]:
    values: dict[str, str] = {}
    for line in raw.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if ":" not in stripped:
            raise SkillError(f"bad frontmatter line {stripped!r}", details={"origin": str(origin)})
        key, _, value = stripped.partition(":")
        values[key.strip().lower()] = value.strip().strip('"').strip("'")
    return values


def _split_list(value: str) -> tuple[str, ...]:
    if not value:
        return ()
    if value.startswith("[") and value.endswith("]"):
        value = value[1:-1]
    return tuple(item.strip() for item in value.split(",") if item.strip())


@dataclass(frozen=True, slots=True)
class SkillLoadError:
    """一份没能加载的 SKILL.md，带着路径与原因。

    为什么加载失败**不再直接抛**：一个从网上下载的技能格式不对（name 带大写、
    description 用了 `|` 多行块），抛错的后果是整个智能体起不来——用户看到的是
    "双击图标什么也没发生"，真正的原因却藏在一行缩进里。
    失败必须**可见**（API 与 UI 都列出来），但不该是致命的。
    """

    path: Path
    message: str


class SkillRegistry:
    def __init__(
        self,
        skills: list[Skill] | None = None,
        *,
        errors: tuple[SkillLoadError, ...] = (),
        root: Path | None = None,
    ) -> None:
        self._skills: dict[str, Skill] = {skill.name: skill for skill in (skills or [])}
        self._errors = tuple(errors)
        self._root = Path(root) if root is not None else None

    @classmethod
    def load_dir(cls, root: str | Path) -> SkillRegistry:
        """加载 `<root>/<skill>/SKILL.md`。

        坏文件跳过并记进 `errors`，**不让整个运行时起不来**；同名技能只留先加载的
        那个，后一个记为错误——静默覆盖会让"我明明改了这个技能"变成一次考古。
        """
        base = Path(root)
        if not base.exists():
            return cls(root=base)
        skills: list[Skill] = []
        errors: list[SkillLoadError] = []
        for path in sorted(base.glob("*/SKILL.md")):
            try:
                skill = parse_skill_markdown(path.read_text(encoding="utf-8"), origin=path)
            except (SkillError, OSError, UnicodeDecodeError) as exc:
                errors.append(SkillLoadError(path=path, message=str(exc)))
                continue
            duplicate = next((other for other in skills if other.name == skill.name), None)
            if duplicate is not None:
                errors.append(
                    SkillLoadError(
                        path=path,
                        message=(
                            f"duplicate skill name {skill.name!r}; "
                            f"already loaded from {duplicate.path}"
                        ),
                    )
                )
                continue
            skills.append(skill)
        return cls(skills, errors=tuple(errors), root=base)

    @property
    def root(self) -> Path | None:
        """技能目录。安装工具靠它定位落盘位置，不用再传一份配置。"""
        return self._root

    @property
    def errors(self) -> tuple[SkillLoadError, ...]:
        return self._errors

    def add(self, skill: Skill) -> None:
        """运行时装入一个技能（安装工具用）。同名直接覆盖，因为调用方已确认过。"""
        self._skills[skill.name] = skill

    def remove(self, name: str) -> bool:
        return self._skills.pop(name, None) is not None

    @property
    def names(self) -> tuple[str, ...]:
        return tuple(sorted(self._skills))

    def get(self, name: str) -> Skill | None:
        return self._skills.get(name)

    def all(self) -> list[Skill]:
        return [self._skills[name] for name in sorted(self._skills)]

    def match(self, text: str) -> list[Skill]:
        return [skill for skill in self.all() if skill.matches(text)]

    def tool_filter(self, names: tuple[str, ...], available: list[str]) -> list[str]:
        """把技能声明的工具名（支持 glob）映射到真实工具名。"""
        if not names:
            return available
        selected = [tool for tool in available if any(fnmatchcase(tool, p) for p in names)]
        return selected


class SkillSource(ContextSource):
    """把已激活的技能注入 system prompt。

    同一轮只注入一个技能：多个技能同时激活时，两段流程说明会互相矛盾，
    模型只能二选一地遵守其中一部分，而用户看到的是"它一半照做一半没做"。
    """

    name = "skills"

    def __init__(self, registry: SkillRegistry) -> None:
        self._registry = registry
        self._active: Skill | None = None

    @property
    def active(self) -> Skill | None:
        return self._active

    def activate(self, name: str) -> Skill:
        skill = self._registry.get(name)
        if skill is None:
            raise SkillError(
                f"unknown skill: {name}", details={"known": list(self._registry.names)}
            )
        self._active = skill
        return skill

    def observe(self, text: str) -> None:
        explicit = _explicit_skill(text)
        if explicit:
            matched = self._registry.get(explicit)
            if matched is not None:
                self._active = matched
                return
        candidates = self._registry.match(text)
        # 命中多个时保留第一个（按名字排序，确定性），并在 prompt 里说明还有哪些可显式激活。
        self._active = candidates[0] if candidates else None

    def contribute(self) -> SourceBlock | None:
        if self._active is None:
            return None
        skill = self._active
        others = [name for name in self._registry.names if name != skill.name]
        hint = (
            f"\n（其它可用技能：{', '.join(others)}；需要时用 /<name> 显式激活）" if others else ""
        )
        return SourceBlock(
            title=f"已激活技能：{skill.name}\n{skill.description}",
            body=skill.instructions + hint,
        )

    def filter_tools(self, available: list[str]) -> list[str]:
        """技能声明了 `tools` 时，把工具集收窄到它。

        **算不出结果就不收窄**：工具名拼错、或者声明的工具全都不存在时，原样返回
        全部工具。理由是两种错的代价不对称——少给工具，模型会以为"我没有读写文件
        的能力"，然后开始编造结果；多给工具，最多多花几百 token。
        """
        if self._active is None or not self._active.tools:
            return available
        selected = self._registry.tool_filter(self._active.tools, available)
        return selected or available


def _explicit_skill(text: str) -> str | None:
    match = re.match(r"^\s*/([a-z][a-z0-9-]{1,63})", text)
    return match.group(1) if match else None
