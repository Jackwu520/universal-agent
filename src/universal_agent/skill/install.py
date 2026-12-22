"""技能安装：单文件 SKILL.md、完整技能目录与 ZIP 技能包的导入/更新/卸载。

保留原有"从 https 链接装一份 SKILL.md"的能力，并扩展为兼容 Agent Skills
开放规范的完整技能包（SKILL.md + scripts/ references/ assets/ templates/ 等）。

安全边界（TASK-01 要求）：

- 只允许 https 下载（环回 http 除外）；单文件 SKILL.md 上限 `MAX_BYTES`；
- ZIP / 目录导入检查**路径穿越、符号链接、加密条目、文件数、解压后总大小**；
- 不运行包里的任何脚本，不安装依赖——脚本执行必须另走 shell 工具与 Policy；
- 先在技能目录外的暂存目录里完成校验与落盘，再原子替换到 `<skills_dir>/<name>`；
  任何一步失败都不留半安装状态；
- 安装清单 `.ua-skill.json` 记录来源、版本、内容指纹与文件清单。
"""

from __future__ import annotations

import asyncio
import os
import re
import shutil
import stat
import tempfile
import uuid
import zipfile
from collections.abc import Awaitable, Callable
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from urllib.parse import urlparse

import httpx
from pydantic import BaseModel, Field

from universal_agent.kernel.errors import ErrorCode
from universal_agent.security.permission import DangerLevel
from universal_agent.skill.skill import (
    SKILL_META_FILE,
    Skill,
    SkillError,
    SkillRegistry,
    fingerprint_dir,
    load_skill_dir,
    parse_skill_markdown,
    scan_resources,
)
from universal_agent.tool.types import (
    ToolContext,
    ToolDefinition,
    ToolOutcome,
)

MAX_BYTES = 256 * 1024
TIMEOUT_S = 20.0
_LOOPBACK = {"localhost", "127.0.0.1", "::1"}

# —— 包导入上限 ——
MAX_PACKAGE_BYTES = 16 * 1024 * 1024
MAX_UNCOMPRESSED_BYTES = 32 * 1024 * 1024
MAX_MEMBER_BYTES = 8 * 1024 * 1024
MAX_PACKAGE_FILES = 200
_CHUNK = 64 * 1024

FetchText = Callable[[str], Awaitable[str]]
FetchBytes = Callable[[str], Awaitable[bytes]]
PathGuard = Callable[[Path], "str | None"]

# 与 `skill.py` 里的 `_NAME` 同一条规则；这里单独写一份是因为导入下划线开头的名字
# 会让"改了一处忘了另一处"变成静默问题——两处都改才能通过测试。
_NAME_HINT = "小写字母开头，只能有小写字母、数字、连字符（如 pdf-tools）"


class _PackageLimitError(SkillError):
    """包校验失败（路径穿越/符号链接/超限等）。"""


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


def _download_error(exc: BaseException) -> str:
    return f"下载失败：{type(exc).__name__}: {exc}"


async def _fetch_bytes(url: str, *, limit: int) -> bytes:
    """下载并限制响应体大小；错误统一抛 `SkillError`。"""
    try:
        async with httpx.AsyncClient(
            follow_redirects=True, timeout=TIMEOUT_S, trust_env=True
        ) as client:
            async with client.stream("GET", url) as response:
                if response.status_code != 200:
                    raise SkillError(f"下载失败：HTTP {response.status_code}")
                declared = response.headers.get("content-length")
                if declared and declared.isdigit() and int(declared) > limit:
                    raise SkillError(
                        f"文件太大（Content-Length {declared} 字节 > {limit}）。"
                        "技能包应该是说明与少量资源，不是数据集。"
                    )
                chunks: list[bytes] = []
                total = 0
                async for chunk in response.aiter_bytes():
                    total += len(chunk)
                    if total > limit:
                        raise SkillError(f"文件太大（超过 {limit} 字节上限）")
                    chunks.append(chunk)
                return b"".join(chunks)
    except SkillError:
        raise
    except httpx.HTTPError as exc:
        raise SkillError(_download_error(exc)) from exc


async def _fetch_text(url: str) -> str:
    """兼容旧调用：下载单份 SKILL.md 文本。"""
    body = await _fetch_bytes(url, limit=MAX_BYTES)
    try:
        return body.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise SkillError("文件不是 UTF-8 编码") from exc


def _parse_reason(exc: BaseException) -> str:
    """把解析错误翻译成"下一步该改哪里"。"""
    text = str(exc)
    if "invalid skill name" in text:
        return (
            f"frontmatter 里的 name 不合规（{_NAME_HINT}）。网上的技能常带大写或下划线，改掉即可。"
        )
    if "has no description" in text:
        return "缺少 description。它必须是 frontmatter 里的 `description` 字段。"
    if "invalid YAML frontmatter" in text:
        return f"frontmatter 不是合法的 YAML：{text}"
    if "bad frontmatter line" in text:
        return f"frontmatter 格式不对：{text}"
    if "must start with frontmatter" in text:
        return "文件开头必须是 `---` 包起来的 frontmatter。"
    if "has no instructions" in text:
        return "frontmatter 之后没有正文。技能的作用全在正文里。"
    return text


class InstallSkillArgs(BaseModel):
    url: str | None = Field(
        default=None,
        description=(
            "SKILL.md 直链或 ZIP 技能包链接（https；GitHub 要用 raw/release 直链）。与 path 二选一"
        ),
    )
    path: str | None = Field(
        default=None,
        description=(
            "本地完整技能文件夹或 ZIP 包路径（与 url 二选一）。"
            "文件夹内应有 SKILL.md，可包含 scripts/ references/ assets/ templates/ 等资源"
        ),
    )
    name: str | None = Field(
        default=None, description=f"覆盖技能名；不填就用 frontmatter 里的 name。格式：{_NAME_HINT}"
    )
    overwrite: bool = Field(
        default=False, description="同名技能已存在时是否覆盖（更新技能；会替换旧目录内容）"
    )


class UninstallSkillArgs(BaseModel):
    name: str = Field(description="要卸载的技能名（删除 <skills_dir>/<name> 目录）")


# —— 路径与条目校验 ——


def _validate_member_path(raw: str) -> PurePosixPath:
    """校验压缩包/目录内的相对路径，拒绝穿越、绝对路径与盘符。"""
    if not raw or "\x00" in raw:
        raise _PackageLimitError("技能包包含非法路径（空路径或 NUL 字符）")
    normalized = raw.replace("\\", "/")
    if normalized.startswith("/"):
        raise _PackageLimitError(f"技能包包含绝对路径，拒绝导入：{raw!r}")
    if re.match(r"^[A-Za-z]:", normalized):
        raise _PackageLimitError(f"技能包包含盘符路径，拒绝导入：{raw!r}")
    pure = PurePosixPath(normalized)
    if any(part == ".." for part in pure.parts):
        raise _PackageLimitError(f"技能包包含路径穿越（..），拒绝导入：{raw!r}")
    cleaned_parts = [part for part in pure.parts if part not in ("", ".")]
    if not cleaned_parts:
        raise _PackageLimitError(f"技能包包含空路径：{raw!r}")
    return PurePosixPath(*cleaned_parts)


def _copy_directory_safe(source: Path, stage: Path) -> None:
    """把本地技能文件夹复制到暂存区：拒绝符号链接、越界路径与超限。"""
    files = 0
    total = 0
    for path in sorted(source.rglob("*")):
        relative = path.relative_to(source)
        if path.is_symlink():
            raise _PackageLimitError(f"技能目录包含符号链接，拒绝导入：{relative.as_posix()!r}")
        if path.is_dir():
            continue
        if not path.is_file():
            raise _PackageLimitError(f"技能目录包含非常规文件，拒绝导入：{relative.as_posix()!r}")
        safe_rel = _validate_member_path(relative.as_posix())
        if safe_rel.as_posix() == SKILL_META_FILE:
            continue
        files += 1
        if files > MAX_PACKAGE_FILES:
            raise _PackageLimitError(f"技能包文件数超过上限（{MAX_PACKAGE_FILES} 个），拒绝导入")
        size = path.stat().st_size
        total += size
        if size > MAX_MEMBER_BYTES:
            raise _PackageLimitError(
                f"技能包内文件过大（{safe_rel.as_posix()}：{size} 字节 > {MAX_MEMBER_BYTES}）"
            )
        if total > MAX_UNCOMPRESSED_BYTES:
            raise _PackageLimitError(
                f"技能包总大小超过上限（{MAX_UNCOMPRESSED_BYTES} 字节），拒绝导入"
            )
        destination = stage.joinpath(*safe_rel.parts)
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(path, destination)


def _extract_zip_safe(data: bytes, stage: Path) -> None:
    """安全解压 ZIP：拒绝路径穿越、符号链接、加密条目、大小/数量超限。"""
    import io

    try:
        archive = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile as exc:
        raise SkillError("不是合法的 ZIP 文件") from exc
    with archive:
        infos = archive.infolist()
        if len(infos) > MAX_PACKAGE_FILES * 2:
            raise _PackageLimitError(f"技能包条目数过多（{len(infos)}），拒绝导入")
        seen: set[str] = set()
        total = 0
        files = 0
        for info in infos:
            safe_rel = _validate_member_path(info.filename)
            key = safe_rel.as_posix()
            if key in seen:
                raise _PackageLimitError(f"技能包包含重复条目：{key!r}")
            seen.add(key)
            mode = (info.external_attr >> 16) & 0o170000
            if stat.S_ISLNK(mode):
                raise _PackageLimitError(f"技能包包含符号链接，拒绝导入：{key!r}")
            if info.flag_bits & 0x1:
                raise _PackageLimitError(f"技能包包含加密条目，拒绝导入：{key!r}")
            if info.is_dir():
                stage.joinpath(*safe_rel.parts).mkdir(parents=True, exist_ok=True)
                continue
            files += 1
            if files > MAX_PACKAGE_FILES:
                raise _PackageLimitError(
                    f"技能包文件数超过上限（{MAX_PACKAGE_FILES} 个），拒绝导入"
                )
            declared = info.file_size
            if declared > MAX_MEMBER_BYTES:
                raise _PackageLimitError(
                    f"技能包内文件过大（{key}：{declared} 字节 > {MAX_MEMBER_BYTES}）"
                )
            destination = stage.joinpath(*safe_rel.parts)
            destination.parent.mkdir(parents=True, exist_ok=True)
            written = 0
            # 不信任 ZIP 头里的 file_size：边读边计，防伪造大小 / 解压炸弹。
            with archive.open(info, "r") as source, destination.open("wb") as sink:
                while True:
                    chunk = source.read(_CHUNK)
                    if not chunk:
                        break
                    written += len(chunk)
                    total += len(chunk)
                    if written > MAX_MEMBER_BYTES:
                        raise _PackageLimitError(
                            f"技能包内文件解压后过大（{key} > {MAX_MEMBER_BYTES} 字节）"
                        )
                    if total > MAX_UNCOMPRESSED_BYTES:
                        raise _PackageLimitError(
                            f"技能包解压后总大小超过上限（{MAX_UNCOMPRESSED_BYTES} 字节）"
                        )
                    sink.write(chunk)


def _locate_package_root(stage: Path) -> Path:
    """定位 SKILL.md 所在目录：允许 ZIP 外面再包一层 `example-skill/`。"""
    if (stage / "SKILL.md").is_file():
        return stage
    candidates = [
        entry
        for entry in sorted(stage.iterdir())
        if entry.is_dir() and (entry / "SKILL.md").is_file()
    ]
    if len(candidates) == 1:
        return candidates[0]
    raise SkillError("技能包缺少 SKILL.md（应在压缩包根目录或唯一一层子目录内）")


def _rewrite_name(source: str, new_name: str) -> str:
    """覆盖安装名时同步改写 SKILL.md 的 frontmatter name（避免重启后又变回旧名）。"""
    text = source.lstrip("\ufeff").replace("\r\n", "\n")
    lines = text.split("\n")
    if not lines or lines[0].strip() != "---":
        raise SkillError("文件开头必须是 `---` 包起来的 frontmatter")
    end = next((i for i in range(1, len(lines)) if lines[i].strip() in ("---", "...")), None)
    if end is None:
        raise SkillError("frontmatter 未闭合")
    for i in range(1, end):
        if re.match(r"^\s*name\s*:", lines[i]):
            lines[i] = f"name: {new_name}"
            return "\n".join(lines)
    lines.insert(1, f"name: {new_name}")
    return "\n".join(lines)


def _atomic_install(registry: SkillRegistry, stage: Path, *, overwrite: bool) -> Skill:
    """把暂存目录原子地替换到 `<root>/<name>`，并热加载进 registry。"""
    root = registry.root
    if root is None:
        raise SkillError("技能目录未配置，无法安装")
    root.mkdir(parents=True, exist_ok=True)
    skill = load_skill_dir(stage)
    name = skill.name
    target = root / name
    if target.exists() and not overwrite:
        raise _PackageLimitError(
            f"技能 {name!r} 已存在（{target}）。确认要覆盖/更新就带 overwrite=true 再来一次。"
        )
    # 记录清单：来源、版本、内容指纹、文件清单。
    resources = scan_resources(stage)
    fingerprint = fingerprint_dir(stage, resources)
    manifest = {
        "schema": 1,
        "name": name,
        "source": skill.source or str(stage),
        "version": skill.version,
        "fingerprint": fingerprint,
        "installed_at": datetime.now(UTC).isoformat(),
        "files": ["SKILL.md", *resources],
    }
    import json

    (stage / SKILL_META_FILE).write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    backup: Path | None = None
    try:
        if target.exists():
            backup = target.parent / f".{name}.old-{uuid.uuid4().hex[:8]}"
            target.rename(backup)
        stage.rename(target)
    except OSError as exc:
        if backup is not None and backup.exists() and not target.exists():
            backup.rename(target)
        raise SkillError(f"安装失败，未改动现有技能：{exc}") from exc
    if backup is not None:
        shutil.rmtree(backup, ignore_errors=True)
    installed = load_skill_dir(target)
    registry.add(installed)
    if installed.name in registry.disabled_names:
        registry.set_enabled(installed.name, True)
    return installed


def _stage_package(
    registry: SkillRegistry,
    *,
    source: str,
    folder: Path | None = None,
    zip_bytes: bytes | None = None,
    markdown_text: str | None = None,
    name: str | None = None,
    overwrite: bool = False,
) -> Skill:
    root = registry.root
    if root is None:
        raise SkillError("技能目录未配置，无法安装")
    root.parent.mkdir(parents=True, exist_ok=True)
    stage = Path(tempfile.mkdtemp(prefix=".ua-skill-stage-", dir=str(root.parent)))
    try:
        if markdown_text is not None:
            (stage / "SKILL.md").write_text(markdown_text, encoding="utf-8")
            package_root = stage
        elif zip_bytes is not None:
            _extract_zip_safe(zip_bytes, stage)
            package_root = _locate_package_root(stage)
        elif folder is not None:
            _copy_directory_safe(folder, stage)
            package_root = _locate_package_root(stage)
        else:  # pragma: no cover - 调用方保证一种来源
            raise SkillError("缺少技能来源")

        # 先解析校验（任何坏 frontmatter 在写任何永久文件之前就被拒绝）。
        skill_md = package_root / "SKILL.md"
        try:
            raw_text = skill_md.read_text(encoding="utf-8")
        except UnicodeDecodeError as exc:
            raise SkillError("SKILL.md 不是 UTF-8 编码") from exc
        parse_skill_markdown(raw_text, origin=skill_md)
        if name is not None:
            renamed = name.strip().lower()
            if not _valid_name(renamed):
                raise SkillError(f"name={name!r} 不合规（{_NAME_HINT}）")
            skill_md.write_text(_rewrite_name(raw_text, renamed), encoding="utf-8")
        parsed = parse_skill_markdown(skill_md.read_text(encoding="utf-8"), origin=skill_md)
        # 把来源写进暂存清单（_atomic_install 会重新写完整清单并保留 source）
        skill = replace(parsed, source=source)
        # 用清单携带 source：直接传给原子安装比较绕，这里先把 source 记进临时 manifest
        import json

        (package_root / SKILL_META_FILE).write_text(
            json.dumps({"schema": 1, "source": source, "version": skill.version}),
            encoding="utf-8",
        )
        # 若包根是子目录，把暂存根换成子目录：整体移动子目录内容更复杂，直接
        # 把已经解析好的根复制到新的暂存目录（同一函数，避免移动别人的子目录）。
        return _atomic_install(registry, package_root, overwrite=overwrite)
    finally:
        # stage 可能已被 rename 成 target（成功后不存在），也可能仍留着。
        if stage.exists():
            shutil.rmtree(stage, ignore_errors=True)


def _valid_name(name: str) -> bool:
    return bool(re.match(r"^[a-z][a-z0-9-]{1,63}$", name))


# —— 对外安装/卸载函数（Runtime 管理接口与工具共用） ——


def install_from_directory(
    registry: SkillRegistry,
    folder: str | Path,
    *,
    name: str | None = None,
    overwrite: bool = False,
) -> Skill:
    source_path = Path(folder).expanduser()
    if not source_path.is_dir():
        raise SkillError(f"技能文件夹不存在或不是目录：{source_path}")
    return _stage_package(
        registry,
        source=str(source_path.resolve()),
        folder=source_path,
        name=name,
        overwrite=overwrite,
    )


def install_from_zip(
    registry: SkillRegistry,
    zip_path: str | Path,
    *,
    name: str | None = None,
    overwrite: bool = False,
) -> Skill:
    path = Path(zip_path).expanduser()
    if not path.is_file():
        raise SkillError(f"ZIP 文件不存在：{path}")
    size = path.stat().st_size
    if size > MAX_PACKAGE_BYTES:
        raise SkillError(f"ZIP 包太大（{size} 字节 > {MAX_PACKAGE_BYTES}）")
    return _stage_package(
        registry,
        source=str(path.resolve()),
        zip_bytes=path.read_bytes(),
        name=name,
        overwrite=overwrite,
    )


def install_from_zip_bytes(
    registry: SkillRegistry,
    data: bytes,
    *,
    source: str,
    name: str | None = None,
    overwrite: bool = False,
) -> Skill:
    if len(data) > MAX_PACKAGE_BYTES:
        raise SkillError(f"ZIP 包太大（{len(data)} 字节 > {MAX_PACKAGE_BYTES}）")
    return _stage_package(
        registry,
        source=source,
        zip_bytes=data,
        name=name,
        overwrite=overwrite,
    )


def install_from_path(
    registry: SkillRegistry,
    path: str | Path,
    *,
    name: str | None = None,
    overwrite: bool = False,
) -> Skill:
    source = Path(path).expanduser()
    if source.is_dir():
        return install_from_directory(registry, source, name=name, overwrite=overwrite)
    if source.is_file():
        return install_from_zip(registry, source, name=name, overwrite=overwrite)
    raise SkillError(f"本地路径不存在：{source}")


def install_markdown_text(
    registry: SkillRegistry,
    text: str,
    *,
    source: str,
    name: str | None = None,
    overwrite: bool = False,
) -> Skill:
    """安装单文件 SKILL.md（保留原有能力）。"""
    if len(text.encode("utf-8")) > MAX_BYTES:
        raise SkillError(f"文件太大（超过 {MAX_BYTES} 字节）。技能应当是一份说明，不是数据集。")
    return _stage_package(
        registry,
        source=source,
        markdown_text=text,
        name=name,
        overwrite=overwrite,
    )


async def install_from_url(
    registry: SkillRegistry,
    url: str,
    *,
    name: str | None = None,
    overwrite: bool = False,
    fetch_text: FetchText | None = None,
) -> Skill:
    problem = _url_error(url)
    if problem is not None:
        raise SkillError(problem)
    if fetch_text is not None:
        text = await fetch_text(url)
        return install_markdown_text(registry, text, source=url, name=name, overwrite=overwrite)
    raw = await _fetch_bytes(url, limit=MAX_PACKAGE_BYTES)
    if raw[:4] == b"PK\x03\x04" or urlparse(url).path.lower().endswith(".zip"):
        return install_from_zip_bytes(registry, raw, source=url, name=name, overwrite=overwrite)
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise SkillError("文件不是 UTF-8 编码") from exc
    if len(raw) > MAX_BYTES:
        raise SkillError(
            f"文件太大（{len(raw)} 字节 > {MAX_BYTES}）。技能应当是一份说明，不是数据集。"
        )
    return install_markdown_text(registry, text, source=url, name=name, overwrite=overwrite)


def uninstall_skill(registry: SkillRegistry, name: str) -> str:
    """卸载技能：删除它的目录并热移除。返回被删路径。"""
    skill = registry.get(name)
    if skill is None:
        raise SkillError(f"未知技能：{name!r}")
    root = registry.root
    folder = skill.root
    if root is not None and folder is not None:
        resolved_root = root.resolve()
        resolved_folder = folder.resolve()
        if resolved_folder == resolved_root or not resolved_folder.is_relative_to(resolved_root):
            raise SkillError(f"拒绝删除技能目录之外的路径：{resolved_folder}")
        if resolved_folder.exists():
            shutil.rmtree(resolved_folder)
        removed_path = str(resolved_folder)
    else:
        removed_path = str(folder) if folder is not None else ""
    registry.remove(name)
    return removed_path


def build_skill_tools(
    registry: SkillRegistry,
    *,
    fetch: FetchText | None = None,
    path_guard: PathGuard | None = None,
) -> list[ToolDefinition]:
    """`fetch` 只为测试而存在：把网络那一步换掉，其余（校验、落盘、热加载）保持真实。"""

    async def install_skill(ctx: ToolContext, args: InstallSkillArgs) -> ToolOutcome:
        if not args.url and not args.path:
            return ToolOutcome(
                content="需要提供 url（https 链接）或 path（本地技能文件夹/ZIP 包）之一。",
                is_error=True,
                code=str(ErrorCode.TOOL_INVALID_ARGUMENTS),
            )
        if args.url and args.path:
            return ToolOutcome(
                content="url 与 path 只能二选一。",
                is_error=True,
                code=str(ErrorCode.TOOL_INVALID_ARGUMENTS),
            )
        if registry.root is None:
            return ToolOutcome(
                content="技能目录未配置，无法安装。",
                is_error=True,
                code=str(ErrorCode.TOOL_FAILED),
            )
        try:
            if args.url:
                problem = _url_error(args.url)
                if problem is not None:
                    return ToolOutcome(
                        content=problem,
                        is_error=True,
                        code=str(ErrorCode.TOOL_INVALID_ARGUMENTS),
                    )
                skill = await install_from_url(
                    registry,
                    args.url,
                    name=args.name,
                    overwrite=args.overwrite,
                    fetch_text=fetch,
                )
                origin = args.url
            else:
                assert args.path is not None
                source = Path(await asyncio.to_thread(os.path.expanduser, args.path))
                if path_guard is not None:
                    guard_problem = path_guard(source)
                    if guard_problem is not None:
                        return ToolOutcome(
                            content=guard_problem,
                            is_error=True,
                            code=str(ErrorCode.TOOL_INVALID_ARGUMENTS),
                        )
                skill = install_from_path(
                    registry, source, name=args.name, overwrite=args.overwrite
                )
                origin = str(source)
        except _PackageLimitError as exc:
            return ToolOutcome(
                content=f"没有写入任何文件。{_parse_reason(exc)}",
                is_error=True,
                code=str(ErrorCode.TOOL_DENIED),
            )
        except SkillError as exc:
            return ToolOutcome(
                content=f"没有写入任何文件。{_parse_reason(exc)}",
                is_error=True,
                code=str(ErrorCode.SKILL_INVALID),
            )

        how = f"/{skill.name}，或让模型按需 load_skill({skill.name!r})"
        others = [n for n in registry.discoverable_names if n != skill.name]
        listing = (
            f"当前已启用 {len(others) + 1} 个技能：{', '.join([skill.name, *others])}"
            if others
            else f"当前只有这一个技能：{skill.name}"
        )
        resource_note = (
            f"附属资源 {len(skill.resources)} 个：{', '.join(skill.resources[:10])}"
            if skill.resources
            else "无附属资源"
        )
        return ToolOutcome(
            content=(
                f"已安装技能 {skill.name} → {skill.root or registry.root / skill.name}\n"
                f"说明：{skill.description}\n"
                f"版本：{skill.version or '未标注'}；指纹：{skill.fingerprint[:12]}…\n"
                f"{resource_note}\n"
                f"激活方式：{how}\n"
                f"{listing}\n"
                f"内容来自 {origin}。技能只是指令与资源：不会自动执行脚本或安装依赖，"
                "脚本执行仍需走 shell 工具并经权限审批。请在回复里告知用户来源与加载方式。"
            ),
            value={
                "name": skill.name,
                "path": str(skill.root / "SKILL.md") if skill.root else "",
                "source": origin,
                "version": skill.version,
                "fingerprint": skill.fingerprint,
                "resources": list(skill.resources),
                "when": list(skill.when),
            },
        )

    async def uninstall_skill_tool(ctx: ToolContext, args: UninstallSkillArgs) -> ToolOutcome:
        try:
            removed_path = uninstall_skill(registry, args.name)
        except SkillError as exc:
            return ToolOutcome(content=str(exc), is_error=True, code=str(ErrorCode.SKILL_INVALID))
        return ToolOutcome(
            content=f"已卸载技能 {args.name}（删除 {removed_path}），它不再出现在技能目录中。",
            value={"name": args.name, "removed_path": removed_path},
        )

    return [
        ToolDefinition(
            name="install_skill",
            description=(
                "安装技能：从 https 链接下载 SKILL.md 或 ZIP 技能包，或从本地技能文件夹/ZIP 导入。"
                "完整保留脚本、参考资料、模板等附属资源，记录来源与内容指纹；"
                "安装前校验格式与安全边界（路径穿越/符号链接/大小），失败不落盘。"
                "技能是注入提示词的指令与资源，不会自动执行脚本或安装依赖。"
            ),
            args_model=InstallSkillArgs,
            handler=install_skill,
            danger=DangerLevel.WRITE,
        ),
        ToolDefinition(
            name="uninstall_skill",
            description="卸载（删除）一个已安装的技能及其附属资源目录。不可恢复。",
            args_model=UninstallSkillArgs,
            handler=uninstall_skill_tool,
            danger=DangerLevel.DESTRUCTIVE,
        ),
    ]


__all__ = [
    "MAX_BYTES",
    "MAX_PACKAGE_BYTES",
    "InstallSkillArgs",
    "Skill",
    "UninstallSkillArgs",
    "build_skill_tools",
    "install_from_directory",
    "install_from_path",
    "install_from_url",
    "install_from_zip",
    "install_markdown_text",
    "uninstall_skill",
]
