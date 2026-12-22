"""Skill：可被激活的指令包（Agent Skills 开放规范兼容）。

与"工具"的区别必须一开始就分清，否则会长成一个包含 20 个 `if skill == ...` 的怪物：

- **Tool 是能力**：模型通过 function call 显式调用，有参数、有返回值。
- **Skill 是知识**：一段写给人（模型）看的流程说明，激活后进入 system prompt，
  让模型知道"这类任务该怎么做、该用哪些工具、有哪些项目约定"。

所以 Skill 不执行代码，它改变的是模型的行为方式。这也是为什么它必须是**指令**而不是脚本：
用户能读、能改、能 diff，才谈得上"可维护"。

格式（SKILL.md，支持标准 YAML frontmatter）：

    ---
    name: coding
    description: 修改代码时的工程约定
    when: [代码, 重构, bug]      # UniversalAgent 自定义字段（可选）
    tools: [read_file, edit_file] # UniversalAgent 自定义字段（可选）
    allowed-tools: Read Edit       # Agent Skills 标准字段（可选）
    metadata:
      version: "1.0"
    ---
    这里是给模型看的完整说明……

渐进式披露（TASK-02）：

- **L0**：常驻 system prompt 的**有界目录**（名字 + 简短描述），不含正文；
- **L1**：模型调用 `load_skill` 或用户输入 `/name` 后才加载的 SKILL.md 正文；
- **L2**：`read_skill_resource` 按需读取的技能目录内附属资源。

技能包可以带 `scripts/ references/ assets/ templates/` 等任意附属目录。脚本不会
自动执行——它是资源，执行必须经过 shell 工具、ToolExecutor 与 Policy。
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from fnmatch import fnmatchcase
from pathlib import Path
from typing import Any

from universal_agent.kernel.errors import (
    AgentError,
    ErrorCode,
)
from universal_agent.model.prompt import (
    ContextSource,
    SourceBlock,
)
from universal_agent.skill.frontmatter import FrontmatterError, parse_yaml_frontmatter

_NAME = re.compile(r"^[a-z][a-z0-9-]{1,63}$")
SKILL_META_FILE = ".ua-skill.json"

# L0 目录的有界常量：技能装得再多，常驻 system prompt 的也只有这一小段。
CATALOG_MAX_SKILLS = 40
CATALOG_MAX_CHARS = 1800
CATALOG_DESC_CHARS = 80
# 读资源时的上限：技能是说明与脚本，不是数据集。
RESOURCE_MAX_BYTES = 256 * 1024
RESOURCE_LIST_MAX = 200
ACTIVE_SKILLS_MAX = 8
_FINGERPRINT_BYTE_CAP = 64 * 1024 * 1024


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
    # —— 标准 frontmatter 元数据（Agent Skills）与包信息 ——
    version: str = ""
    license: str = ""
    compatibility: str = ""
    metadata: Mapping[str, Any] = field(default_factory=dict)
    # —— 附属资源（相对技能目录的 POSIX 路径）与安装来源 ——
    resources: tuple[str, ...] = ()
    fingerprint: str = ""
    source: str = ""
    installed_at: str = ""

    @property
    def root(self) -> Path | None:
        """技能目录（SKILL.md 所在目录）。"""
        return self.path.parent if self.path is not None else None

    def matches(self, text: str) -> bool:
        lowered = text.lower()
        return any(keyword.lower() in lowered for keyword in self.when)


def parse_skill_markdown(source: str, *, origin: Path | None = None) -> Skill:
    """解析 SKILL.md：标准 YAML frontmatter + Markdown 正文。

    支持 `description: |` / `>` 多行块、块/flow 列表、嵌套 `metadata`，
    同时兼容 UniversalAgent 自己的 `when` / `tools` 字段与 Agent Skills 的
    `allowed-tools` / `license` / `metadata` 等字段。
    """
    text = source.lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
    lines = text.split("\n")
    if not lines or lines[0].strip() != "---":
        raise SkillError(f"skill markdown must start with frontmatter: {origin}")
    end: int | None = None
    for idx in range(1, len(lines)):
        if lines[idx].strip() in ("---", "..."):
            end = idx
            break
    if end is None:
        raise SkillError(f"unterminated frontmatter: {origin}")
    raw_meta = "\n".join(lines[1:end])
    body = "\n".join(lines[end + 1 :]).strip()
    try:
        meta = parse_yaml_frontmatter(raw_meta)
    except FrontmatterError as exc:
        raise SkillError(
            f"invalid YAML frontmatter: {exc}", details={"origin": str(origin)}
        ) from exc

    raw_name = meta.get("name", "")
    name = _as_text(raw_name).strip()
    if not _NAME.match(name):
        raise SkillError(
            f"invalid skill name {name!r} (expect ^[a-z][a-z0-9-]{{1,63}}$)",
            details={"origin": str(origin)},
        )
    description = _as_text(meta.get("description", "")).strip()
    if not description:
        raise SkillError(f"skill {name} has no description")
    if not body:
        raise SkillError(f"skill {name} has no instructions")

    metadata = meta.get("metadata")
    metadata_map: Mapping[str, Any] = metadata if isinstance(metadata, Mapping) else {}
    tools = _list_field(meta.get("tools"))
    if not tools and "allowed-tools" in meta:
        # Agent Skills 的 `allowed-tools` 通常是空格分隔的字符串（如 "Read Bash"），
        # 也可能写成列表；这里两种都接受。
        raw_allowed = meta.get("allowed-tools")
        if isinstance(raw_allowed, str) and "," not in raw_allowed:
            tools = tuple(token for token in raw_allowed.split() if token)
        else:
            tools = _list_field(raw_allowed)
    version = (
        _as_text(meta.get("version", "")).strip()
        or _as_text(metadata_map.get("version", "")).strip()
    )

    return Skill(
        name=name,
        description=description,
        instructions=body,
        when=_list_field(meta.get("when")),
        tools=tools,
        path=origin,
        version=version,
        license=_as_text(meta.get("license", "")).strip(),
        compatibility=_as_text(meta.get("compatibility", "")).strip(),
        metadata=metadata_map,
    )


def _as_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    return str(value)


def _list_field(value: Any) -> tuple[str, ...]:
    """把 YAML 解析出的列表/字符串统一成元组。

    字符串沿用旧格式：逗号分隔，或 `[a,b]`；也接受纯空格分隔的 `allowed-tools`。
    """
    if value is None:
        return ()
    if isinstance(value, (list, tuple)):
        items: list[str] = []
        for item in value:
            if item is None:
                continue
            text = _as_text(item).strip()
            if text:
                items.append(text)
        return tuple(items)
    text = _as_text(value).strip()
    if not text:
        return ()
    if text.startswith("[") and text.endswith("]"):
        text = text[1:-1]
    return tuple(item.strip() for item in text.split(",") if item.strip())


@dataclass(frozen=True, slots=True)
class SkillLoadError:
    """一份没能加载的 SKILL.md，带着路径与原因。

    坏文件不致命：失败必须**可见**（API 与 UI 都列出来），但单个损坏技能不该
    让整个智能体起不来。
    """

    path: Path
    message: str


class SkillActivations:
    """按会话记录已加载（进入 L1）的技能。

    进程内状态，不落盘：技能文件本身在磁盘上，历史压缩或重启后模型可以再次
    `load_skill` 重读——不需要一份会和磁盘漂移的持久化副本。
    """

    def __init__(self) -> None:
        self._by_session: dict[str, list[str]] = {}

    def activate(self, session_id: str, name: str) -> tuple[bool, bool]:
        """返回 (是否新增, 是否超过单会话上限)。"""
        names = self._by_session.setdefault(session_id or "", [])
        if name in names:
            return False, False
        if len(names) >= ACTIVE_SKILLS_MAX:
            return False, True
        names.append(name)
        return True, False

    def active_for(self, session_id: str) -> tuple[str, ...]:
        return tuple(self._by_session.get(session_id or "", ()))

    def clear_session(self, session_id: str) -> None:
        self._by_session.pop(session_id or "", None)

    def forget(self, name: str) -> None:
        for names in self._by_session.values():
            while name in names:
                names.remove(name)

    def __contains__(self, name: str) -> bool:
        return any(name in names for names in self._by_session.values())


def read_manifest(skill_dir: Path) -> dict[str, Any]:
    """读安装清单 `.ua-skill.json`；不存在/损坏返回空字典（不致命）。"""
    path = skill_dir / SKILL_META_FILE
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def scan_resources(skill_dir: Path) -> tuple[str, ...]:
    """列出技能目录里的附属资源（不含 SKILL.md 与安装清单）。

    符号链接一律排除：技能只能读自己目录里的真实文件，不能借链接看外面。
    """
    root = skill_dir.resolve()
    found: list[str] = []
    if not skill_dir.is_dir():
        return ()
    for path in sorted(skill_dir.rglob("*")):
        if len(found) >= RESOURCE_LIST_MAX:
            break
        if not path.is_file() or path.is_symlink():
            continue
        try:
            resolved = path.resolve()
            if not resolved.is_relative_to(root):
                continue
        except OSError:
            continue
        relative = path.relative_to(skill_dir).as_posix()
        if relative in ("SKILL.md", SKILL_META_FILE):
            continue
        found.append(relative)
    return tuple(sorted(found))


def fingerprint_dir(skill_dir: Path, resources: tuple[str, ...] | None = None) -> str:
    """技能内容指纹：SKILL.md + 全部资源路径与内容。"""
    digest = hashlib.sha256()
    files = ["SKILL.md", *(resources if resources is not None else scan_resources(skill_dir))]
    budget = _FINGERPRINT_BYTE_CAP
    for relative in files:
        path = skill_dir / relative
        digest.update(relative.encode("utf-8"))
        digest.update(b"\0")
        try:
            stat = path.stat()
            digest.update(str(stat.st_size).encode("ascii"))
            if budget > 0 and not path.is_symlink():
                data = path.read_bytes()[: min(stat.st_size, budget)]
                digest.update(data)
                budget -= len(data)
        except OSError:
            digest.update(b"<missing>")
        digest.update(b"\0")
    return digest.hexdigest()


def load_skill_dir(skill_dir: str | Path) -> Skill:
    """从磁盘目录加载一个完整技能（SKILL.md + 附属资源 + 安装清单）。"""
    folder = Path(skill_dir)
    path = folder / "SKILL.md"
    try:
        source = path.read_text(encoding="utf-8")
    except UnicodeDecodeError as exc:
        raise SkillError(f"SKILL.md 不是 UTF-8 编码：{path}") from exc
    except OSError as exc:
        raise SkillError(f"读不到 SKILL.md：{path}（{exc}）") from exc
    skill = parse_skill_markdown(source, origin=path)
    manifest = read_manifest(folder)
    resources = scan_resources(folder)
    file_source = _as_text(manifest.get("source", "")).strip()
    return replace(
        skill,
        resources=resources,
        fingerprint=fingerprint_dir(folder, resources),
        source=file_source or folder.as_posix(),
        installed_at=_as_text(manifest.get("installed_at", "")).strip(),
        version=skill.version or _as_text(manifest.get("version", "")).strip(),
    )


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
        self._disabled: set[str] = set()
        self.active = SkillActivations()

    @classmethod
    def load_dir(cls, root: str | Path) -> SkillRegistry:
        """加载 `<root>/<skill>/SKILL.md` 及附属资源。

        坏文件跳过并记进 `errors`，**不让整个运行时起不来**；同名技能只留先加载的
        那个，后一个记为错误——静默覆盖会让"我明明改了这个技能"变成一次考古。
        隐藏目录（`.` 开头，例如导入暂存目录）不参与扫描。
        """
        base = Path(root)
        if not base.exists():
            return cls(root=base)
        skills: list[Skill] = []
        errors: list[SkillLoadError] = []
        for skill_dir in sorted(p for p in base.iterdir() if p.is_dir()):
            if skill_dir.name.startswith("."):
                continue
            path = skill_dir / "SKILL.md"
            if not path.exists():
                continue
            try:
                skill = load_skill_dir(skill_dir)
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

    def record_error(self, path: Path, message: str) -> None:
        self._errors = (*self._errors, SkillLoadError(path=path, message=message))

    def add(self, skill: Skill) -> None:
        """运行时装入一个技能（安装工具用）。同名直接覆盖，因为调用方已确认过。"""
        self._skills[skill.name] = skill

    def remove(self, name: str) -> bool:
        self._disabled.discard(name)
        self.active.forget(name)
        return self._skills.pop(name, None) is not None

    # —— 启停（TASK-03）：禁用的技能不进入发现目录、不可加载/读资源 ——

    def set_enabled(self, name: str, enabled: bool) -> bool:
        if name not in self._skills:
            raise KeyError(f"unknown skill {name!r}; known: {', '.join(self.names) or '(none)'}")
        existed = name not in self._disabled
        if enabled:
            self._disabled.discard(name)
        else:
            self._disabled.add(name)
            self.active.forget(name)
        return existed != enabled

    def is_enabled(self, name: str) -> bool:
        return name in self._skills and name not in self._disabled

    @property
    def disabled_names(self) -> tuple[str, ...]:
        return tuple(sorted(self._disabled & set(self._skills)))

    @property
    def names(self) -> tuple[str, ...]:
        return tuple(sorted(self._skills))

    def get(self, name: str) -> Skill | None:
        return self._skills.get(name)

    def all(self) -> list[Skill]:
        return [self._skills[name] for name in sorted(self._skills)]

    def discoverable(self) -> list[Skill]:
        """模型可见的技能（已安装且已启用）。"""
        return [skill for skill in self.all() if skill.name not in self._disabled]

    @property
    def discoverable_names(self) -> tuple[str, ...]:
        return tuple(skill.name for skill in self.discoverable())

    def reload(self, name: str) -> Skill:
        """从磁盘重读一个技能（按需加载/更新后用）。禁用状态保持不变。"""
        skill = self._skills.get(name)
        if skill is None or skill.path is None:
            raise SkillError(f"unknown skill: {name}")
        refreshed = load_skill_dir(skill.path.parent)
        if refreshed.name != name:
            raise SkillError(
                f"skill {name!r} 的 SKILL.md 改了 name（{refreshed.name!r}），拒绝热替换"
            )
        self._skills[name] = refreshed
        return refreshed

    def match(self, text: str) -> list[Skill]:
        return [skill for skill in self.discoverable() if skill.matches(text)]

    def search(self, query: str, *, limit: int = 10) -> list[Skill]:
        """按名字/描述/关键词做本地匹配（不调用模型）。空查询返回目录前 N 个。"""
        terms = [t for t in re.split(r"[\s,，]+", query.strip().lower()) if t]
        skills = self.discoverable()
        if not terms:
            return skills[:limit]
        scored: list[tuple[int, str, Skill]] = []
        for skill in skills:
            haystack = " ".join([skill.name, skill.description, *skill.when, skill.version]).lower()
            score = 0
            for term in terms:
                if term == skill.name.lower():
                    score += 10
                elif term in skill.name.lower():
                    score += 5
                if term in haystack:
                    score += 2
            if score:
                scored.append((-score, skill.name, skill))
        scored.sort()
        return [skill for _, _, skill in scored[: max(1, limit)]]

    def tool_filter(self, names: tuple[str, ...], available: list[str]) -> list[str]:
        """把技能声明的工具名（支持 glob）映射到真实工具名。"""
        if not names:
            return available
        selected = [tool for tool in available if any(fnmatchcase(tool, p) for p in names)]
        return selected


class SkillSource(ContextSource):
    """把技能按 L0 / L1 渐进式注入 system prompt。

    - **L0**：每次请求只带一带有界的技能目录（名字 + 短描述），不读正文；
    - **L1**：只有 `load_skill` 工具或 `/name` 显式激活的技能才注入 SKILL.md 正文；
    - 同一任务可同时有多个技能生效，重复加载不会重复注入。

    `when` 关键词不再自动把正文塞进 prompt（任务书 TASK-02 要求模型自主发现）：
    它只参与 `search_skills` 的匹配与 `matches()` 兼容判断。
    """

    name = "skills"

    def __init__(
        self,
        registry: SkillRegistry,
        *,
        activations: SkillActivations | None = None,
        session_id: str = "",
    ) -> None:
        self._registry = registry
        self._activations = activations if activations is not None else registry.active
        self._session_id = session_id or ""
        self._last_loaded: str | None = None

    @property
    def activations(self) -> SkillActivations:
        return self._activations

    @property
    def active_names(self) -> tuple[str, ...]:
        return tuple(
            name
            for name in self._activations.active_for(self._session_id)
            if self._registry.is_enabled(name)
        )

    @property
    def active(self) -> Skill | None:
        names = self.active_names
        if not names:
            return None
        return self._registry.get(names[-1])

    def activate(self, name: str) -> Skill:
        """激活（L1 加载）一个已启用技能。"""
        skill = self._registry.get(name)
        if skill is None:
            raise SkillError(
                f"unknown skill: {name}", details={"known": list(self._registry.names)}
            )
        if not self._registry.is_enabled(name):
            raise SkillError(f"技能 {name!r} 已禁用，无法激活")
        added, overflow = self._activations.activate(self._session_id, name)
        if overflow:
            raise SkillError(
                f"本会话已加载 {ACTIVE_SKILLS_MAX} 个技能，无法再加载 {name!r}；"
                "可先完成当前任务或减少同时加载的技能"
            )
        if added:
            self._last_loaded = name
        return skill

    # 兼容旧名：load 与 activate 语义一致
    load = activate

    def deactivate(self, name: str) -> None:
        names = list(self._activations.active_for(self._session_id))
        if name in names:
            names.remove(name)
        self._activations.clear_session(self._session_id)
        for item in names:
            self._activations.activate(self._session_id, item)

    def observe(self, text: str) -> None:
        """用户显式 `/skill-name` 仍然直接激活（可一次多个）。"""
        for name in _explicit_skills(text):
            if self._registry.is_enabled(name):
                if len(self._activations.active_for(self._session_id)) >= ACTIVE_SKILLS_MAX:
                    break
                self._activations.activate(self._session_id, name)

    def reset_task_state(self) -> None:
        """任务结束/切换时清掉本会话的激活技能：下一任务重新按需发现加载。

        技能文件在磁盘上不会丢，模型需要时仍可 `search_skills` / `load_skill` 重读；
        这里只避免旧任务加载过的正文无限期留进后续任务的 system prompt。
        """
        self._activations.clear_session(self._session_id)
        self._last_loaded = None

    def catalog_text(self) -> str:
        """L0 目录（有界）。没有可用技能返回空串。"""
        skills = self._registry.discoverable()
        if not skills:
            return ""
        lines: list[str] = []
        total = 0
        omitted = 0
        for index, skill in enumerate(skills):
            desc = " ".join(skill.description.split())
            if len(desc) > CATALOG_DESC_CHARS:
                desc = desc[: CATALOG_DESC_CHARS - 1] + "…"
            line = f"- {skill.name}: {desc}"
            if index >= CATALOG_MAX_SKILLS or total + len(line) + 1 > CATALOG_MAX_CHARS:
                omitted = len(skills) - index
                break
            lines.append(line)
            total += len(line) + 1
        if omitted:
            lines.append(
                f"（另有 {omitted} 个技能未列出；用 search_skills 按关键词检索，"
                "用 load_skill 加载完整说明）"
            )
        header = (
            "可用技能（仅目录，未加载正文）：需要时用 search_skills 检索、"
            "load_skill(name) 加载对应 SKILL.md；用户输入 /<name> 也可直接选择。"
        )
        return header + "\n" + "\n".join(lines)

    def contribute(self) -> SourceBlock | None:
        catalog = self.catalog_text()
        active_parts: list[str] = []
        for name in self.active_names:
            skill = self._registry.get(name)
            if skill is None or not self._registry.is_enabled(name):
                continue
            parts = [f"## 技能：{skill.name}"]
            parts.append(skill.instructions)
            if skill.resources:
                shown = ", ".join(skill.resources[:20])
                more = f" 等共 {len(skill.resources)} 个文件" if len(skill.resources) > 20 else ""
                parts.append(
                    f"（附属资源：{shown}{more}；需要时用 read_skill_resource(name, path) "
                    "按需读取。脚本必须通过 shell 等受控工具执行，仍受权限与审批约束。）"
                )
            active_parts.append("\n".join(parts))
        if not catalog and not active_parts:
            return None
        body = catalog if catalog else ""
        if active_parts:
            joined = "\n\n".join(active_parts)
            body = f"{body}\n\n已加载技能：\n{joined}" if body else f"已加载技能：\n{joined}"
        title = f"已加载技能：{', '.join(self.active_names)}" if self.active_names else "技能目录"
        return SourceBlock(title=title, body=body)

    def filter_tools(self, available: list[str]) -> list[str]:
        """只激活一个技能且它声明了 `tools` 时收窄工具集。

        多个技能同时生效时不收窄：一个技能的 `tools` 是用来约束它自己的流程图，
        不该把另一个技能需要的工具也剪掉。算不出结果（全不存在）也原样返回。
        """
        active = [self._registry.get(name) for name in self.active_names]
        active_skills = [skill for skill in active if skill is not None]
        if len(active_skills) != 1 or not active_skills[0].tools:
            return available
        selected = self._registry.tool_filter(active_skills[0].tools, available)
        return selected or available


_EXPLICIT = re.compile(r"(?:^|\s)/([a-z][a-z0-9-]{1,63})(?=\s|$)")


def _explicit_skills(text: str) -> list[str]:
    """提取消息开头连续出现的 `/name`（不把普通路径里的 `/` 当技能名）。"""
    found: list[str] = []
    remainder = text.lstrip()
    while remainder.startswith("/"):
        match = _EXPLICIT.match(remainder)
        if not match:
            break
        name = match.group(1)
        if name not in found:
            found.append(name)
        remainder = remainder[match.end() :].lstrip()
    return found


def _explicit_skill(text: str) -> str | None:
    """兼容旧调用：返回第一个显式技能名。"""
    names = _explicit_skills(text)
    return names[0] if names else None


__all__ = [
    "ACTIVE_SKILLS_MAX",
    "CATALOG_MAX_CHARS",
    "CATALOG_MAX_SKILLS",
    "RESOURCE_MAX_BYTES",
    "SKILL_META_FILE",
    "Skill",
    "SkillActivations",
    "SkillError",
    "SkillLoadError",
    "SkillRegistry",
    "SkillSource",
    "fingerprint_dir",
    "load_skill_dir",
    "parse_skill_markdown",
    "read_manifest",
    "scan_resources",
]
