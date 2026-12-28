"""本机智能体只读探测：找可执行文件、跑 `--version`、检查配置目录是否存在。

约束：
- 不读取、不复制、不上传任何凭据文件，配置探测只做路径存在性判断；
- 子进程统一隐藏控制台窗口（`CREATE_NO_WINDOW`），带超时并容忍非零退出码；
- 所有失败都退化为「不可用 / 版本未知」，不抛给调用方。
"""

from __future__ import annotations

import os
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


def _read_version(
    executable: str,
    *,
    args: Sequence[str] = ("--version",),
    runner: Callable[..., Any] = subprocess.run,
) -> tuple[str | None, bool]:
    """返回 `(版本文本, 是否只是未安装占位垫片)`。"""
    try:
        proc = runner(
            [executable, *args],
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
) -> dict[str, Any]:
    """探测一个内置白名单条目。"""
    executable = find_executable(spec.executables, env=env)
    version: str | None = None
    missing_shim = False
    if executable:
        version, missing_shim = _read_version(executable, runner=runner)
    available = executable is not None and not missing_shim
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
        "executable": executable if available else None,
        "command": None,
    }


def probe_custom(
    entry: Mapping[str, Any],
    *,
    env: Mapping[str, str] | None = None,
    runner: Callable[..., Any] = subprocess.run,
) -> dict[str, Any]:
    """探测一个用户登记的自定义智能体（命令字符串的首段作为可执行文件）。"""
    command = str(entry.get("command") or "")
    argv = parse_command(command)
    executable = find_executable([argv[0]], env=env) if argv else None
    version: str | None = None
    missing_shim = False
    if executable:
        version, missing_shim = _read_version(executable, runner=runner)
    available = executable is not None and not missing_shim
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
        "executable": executable if available else None,
        "command": command or None,
    }


__all__ = [
    "PROBE_TIMEOUT_S",
    "extra_bin_dirs",
    "find_executable",
    "has_config",
    "parse_command",
    "probe_custom",
    "probe_spec",
    "probe_version",
]
