"""本机智能体只读探测：找可执行文件、跑 `--version`、检查配置目录是否存在。

约束：
- 不读取、不复制、不上传任何凭据文件，配置探测只做路径存在性判断；
- 子进程统一隐藏控制台窗口（`CREATE_NO_WINDOW`），带超时并容忍非零退出码；
- 所有失败都退化为「不可用 / 版本未知」，不抛给调用方。
"""

from __future__ import annotations

import os
import re
import shlex
import shutil
import subprocess
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from universal_agent.agenthub.catalog import AgentSpec

_CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
PROBE_TIMEOUT_S = 2.0
_MAX_VERSION_CHARS = 120
# 某些编辑器/工具会放同名占位垫片（如 VS Code 的 copilot.EXE），执行后只会提示 CLI 未安装。
_MISSING_HINTS = (
    "not found",
    "not recognized",
    "no such file",
    "command not found",
    "is not installed",
)


def _env_or_default(env: Mapping[str, str] | None) -> Mapping[str, str]:
    return os.environ if env is None else env


def _home(env: Mapping[str, str]) -> Path:
    raw = env.get("USERPROFILE") or env.get("HOME")
    if raw:
        return Path(raw)
    return Path.home()


def _windows_app_bin_dirs(local_app_data: Path) -> list[Path]:
    """Windows 桌面端自带 CLI 的常见落点（参考 Orca 的安装目录白名单）。

    包括桌面 App 内嵌的 CLI 目录，以及 OpenAI Codex 桌面端在
    ``%LOCALAPPDATA%\\OpenAI\\Codex\\bin\\<hash>\\codex.exe`` 下的实际可运行副本。
    """
    dirs = [
        local_app_data / "Programs" / "OpenAI" / "Codex" / "bin",
        local_app_data / "agy" / "bin",
        local_app_data / "qwen-code" / "bin",
    ]
    codex_bin = local_app_data / "OpenAI" / "Codex" / "bin"
    dirs.append(codex_bin)

    def _codex_mtime(child: Path) -> float:
        try:
            return child.stat().st_mtime if (child / "codex.exe").is_file() else 0.0
        except OSError:
            return 0.0

    try:
        if codex_bin.is_dir():
            children = [child for child in codex_bin.iterdir() if child.is_dir()]
            children.sort(key=_codex_mtime, reverse=True)
            dirs.extend(child for child in children if _codex_mtime(child) > 0.0)
    except OSError:
        pass
    return dirs


def extra_bin_dirs(env: Mapping[str, str] | None = None) -> list[Path]:
    """常见「不在系统 PATH 里」的 CLI 安装目录（桌面进程常常拿不到用户 shell 的 PATH）。"""
    source = _env_or_default(env)
    home = _home(source)
    dirs = [
        home / ".local" / "bin",
        home / ".bun" / "bin",
        home / ".cargo" / "bin",
        home / ".npm-global" / "bin",
        home / ".opencode" / "bin",
        home / ".claude" / "local",
    ]
    for key in ("APPDATA", "LOCALAPPDATA"):
        base = source.get(key)
        if base:
            root = Path(base)
            dirs.extend([root / "npm", root / "pnpm", root / "Programs"])
            if key == "LOCALAPPDATA" and os.name == "nt":
                dirs.extend(_windows_app_bin_dirs(root))
    return dirs


def _search_path(env: Mapping[str, str]) -> str:
    parts = [part for part in str(env.get("PATH", "")).split(os.pathsep) if part]
    for directory in extra_bin_dirs(env):
        try:
            if directory.is_dir() and str(directory) not in parts:
                parts.append(str(directory))
        except OSError:
            continue
    return os.pathsep.join(parts)


def find_executable(names: Sequence[str], *, env: Mapping[str, str] | None = None) -> str | None:
    """按候选名查找可执行文件；既支持 PATH 查找，也支持显式路径与常见安装目录。"""
    source = _env_or_default(env)
    path_value = _search_path(source)
    for raw_name in names:
        name = raw_name.strip().strip('"')
        if not name:
            continue
        if "/" in name or "\\" in name or Path(name).is_absolute():
            candidate = Path(name).expanduser()
            try:
                if candidate.is_file():
                    return str(candidate)
            except OSError:
                continue
            continue
        found = shutil.which(name, path=path_value)
        if found:
            return found
    return None


def parse_command(command: str) -> list[str]:
    """把用户填写的启动命令拆成 argv（容忍 Windows 路径中的引号与空格）。"""
    text = command.strip()
    if not text:
        return []
    try:
        parts = shlex.split(text, posix=os.name != "nt")
    except ValueError:
        parts = text.split()
    if os.name == "nt":
        parts = [part.strip('"') for part in parts]
    return [part for part in parts if part]


def _clean_version(raw: str) -> str | None:
    for line in raw.splitlines():
        cleaned = " ".join(line.strip().split())
        if cleaned:
            return cleaned[:_MAX_VERSION_CHARS]
    return None


def _run_version_command(
    argv: Sequence[str],
    *,
    runner: Callable[..., Any] = subprocess.run,
) -> tuple[str | None, bool]:
    """运行给定的完整 argv，返回 `(版本文本, 是否只是未安装占位垫片)`。"""
    try:
        proc = runner(
            list(argv),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=PROBE_TIMEOUT_S,
            creationflags=_CREATE_NO_WINDOW,
            check=False,
        )
    except (OSError, subprocess.SubprocessError, ValueError):
        return None, False
    stdout = getattr(proc, "stdout", "") or ""
    stderr = getattr(proc, "stderr", "") or ""
    raw = f"{stdout}\n{stderr}"
    lowered = raw.lower()
    if any(hint in lowered for hint in _MISSING_HINTS):
        return None, True
    return _clean_version(raw), False


def _read_version(
    executable: str,
    *,
    args: Sequence[str] = ("--version",),
    runner: Callable[..., Any] = subprocess.run,
) -> tuple[str | None, bool]:
    """返回 `(版本文本, 是否只是未安装占位垫片)`。"""
    return _run_version_command([executable, *args], runner=runner)


def _resolve_command_argv(
    command: str,
    *,
    env: Mapping[str, str] | None = None,
) -> list[str] | None:
    """把一条启动命令解析成可直接运行的 argv：`argv[0]` 走与内置条目相同的查找。"""
    parts = parse_command(command)
    if not parts:
        return None
    executable = find_executable([parts[0]], env=env)
    if not executable:
        return None
    return [executable, *parts[1:]]


def probe_version(
    executable: str,
    *,
    args: Sequence[str] = ("--version",),
    runner: Callable[..., Any] = subprocess.run,
) -> str | None:
    """运行 `<executable> --version`，只取第一行有效文本；失败或未安装占位提示返回 None。"""
    version, _missing = _read_version(executable, args=args, runner=runner)
    return version


def has_config(paths: Sequence[str], *, env: Mapping[str, str] | None = None) -> bool:
    """只检查配置路径是否存在（目录或文件），不读取任何内容。"""
    if not paths:
        return False
    home = _home(_env_or_default(env))
    for relative in paths:
        try:
            if (home / relative).exists():
                return True
        except OSError:
            continue
    return False


def probe_spec(
    spec: AgentSpec,
    *,
    env: Mapping[str, str] | None = None,
    runner: Callable[..., Any] = subprocess.run,
    command_override: str | None = None,
) -> dict[str, Any]:
    """探测一个内置白名单条目；`command_override` 非空时优先按用户覆盖的命令解析。"""
    override = (command_override or "").strip() or None
    argv: list[str] | None = None
    if override is not None:
        argv = _resolve_command_argv(override, env=env)
    else:
        executable = find_executable(spec.executables, env=env)
        if executable:
            argv = [executable]
    version: str | None = None
    missing_shim = False
    if argv:
        version, missing_shim = _run_version_command([*argv, "--version"], runner=runner)
    available = bool(argv) and not missing_shim
    return {
        "id": spec.id,
        "name": spec.name,
        "vendor": spec.vendor,
        "description": spec.description,
        "kind": "builtin",
        "capabilities": list(spec.capabilities),
        "protocol": spec.protocol,
        "available": available,
        "configured": has_config(spec.config_paths, env=env) if available else False,
        "version": version if available else None,
        "executable": argv[0] if (available and argv) else None,
        "command": override,
    }


def probe_custom(
    entry: Mapping[str, Any],
    *,
    env: Mapping[str, str] | None = None,
    runner: Callable[..., Any] = subprocess.run,
) -> dict[str, Any]:
    """探测一个用户登记的自定义智能体（命令字符串的首段作为可执行文件）。"""
    command = str(entry.get("command") or "")
    argv = _resolve_command_argv(command, env=env) if command.strip() else None
    version: str | None = None
    missing_shim = False
    if argv:
        version, missing_shim = _run_version_command([*argv, "--version"], runner=runner)
    available = bool(argv) and not missing_shim
    return {
        "id": str(entry.get("id") or ""),
        "name": str(entry.get("name") or ""),
        "vendor": "自定义",
        "description": str(entry.get("description") or ""),
        "kind": "custom",
        "capabilities": ["custom", str(entry.get("protocol") or "pty")],
        "protocol": str(entry.get("protocol") or "pty"),
        "available": available,
        "configured": available,
        "version": version if available else None,
        "executable": argv[0] if (available and argv) else None,
        "command": command or None,
    }


# —— WorkBuddy（CodeBuddy CLI）内嵌入口 ——
# WorkBuddy 桌面端把 `codebuddy` CLI 放在 `<安装根>/versions/<版本>/resources/
# app.asar.unpacked/cli/bin/codebuddy`（Node 脚本，无 .cmd 外壳、也不在 PATH 里）。
# Windows 上无法直接 CreateProcess 一个无扩展名脚本，因此探测到后在数据目录的
# `agenthub-bin/` 下生成一个 `.cmd` 垫片，再把该目录并入探测 PATH。

EMBEDDED_BIN_DIR_NAME = "agenthub-bin"
_WORKBUDDY_SCRIPT_REL = ("app.asar.unpacked", "cli", "bin", "codebuddy")
_SHIM_MARKER = "rem generated-by-universal-agent-workbuddy"
_SHIM_NAME = "codebuddy.cmd"
_VERSION_DIR_RE = re.compile(r"^\d+(?:\.\d+)+$")


def _version_key(text: str) -> tuple[int, ...]:
    parts = []
    for piece in text.split("."):
        try:
            parts.append(int(piece))
        except ValueError:
            parts.append(0)
    return tuple(parts)


def _workbuddy_script_under(root: Path) -> Path | None:
    """在候选目录下找内嵌 `codebuddy` 脚本；`root` 可以是安装根、版本目录或 resources。"""
    for base in (root, root / "resources"):
        candidate = base.joinpath(*_WORKBUDDY_SCRIPT_REL)
        try:
            if candidate.is_file():
                return candidate
        except OSError:
            continue
    try:
        versions_dir = root / "versions"
        if not versions_dir.is_dir():
            return None
        version_dirs = sorted(
            (
                child
                for child in versions_dir.iterdir()
                if child.is_dir() and _VERSION_DIR_RE.match(child.name)
            ),
            key=lambda child: _version_key(child.name),
            reverse=True,
        )
    except OSError:
        return None
    for child in version_dirs:
        candidate = child.joinpath("resources", *_WORKBUDDY_SCRIPT_REL)
        try:
            if candidate.is_file():
                return candidate
        except OSError:
            continue
    return None


def _workbuddy_root_from_registry() -> Path | None:
    """读 `HKCR\\workbuddy\\shell\\open\\command` 推出 WorkBuddy 安装根目录。"""
    if os.name != "nt":
        return None
    try:
        import winreg

        with winreg.OpenKey(winreg.HKEY_CLASSES_ROOT, r"workbuddy\shell\open\command") as key:
            raw, _kind = winreg.QueryValueEx(key, "")
    except OSError:
        return None
    text = str(raw or "").strip()
    if not text:
        return None
    if text.startswith('"'):
        end = text.find('"', 1)
        exe = text[1:end] if end > 0 else ""
    else:
        exe = text.split(" ", 1)[0]
    if not exe.lower().endswith(".exe"):
        return None
    try:
        return Path(exe).parent
    except (OSError, ValueError):
        return None


def _find_workbuddy_node(source: Mapping[str, str]) -> str | None:
    versions_dir = _home(source) / ".workbuddy" / "binaries" / "node" / "versions"
    try:
        if versions_dir.is_dir():
            version_dirs = sorted(
                (child for child in versions_dir.iterdir() if child.is_dir()),
                key=lambda child: _version_key(child.name),
                reverse=True,
            )
            for child in version_dirs:
                node_exe = child / "node.exe"
                if node_exe.is_file():
                    return str(node_exe)
    except OSError:
        pass
    return find_executable(["node"], env=source)


def find_workbuddy_embedded_cli(
    env: Mapping[str, str] | None = None,
    *,
    platform: str | None = None,
) -> tuple[str, str] | None:
    """定位 WorkBuddy 桌面端内嵌的 codebuddy CLI，返回 `(node.exe, codebuddy 脚本)`。"""
    plat = os.name if platform is None else platform
    if plat != "nt":
        return None
    explicit = env is not None
    source = _env_or_default(env)
    roots: list[Path] = []
    resources = str(source.get("WORKBUDDY_RESOURCES_PATH") or "").strip()
    if resources:
        roots.append(Path(resources))
    if not explicit:
        registry_root = _workbuddy_root_from_registry()
        if registry_root is not None:
            roots.append(registry_root)
    local_app_data = str(source.get("LOCALAPPDATA") or "").strip()
    if local_app_data:
        roots.append(Path(local_app_data) / "Programs" / "WorkBuddy")
        roots.append(Path(local_app_data) / "WorkBuddy")
    program_files = str(source.get("ProgramFiles") or source.get("PROGRAMFILES") or "").strip()
    if program_files:
        roots.append(Path(program_files) / "WorkBuddy")
    script: Path | None = None
    for root in roots:
        try:
            if root.is_dir():
                script = _workbuddy_script_under(root)
        except OSError:
            script = None
        if script is not None:
            break
    if script is None:
        return None
    node = _find_workbuddy_node(source)
    if not node:
        return None
    return (node, str(script))


def ensure_embedded_cli_shims(
    bin_dir: Path,
    env: Mapping[str, str] | None = None,
    *,
    platform: str | None = None,
) -> Path | None:
    """生成（或清理）WorkBuddy 内嵌 CLI 的 `.cmd` 垫片，返回垫片路径或 None。"""
    target = bin_dir / _SHIM_NAME
    found = find_workbuddy_embedded_cli(env, platform=platform)
    if found is None:
        try:
            if target.is_file():
                head = target.read_text(encoding="utf-8", errors="replace")[:400]
                if _SHIM_MARKER in head:
                    target.unlink()
        except OSError:
            pass
        return None
    node, script = found
    content = f'@echo off\r\n{_SHIM_MARKER}\r\n"{node}" "{script}" %*\r\n'
    payload = content.encode("utf-8")
    try:
        if target.is_file() and target.read_bytes() == payload:
            return target
        bin_dir.mkdir(parents=True, exist_ok=True)
        temp = target.with_name(target.name + ".tmp")
        temp.write_bytes(payload)
        os.replace(temp, target)
        return target
    except OSError:
        return None


__all__ = [
    "EMBEDDED_BIN_DIR_NAME",
    "PROBE_TIMEOUT_S",
    "ensure_embedded_cli_shims",
    "extra_bin_dirs",
    "find_executable",
    "find_workbuddy_embedded_cli",
    "has_config",
    "parse_command",
    "probe_custom",
    "probe_spec",
    "probe_version",
]
