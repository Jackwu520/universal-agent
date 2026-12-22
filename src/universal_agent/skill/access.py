"""Skill 的按需发现、加载与资源读取工具（L0 / L1 / L2 中的 L1、L2 入口）。

- `search_skills`：在**已启用**技能的目录里按关键词本地检索（不调用模型）；
- `load_skill`：加载一个技能的 SKILL.md 正文，并登记为会话当前激活（下一轮起
  由 `SkillSource` 注入 system prompt；工具结果本身也返回正文，当前轮即可用）；
- `read_skill_resource`：按需读取技能目录内的附属资源（scripts/references/
  assets/templates 等）。

边界：

- 只对已启用技能生效：禁用后立刻不可搜索、不可加载、不可读资源（TASK-03）；
- 资源读取被钉死在**该技能自己的目录**内，拒绝 `..`、绝对路径、盘符与越界
  符号链接；不因此开放任意本地文件访问；
- 读取脚本源码只是读取数据；执行脚本必须走 shell 等受控工具，仍受现有
  ToolExecutor / Policy 权限约束——技能声明不能提升权限。
"""

from __future__ import annotations

from pathlib import PurePosixPath
from typing import Any

from pydantic import BaseModel, Field

from universal_agent.kernel.errors import ErrorCode
from universal_agent.security.permission import DangerLevel
from universal_agent.skill.skill import (
    RESOURCE_MAX_BYTES,
    SKILL_META_FILE,
    Skill,
    SkillActivations,
    SkillError,
    SkillRegistry,
)
from universal_agent.tool.types import ToolContext, ToolDefinition, ToolOutcome


class SearchSkillsArgs(BaseModel):
    query: str = Field(default="", description="关键词；留空时列出目录前几个技能")
    limit: int = Field(default=10, ge=1, le=50, description="最多返回多少条")


class LoadSkillArgs(BaseModel):
    name: str = Field(description="技能名（来自技能目录或 search_skills 结果）")


class ReadSkillResourceArgs(BaseModel):
    name: str = Field(description="技能名")
    path: str = Field(
        default="",
        description="技能目录内的相对路径（如 references/api.md）；留空则列出该技能的全部附属资源",
    )


def _enabled_skill(registry: SkillRegistry, name: str) -> Skill:
    skill = registry.get(name)
    if skill is None:
        known = ", ".join(registry.discoverable_names) or "(无)"
        raise SkillError(f"未知技能 {name!r}；当前可用：{known}")
    if not registry.is_enabled(name):
        raise SkillError(f"技能 {name!r} 已禁用，无法使用；请先在扩展管理中启用")
    return skill


def _fresh(registry: SkillRegistry, name: str) -> Skill:
    """读取前尽量从磁盘刷新（技能可能被更新，或需要压缩后重新读取）。"""
    try:
        return registry.reload(name)
    except (SkillError, OSError, UnicodeDecodeError):
        cached = registry.get(name)
        if cached is None:
            raise SkillError(f"未知技能 {name!r}") from None
        return cached


def read_skill_resource_view(registry: SkillRegistry, name: str, path: str = "") -> ToolOutcome:
    """读取已启用技能目录内的一份附属资源（工具与管理 API 共用同一套边界）。"""
    try:
        skill = _enabled_skill(registry, name)
    except SkillError as exc:
        return ToolOutcome(content=str(exc), is_error=True, code=str(ErrorCode.SKILL_INVALID))
    folder = skill.root
    if folder is None or not folder.is_dir():
        return ToolOutcome(
            content=f"技能 {skill.name!r} 没有可读取的资源目录。",
            is_error=True,
            code=str(ErrorCode.TOOL_FAILED),
        )
    raw = path.strip().replace("\\", "/")
    if not raw or raw == ".":
        resources = skill.resources
        listing = "\n".join(f"- {item}" for item in resources[:100]) or "（无附属资源）"
        extra = f"\n… 另有 {len(resources) - 100} 个文件" if len(resources) > 100 else ""
        return ToolOutcome(
            content=f"技能 {skill.name} 的附属资源：\n{listing}{extra}",
            value={"name": skill.name, "resources": list(resources)},
        )
    if raw.startswith("/") or (len(raw) > 1 and raw[1] == ":"):
        return ToolOutcome(
            content="资源路径必须是技能目录内的相对路径，不能是绝对路径或盘符路径。",
            is_error=True,
            code=str(ErrorCode.TOOL_DENIED),
        )
    pure = PurePosixPath(raw)
    if any(part == ".." for part in pure.parts):
        return ToolOutcome(
            content="资源路径不得包含 ..（技能目录是读取边界）。",
            is_error=True,
            code=str(ErrorCode.TOOL_DENIED),
        )
    if pure.as_posix() in (SKILL_META_FILE,):
        return ToolOutcome(
            content="安装清单不是技能资源，不能读取。",
            is_error=True,
            code=str(ErrorCode.TOOL_DENIED),
        )
    root_resolved = folder.resolve()
    candidate = folder.joinpath(*pure.parts)
    try:
        resolved = candidate.resolve()
    except OSError as exc:
        return ToolOutcome(
            content=f"资源路径无法解析：{exc}",
            is_error=True,
            code=str(ErrorCode.TOOL_FAILED),
        )
    if not resolved.is_relative_to(root_resolved) or resolved == root_resolved:
        return ToolOutcome(
            content="资源越界：只能读取该技能目录内的文件。",
            is_error=True,
            code=str(ErrorCode.TOOL_DENIED),
        )
    if resolved.is_dir():
        entries = sorted(
            entry.name + ("/" if entry.is_dir() else "") for entry in resolved.iterdir()
        )
        shown = entries[:100]
        suffix = f"\n… 另有 {len(entries) - 100} 项" if len(entries) > 100 else ""
        payload: dict[str, Any] = {
            "name": skill.name,
            "path": pure.as_posix(),
            "entries": shown,
        }
        return ToolOutcome(
            content=f"技能 {skill.name} 的目录 {pure.as_posix()}：\n"
            + "\n".join(f"- {name}" for name in shown)
            + suffix,
            value=payload,
        )
    if not resolved.is_file():
        return ToolOutcome(
            content=f"资源不存在：{pure.as_posix()}",
            is_error=True,
            code=str(ErrorCode.TOOL_NOT_FOUND),
        )
    size = resolved.stat().st_size
    if size > RESOURCE_MAX_BYTES:
        return ToolOutcome(
            content=(
                f"资源 {pure.as_posix()} 过大（{size} 字节 > {RESOURCE_MAX_BYTES} 字节上限），"
                "不直接读入上下文；如确需处理，请用 shell 等工具分段查看。"
            ),
            is_error=True,
            code=str(ErrorCode.TOOL_BLOCKED),
        )
    data = resolved.read_bytes()
    if b"\x00" in data:
        return ToolOutcome(
            content=(
                f"技能 {skill.name} 的资源 {pure.as_posix()} 是二进制文件（{size} 字节），"
                "不直接作为文本返回。"
            ),
            value={"name": skill.name, "path": pure.as_posix(), "size": size, "binary": True},
        )
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return ToolOutcome(
            content=(
                f"技能 {skill.name} 的资源 {pure.as_posix()} 不是 UTF-8 文本（{size} 字节），"
                "不直接返回内容。"
            ),
            value={"name": skill.name, "path": pure.as_posix(), "size": size, "binary": True},
        )
    return ToolOutcome(
        content=f"技能 {skill.name} 的资源 {pure.as_posix()}（{size} 字节）：\n---\n{text}",
        value={
            "name": skill.name,
            "path": pure.as_posix(),
            "size": size,
            "binary": False,
        },
    )


def build_skill_access_tools(
    registry: SkillRegistry,
    *,
    activations: SkillActivations | None = None,
) -> list[ToolDefinition]:
    active = activations if activations is not None else registry.active

    async def search_skills(ctx: ToolContext, args: SearchSkillsArgs) -> ToolOutcome:
        results = registry.search(args.query, limit=args.limit)
        total = len(registry.discoverable())
        if not results:
            return ToolOutcome(
                content=(
                    f"没有匹配 {args.query!r} 的已启用技能（当前共 {total} 个）。"
                    "可留空 query 查看目录，或换关键词。"
                ),
                value={"results": [], "total": total},
            )
        lines = [
            f"- {skill.name}: {' '.join(skill.description.split())[:200]}"
            + (f"（关键词：{', '.join(skill.when)}）" if skill.when else "")
            for skill in results
        ]
        return ToolOutcome(
            content=(
                f"找到 {len(results)} 个技能（共启用 {total} 个）：\n"
                + "\n".join(lines)
                + "\n需要哪个就用 load_skill(name) 加载完整说明。"
            ),
            value={"results": [skill.name for skill in results], "total": total},
        )

    async def load_skill(ctx: ToolContext, args: LoadSkillArgs) -> ToolOutcome:
        try:
            _enabled_skill(registry, args.name)
        except SkillError as exc:
            return ToolOutcome(content=str(exc), is_error=True, code=str(ErrorCode.SKILL_INVALID))
        skill = _fresh(registry, args.name)
        added, overflow = active.activate(ctx.session_id, skill.name)
        if overflow and not added:
            return ToolOutcome(
                content=(
                    f"本会话已加载技能数量已达上限，无法再加载 {skill.name!r}；"
                    "请先完成当前任务，或只保留必需的技能。"
                ),
                is_error=True,
                code=str(ErrorCode.TOOL_BLOCKED),
            )
        resource_lines = (
            "\n".join(f"- {item}" for item in skill.resources[:50])
            if skill.resources
            else "（无附属资源）"
        )
        if len(skill.resources) > 50:
            resource_lines += f"\n… 另有 {len(skill.resources) - 50} 个文件"
        note = (
            "该技能先前已加载，本轮不重复注入 system prompt。"
            if not added
            else "已登记为当前会话激活技能，后续轮次会随 system prompt 携带。"
        )
        content = (
            f"技能 {skill.name}（v{skill.version or '未标注'}）\n"
            f"说明：{skill.description}\n"
            f"{note}\n\n"
            f"{skill.instructions}\n\n"
            "附属资源（用 read_skill_resource(name, path) 按需读取，"
            "不要一次全读）：\n"
            f"{resource_lines}\n\n"
            "注意：附属脚本不会自动执行，需要时用 shell 等受控工具运行，仍受权限与审批约束。"
        )
        return ToolOutcome(
            content=content,
            value={
                "name": skill.name,
                "version": skill.version,
                "description": skill.description,
                "resources": list(skill.resources),
                "activated": added,
                "active_skills": list(active.active_for(ctx.session_id)),
            },
        )

    async def read_skill_resource(ctx: ToolContext, args: ReadSkillResourceArgs) -> ToolOutcome:
        return read_skill_resource_view(registry, args.name, args.path)

    return [
        ToolDefinition(
            name="search_skills",
            description=(
                "按关键词检索已启用的技能目录（只用本地名称/描述匹配，不调用模型）。"
                "返回技能名与简短说明；需要完整说明时再 load_skill(name)。"
            ),
            args_model=SearchSkillsArgs,
            handler=search_skills,
            danger=DangerLevel.READ,
        ),
        ToolDefinition(
            name="load_skill",
            description=(
                "加载一个已启用技能的 SKILL.md 完整说明与资源清单。按需使用，"
                "不要为了聊天而加载；加载后会随 system prompt 生效。"
            ),
            args_model=LoadSkillArgs,
            handler=load_skill,
            danger=DangerLevel.READ,
        ),
        ToolDefinition(
            name="read_skill_resource",
            description=(
                "读取已启用技能目录内的一份附属资源（scripts/references/assets/templates 等），"
                "或传入空 path 列出资源。只能读取该技能目录内文件；脚本不会自动执行。"
            ),
            args_model=ReadSkillResourceArgs,
            handler=read_skill_resource,
            danger=DangerLevel.READ,
        ),
    ]


__all__ = [
    "LoadSkillArgs",
    "ReadSkillResourceArgs",
    "SearchSkillsArgs",
    "build_skill_access_tools",
    "read_skill_resource_view",
]
