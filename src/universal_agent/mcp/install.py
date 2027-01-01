"""Trusted local MCP packages, installed outside the application and its environment.

mcp.json remains the membership/source of truth. Package metadata is immutable build
output, not a second enabled-state registry. A venv is isolation, NOT a sandbox.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import shutil
import uuid
import venv
from collections.abc import Callable
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from universal_agent.kernel.fs import atomic_write_text
from universal_agent.mcp.client import McpServerSpec
from universal_agent.security.permission import DangerLevel

_MARKER = "ua-local-plugin:"
_IGNORED = {
    ".git",
    ".venv",
    "node_modules",
    "__pycache__",
    ".pytest_cache",
    ".ruff_cache",
    "dist",
    "build",
    ".tmp",
}


class PluginManifest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    schema_version: Literal[1] = 1
    id: str = Field(pattern=r"^[a-z][a-z0-9-]{1,47}$")
    name: str = Field(min_length=1, max_length=100)
    version: str = Field(min_length=1, max_length=40)
    description: str = Field(default="", max_length=2000)
    module: str = Field(pattern=r"^[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*$")
    panel: Literal["panel.html"] | None = None
    panel_tools: list[str] = Field(default_factory=list, max_length=50)
    agent_tools: list[str] = Field(default_factory=list, max_length=50)
    read_tools: list[str] = Field(default_factory=list, max_length=50)


def default_plugin_home() -> Path:
    if os.environ.get("UA_PLUGIN_HOME"):
        return Path(os.environ["UA_PLUGIN_HOME"]).expanduser().resolve()
    if os.name == "nt":
        return (
            Path(os.environ.get("LOCALAPPDATA", str(Path.home() / "AppData/Local")))
            / "UniversalAgent/plugins"
        )
    return (
        Path(os.environ.get("XDG_DATA_HOME", str(Path.home() / ".local/share")))
        / "universal-agent/plugins"
    )


def _no_links(path: Path) -> None:
    for item in (path, *path.parents):
        if item.is_symlink() or item.is_junction():
            raise ValueError(f"插件路径不能经过符号链接或 junction：{item}")


def _remove_managed(path: Path, parent: Path) -> None:
    """Only ever remove an explicitly verified descendant of our package directory."""
    _no_links(parent)
    _no_links(path)
    target, root = path.resolve(), parent.resolve()
    if target == root or not target.is_relative_to(root):
        raise ValueError("拒绝删除托管目录外的路径")
    if target.exists():
        shutil.rmtree(target)


def _read_manifest(source: Path) -> PluginManifest:
    _no_links(source)
    manifest = source / "plugin.json"
    _no_links(manifest)
    if not manifest.is_file() or manifest.stat().st_size > 64 * 1024:
        raise ValueError("请选择包含 plugin.json 的本地插件目录")
    return PluginManifest.model_validate_json(manifest.read_text(encoding="utf-8-sig"))


def _snapshot(source: Path, target: Path) -> None:
    # Reject links before copy; do not follow a junction into an unrelated user's folder.
    for root, dirs, files in os.walk(source, followlinks=False):
        dirs[:] = [d for d in dirs if d not in _IGNORED and not d.endswith(".egg-info")]
        for name in [*dirs, *files]:
            _no_links(Path(root) / name)
    shutil.copytree(source, target, ignore=shutil.ignore_patterns(*_IGNORED, "*.egg-info"))


async def _blocking_step(function: Callable[..., None], *args: Any) -> None:
    """Cancellation cannot interrupt a thread; finish its writes before rollback."""
    task = asyncio.create_task(asyncio.to_thread(function, *args))
    try:
        await asyncio.shield(task)
    except asyncio.CancelledError:
        # Repeated cancellation must not race a still-running copy/venv builder.
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                continue
            except Exception:
                break
        if not task.cancelled():
            task.exception()
        raise


async def _run_install(command: list[str], *, env: dict[str, str], log: Path) -> None:
    log.parent.mkdir(parents=True, exist_ok=True)
    with log.open("ab") as output:
        proc = await asyncio.create_subprocess_exec(*command, env=env, stdout=output, stderr=output)
        try:
            code = await asyncio.wait_for(proc.wait(), timeout=600)
        except BaseException:
            if proc.returncode is None:
                proc.kill()
            await proc.wait()
            raise
    if code:
        # Keep untrusted build output out of API responses (it may contain credentials).
        raise ValueError(f"插件依赖安装失败（退出码 {code}），请查看 {log}")


class LocalPluginInstaller:
    def __init__(self, config: Path | None, home: Path | None = None) -> None:
        self.config = config
        self.home = (home or default_plugin_home()).absolute()

    def _load(self) -> tuple[Any, list[dict[str, Any]]]:
        if self.config is None:
            raise ValueError("请先配置 UA_MCP_SERVERS_FILE")
        if not self.config.exists() or not self.config.read_text(encoding="utf-8-sig").strip():
            return {"servers": []}, []
        data = json.loads(self.config.read_text(encoding="utf-8-sig"))
        values = (
            data
            if isinstance(data, list)
            else data.get("servers", data.get("mcp_servers"))
            if isinstance(data, dict)
            else None
        )
        if not isinstance(values, list) or not all(isinstance(v, dict) for v in values):
            raise ValueError("MCP 配置格式无效，未作任何覆盖")
        return data, list(values)

    def _save(self, data: Any, servers: list[dict[str, Any]]) -> None:
        if self.config is None:
            raise ValueError("请先配置 UA_MCP_SERVERS_FILE")
        if isinstance(data, dict):
            data["servers" if "servers" in data or "mcp_servers" not in data else "mcp_servers"] = (
                servers
            )
        else:
            data = servers
        self.config.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text(self.config, json.dumps(data, ensure_ascii=False, indent=2))

    def preview(self, source: str) -> dict[str, Any]:
        path = Path(source).expanduser().absolute()
        manifest = _read_manifest(path)
        if self.home.resolve().is_relative_to(path.resolve()):
            raise ValueError("插件源码不能包含插件安装目录")
        if not (path / "pyproject.toml").is_file():
            raise ValueError("插件缺少 pyproject.toml")
        return {
            **manifest.model_dump(),
            "source": str(path),
            "warning": "安装会执行该插件的 Python 构建代码，并从包索引下载依赖；插件以当前用户权限运行，独立环境不等于安全沙箱。仅安装你信任的本地代码。",
        }

    def installed(self, plugin_id: str) -> tuple[PluginManifest, Path, dict[str, Any]]:
        if not re.fullmatch(r"[a-z][a-z0-9-]{1,47}", plugin_id):
            raise KeyError("无效的插件 ID")
        _, entries = self._load()
        raw = next((r for r in entries if r.get("_comment") == _MARKER + plugin_id), None)
        if raw is None:
            raise KeyError(f"插件未安装：{plugin_id}")
        source = Path(str(raw.get("cwd", ""))).absolute()
        _no_links(source)
        package_root = self.home / "packages" / plugin_id
        if source.name != "source" or not source.resolve().is_relative_to(package_root.resolve()):
            raise ValueError("插件配置指向托管目录外，拒绝访问或删除")
        manifest = _read_manifest(source)
        if manifest.id != plugin_id or raw.get("name") != f"plugin-{plugin_id}":
            raise ValueError("插件登记与安装包不一致")
        return manifest, source, raw

    def list(self) -> list[dict[str, Any]]:
        _, entries = self._load()
        result = []
        for raw in entries:
            marker = str(raw.get("_comment", ""))
            if not marker.startswith(_MARKER):
                continue
            plugin_id = marker[len(_MARKER) :]
            try:
                manifest, source, _ = self.installed(plugin_id)
                result.append(
                    {
                        **manifest.model_dump(),
                        "source": str(source),
                        "data_dir": str(self.home / "data" / plugin_id),
                        "server_name": raw["name"],
                    }
                )
            except (KeyError, ValueError, OSError) as exc:
                result.append(
                    {
                        "id": plugin_id,
                        "name": plugin_id,
                        "server_name": raw.get("name", ""),
                        "error": str(exc),
                    }
                )
        return result

    async def install(self, source: str, *, trusted: bool) -> dict[str, Any]:
        if not trusted:
            raise ValueError("必须明确确认信任插件代码后才能安装")
        preview = self.preview(source)
        manifest = PluginManifest.model_validate(
            {k: preview[k] for k in PluginManifest.model_fields}
        )
        server_name = f"plugin-{manifest.id}"
        _, existing = self._load()
        if any(
            r.get("name") == server_name or r.get("_comment") == _MARKER + manifest.id
            for r in existing
        ):
            raise ValueError("该插件已安装或名称已被占用；请先卸载旧版本（数据会保留）")
        _no_links(self.home)
        package = self.home / "packages" / manifest.id / uuid.uuid4().hex
        package.mkdir(parents=True)
        data_dir = self.home / "data" / manifest.id
        _no_links(data_dir)
        data_dir.mkdir(parents=True, exist_ok=True)
        committed = False
        try:
            snapshot = package / "source"
            await _blocking_step(_snapshot, Path(preview["source"]), snapshot)
            if _read_manifest(snapshot) != manifest:
                raise ValueError("安装期间插件清单发生变化，请重新预览")
            environment = package / "venv"
            await _blocking_step(venv.EnvBuilder(with_pip=True).create, environment)
            python = environment / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
            safe_keys = {
                "PATH",
                "SYSTEMROOT",
                "WINDIR",
                "COMSPEC",
                "PATHEXT",
                "TEMP",
                "TMP",
                "HOME",
                "USERPROFILE",
                "LOCALAPPDATA",
                "APPDATA",
                "LANG",
            }
            env = {k: v for k, v in os.environ.items() if k.upper() in safe_keys}
            env["PYTHONIOENCODING"] = "utf-8"
            await _run_install(
                [
                    str(python),
                    "-m",
                    "pip",
                    "--isolated",
                    "install",
                    "--disable-pip-version-check",
                    str(snapshot),
                ],
                env=env,
                log=self.home / "logs" / f"{manifest.id}-{package.name}.log",
            )
            await _run_install(
                [str(python), "-m", "pip", "freeze", "--all"],
                env=env,
                log=package / "requirements-resolved.txt",
            )
            spec = McpServerSpec(
                name=server_name,
                command=[str(python), "-I", "-m", manifest.module],
                cwd=str(snapshot),
                env={"UA_PLUGIN_DATA": str(data_dir), "PYTHONIOENCODING": "utf-8"},
                enabled=True,
                inherit_env=False,
                prefix=manifest.id.replace("-", "_"),
                include=manifest.agent_tools,
                danger_by_tool={
                    name: DangerLevel.READ
                    for name in manifest.read_tools
                    if name in manifest.agent_tools
                },
                timeout_s=120,
                _comment=_MARKER + manifest.id,
            )
            # Re-read AFTER the long build; preserve unrelated servers and manual edits.
            original, entries = self._load()
            if any(
                r.get("name") == server_name or r.get("_comment") == _MARKER + manifest.id
                for r in entries
            ):
                raise ValueError("安装期间发生重复登记，未覆盖原配置")
            entries.append(spec.model_dump(mode="json", by_alias=True, exclude_none=True))
            self._save(original, entries)
            committed = True
            return next(p for p in self.list() if p["id"] == manifest.id)
        finally:
            if not committed:
                _remove_managed(package, self.home / "packages")

    def uninstall(self, plugin_id: str) -> dict[str, Any]:
        """Caller must first stop/drain the MCP server. User data is NEVER deleted here."""
        _, source, raw = self.installed(plugin_id)
        original, entries = self._load()
        self._save(original, [r for r in entries if r.get("name") != raw["name"]])
        warning = None
        try:
            _remove_managed(source.parent, self.home / "packages")
        except OSError as exc:
            warning = f"已撤销登记，但环境目录清理失败：{exc}"
        return {
            "ok": True,
            "id": plugin_id,
            "data_preserved": True,
            "data_dir": str(self.home / "data" / plugin_id),
            "warning": warning,
        }


async def _main() -> None:
    parser = argparse.ArgumentParser(
        description="Install a trusted local MCP plugin (never git commit/push)"
    )
    parser.add_argument("action", choices=["preview", "install", "list"])
    parser.add_argument("--source", default="")
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--home", type=Path)
    parser.add_argument("--trust", action="store_true")
    args = parser.parse_args()
    installer = LocalPluginInstaller(args.config, args.home)
    result = (
        await installer.install(args.source, trusted=args.trust)
        if args.action == "install"
        else installer.preview(args.source)
        if args.action == "preview"
        else installer.list()
    )
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    asyncio.run(_main())
