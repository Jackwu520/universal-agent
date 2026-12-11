"""技能安装：让模型自己把网上的一份 SKILL.md 装进技能目录。

为什么不给模型 write_file 让它自己写：

1. **顺序不能错。** 必须是"下载 → 解析成功 → 才落盘"。直接 write_file 会先把脏文件
   落到磁盘，而一个格式不对的 SKILL.md 在旧加载器里足以让整个智能体起不来。
2. **路径不能由模型拼。** 它记住的是 `.ua/skills/<name>/SKILL.md`，但 `skills_dir`
   可以被 `UA_SKILLS_DIR` 指到别处。拼错的表现是"装好了"但列表里没有。
3. **装完必须热加载。** 只写文件不更新注册表，用户得重启才看得见，而模型会声称成功。

安全边界：

- 只允许 https（环回地址除外）。技能正文会整段进入 system prompt，明文传输等于把
  "谁能改写模型的长期行为"交给了路径上的任何人。
- 大小上限 `MAX_BYTES`。技能是指令不是数据集，超过这个量级的多半是别的东西。
- `danger=WRITE`：装一个技能是持久副作用，会进审批。
"""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable
from dataclasses import replace
from urllib.parse import urlparse

import httpx
from pydantic import BaseModel, Field

from universal_agent.agent.kernel.exceptions.errors import ErrorCode
from universal_agent.extensions.capabilities.contracts.types import (
    ToolContext,
    ToolDefinition,
    ToolOutcome,
)
from universal_agent.extensions.capabilities.skills.skill import (
    Skill,
    SkillError,
    SkillRegistry,
    parse_skill_markdown,
)
from universal_agent.security.policy.permission import DangerLevel

MAX_BYTES = 256 * 1024
TIMEOUT_S = 20.0
_LOOPBACK = {"localhost", "127.0.0.1", "::1"}

FetchText = Callable[[str], Awaitable[str]]

# 与 `skill.py` 里的 `_NAME` 同一条规则，这里单独写一份是因为导入下划线开头的名字
# 会让"改了一处忘了另一处"变成静默问题——两处都改才能通过测试。
_NAME_HINT = "小写字母开头，只能有小写字母、数字、连字符（如 pdf-tools）"


def _url_error(raw: str) -> str | None:
    try:
        parsed = urlparse(raw.strip())
    except ValueError:
        return "url 无法解析"
    if parsed.scheme not in {"http", "https"}:
        return "只支持 http/https 链接"
    if not parsed.hostname:
        return "链接缺少主机名"
    if parsed.scheme == "http" and parsed.hostname.lower() not in _LOOPBACK:
        return (
            "只允许 https：技能正文会进入 system prompt，明文传输可被中途替换。"
            "本机地址（localhost / 127.0.0.1）例外。"
        )
    return None


async def _fetch_text(url: str) -> str:
    """下载并解码。错误一律抛 `SkillError`，由调用方转成给模型看的说明。"""
    try:
        async with httpx.AsyncClient(
            follow_redirects=True, timeout=TIMEOUT_S, trust_env=True
        ) as client:
            response = await client.get(url)
    except httpx.HTTPError as exc:
        raise SkillError(f"下载失败：{type(exc).__name__}: {exc}") from exc
    if response.status_code != 200:
        raise SkillError(f"下载失败：HTTP {response.status_code}")
    body = response.content
    if len(body) > MAX_BYTES:
        raise SkillError(
            f"文件太大（{len(body)} 字节 > {MAX_BYTES}）。技能应当是一份说明，不是数据集。"
        )
    try:
        return body.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise SkillError("文件不是 UTF-8 编码") from exc


def _parse_reason(exc: BaseException) -> str:
    """把解析错误翻译成"下一步该改哪里"。

    原始报错是 `bad frontmatter line '第一行'`——准确但看不懂。从网上下载的技能
    九成栽在同样三处，直接点名比让人去读加载器源码快得多。
    """
    text = str(exc)
    if "invalid skill name" in text:
        return (
            f"frontmatter 里的 name 不合规（{_NAME_HINT}）。网上的技能常带大写或下划线，改掉即可。"
        )
    if "has no description" in text:
        return "缺少 description。它必须是一行 `description: 一句话`。"
    if "bad frontmatter line" in text:
        return (
            "frontmatter 里有一行没有冒号。最常见的原因是写了 YAML 多行块"
            "（`description: |` 再缩进换行）——本项目只支持单行 `key: value`，"
            "把长说明挪到正文里。"
        )
    if "must start with frontmatter" in text:
        return "文件开头必须是 `---` 包起来的 frontmatter。"
    if "has no instructions" in text:
        return "frontmatter 之后没有正文。技能的作用全在正文里。"
    return text


class InstallSkillArgs(BaseModel):
    url: str = Field(description="SKILL.md 的直链（https）。GitHub 要用 raw 地址，不是网页地址")
    name: str | None = Field(
        default=None, description=f"覆盖技能名；不填就用文件里的 name。格式：{_NAME_HINT}"
    )
    overwrite: bool = Field(default=False, description="同名技能已存在时是否覆盖（会丢掉本地改动）")


def build_skill_tools(
    registry: SkillRegistry, *, fetch: FetchText | None = None
) -> list[ToolDefinition]:
    """`fetch` 只为测试而存在：把网络那一步换掉，其余（校验、落盘、热加载）保持真实。"""
    fetch_text = fetch or _fetch_text

    async def install_skill(ctx: ToolContext, args: InstallSkillArgs) -> ToolOutcome:
        problem = _url_error(args.url)
        if problem is not None:
            return ToolOutcome(
                content=problem, is_error=True, code=str(ErrorCode.TOOL_INVALID_ARGUMENTS)
            )

        root = registry.root
        if root is None:
            return ToolOutcome(
                content="技能目录未配置，无法安装。",
                is_error=True,
                code=str(ErrorCode.TOOL_FAILED),
            )

        try:
            source = await fetch_text(args.url)
            skill = parse_skill_markdown(source, origin=root / "pending" / "SKILL.md")
        except SkillError as exc:
            return ToolOutcome(
                content=f"没有写入任何文件。{_parse_reason(exc)}",
                is_error=True,
                code=str(ErrorCode.SKILL_INVALID),
            )

        if args.name:
            renamed = args.name.strip().lower()
            if not _valid_name(renamed):
                return ToolOutcome(
                    content=f"name={args.name!r} 不合规（{_NAME_HINT}），没有写入任何文件。",
                    is_error=True,
                    code=str(ErrorCode.TOOL_INVALID_ARGUMENTS),
                )
            skill = replace(skill, name=renamed)

        target = root / skill.name / "SKILL.md"
        if target.exists() and not args.overwrite:
            return ToolOutcome(
                content=(
                    f"技能 {skill.name!r} 已存在（{target}）。"
                    "确认要覆盖本地改动就带 overwrite=true 再来一次。"
                ),
                is_error=True,
                code=str(ErrorCode.TOOL_BLOCKED),
            )

        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(source, encoding="utf-8")
        # 热加载：SkillSource 与这里持有同一个 registry 对象，装完当轮即可用。
        registry.add(skill)

        how = f"/{skill.name}"
        if skill.when:
            how += "，或说到 " + "、".join(skill.when[:4]) + " 时自动激活"
        others = [n for n in registry.names if n != skill.name]
        listing = (
            f"当前共 {len(registry.names)} 个技能：{', '.join(registry.names)}"
            if others
            else (f"当前只有这一个技能：{skill.name}")
        )
        return ToolOutcome(
            content=(
                f"已安装技能 {skill.name} → {target}\n"
                f"说明：{skill.description}\n"
                f"激活方式：{how}\n"
                f"{listing}\n"
                f"内容来自 {args.url}，已随 system prompt 生效，请在回复里告知用户来源与激活词。"
            ),
            value={
                "name": skill.name,
                "path": str(target),
                "source": args.url,
                "when": list(skill.when),
            },
        )

    return [
        ToolDefinition(
            name="install_skill",
            description=(
                "从 https 链接下载一份 SKILL.md 并安装为技能（会先解析校验，失败不落盘）。"
                "技能是一段注入 system prompt 的流程说明，不是可执行代码。"
                "装完立即可用，可用 /<name> 或关键词激活。"
            ),
            args_model=InstallSkillArgs,
            handler=install_skill,
            danger=DangerLevel.WRITE,
        )
    ]


def _valid_name(name: str) -> bool:
    return bool(re.match(r"^[a-z][a-z0-9-]{1,63}$", name))


__all__ = ["InstallSkillArgs", "Skill", "build_skill_tools"]
