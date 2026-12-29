"""智能体发现状态存储：`<data_dir>/agents.json`。

只保存探测缓存、启用覆盖与自定义智能体登记；不保存任何凭据或令牌。
所有读写容错：损坏/缺字段的文件按空状态处理，写盘走临时文件 + 原子替换。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import threading
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from universal_agent.agenthub.catalog import BUILTIN_AGENTS
from universal_agent.agenthub.discovery import (
    parse_command,
    probe_custom,
    probe_spec,
)

AGENT_HUB_FILE_NAME = "agents.json"
_MAX_CUSTOM_AGENTS = 20
_MAX_NAME_CHARS = 40
_MAX_COMMAND_CHARS = 300
_MAX_DESCRIPTION_CHARS = 200
_ALLOWED_PROTOCOLS = ("pty", "stream-json", "json")
_BUILTIN_IDS = frozenset(spec.id for spec in BUILTIN_AGENTS)
_SLUG_RE = re.compile(r"[^a-z0-9]+")


class AgentHubError(Exception):
    """发现层错误基类（路由层映射为 HTTP 错误）。"""

    code = "AGENT_HUB_ERROR"

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


class AgentNotFound(AgentHubError):
    code = "AGENT_NOT_FOUND"


class AgentInvalid(AgentHubError):
    code = "AGENT_INVALID"


class AgentUnavailable(AgentHubError):
    code = "AGENT_UNAVAILABLE"


class AgentNotCustom(AgentHubError):
    code = "AGENT_NOT_CUSTOM"


def _now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _slug(text: str) -> str:
    slug = _SLUG_RE.sub("-", text.strip().lower()).strip("-")
    return slug[:24] or "agent"


def _custom_id(name: str, command: str) -> str:
    digest = hashlib.sha1(command.encode("utf-8")).hexdigest()[:6]
    return f"custom:{_slug(name)}-{digest}"


class AgentHubStore:
    """智能体发现状态仓库。"""

    def __init__(
        self,
        data_dir: Path | str,
        *,
        env: Mapping[str, str] | None = None,
        runner: Callable[..., Any] | None = None,
        clock: Callable[[], str] | None = None,
    ) -> None:
        self.path = Path(data_dir) / AGENT_HUB_FILE_NAME
        self._env = env
        self._runner = runner or subprocess.run
        self._clock = clock or _now_iso
        self._lock = threading.Lock()

    # —— 读写 ——

    def _load_state(self) -> dict[str, Any]:
        try:
            raw = self.path.read_text(encoding="utf-8")
        except OSError:
            return {}
        try:
            data = json.loads(raw)
        except ValueError:
            return {}
        return data if isinstance(data, dict) else {}

    def _save_state(self, state: dict[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temp = self.path.with_name(self.path.name + ".tmp")
        temp.write_text(
            json.dumps(state, ensure_ascii=False, indent=2, sort_keys=True),
            encoding="utf-8",
        )
        os.replace(temp, self.path)

    def _overrides(self, state: Mapping[str, Any]) -> dict[str, bool]:
        raw = state.get("overrides")
        if not isinstance(raw, dict):
            return {}
        return {str(key): bool(value) for key, value in raw.items() if isinstance(value, bool)}

    def _custom_entries(self, state: Mapping[str, Any]) -> list[dict[str, str]]:
        raw = state.get("custom")
        if not isinstance(raw, list):
            return []
        entries: list[dict[str, str]] = []
        for item in raw:
            if not isinstance(item, dict):
                continue
            identifier = item.get("id")
            name = item.get("name")
            command = item.get("command")
            if not (
                isinstance(identifier, str) and isinstance(name, str) and isinstance(command, str)
            ):
                continue
            entry = {
                "id": identifier,
                "name": name,
                "command": command,
                "description": str(item.get("description") or ""),
                "protocol": str(item.get("protocol") or "pty"),
                "created_at": str(item.get("created_at") or ""),
            }
            if identifier.startswith("custom:") and entry["command"].strip():
                entries.append(entry)
        return entries

    # —— 探测 ——

    def _scan_builtin(self) -> list[dict[str, Any]]:
        return [probe_spec(spec, env=self._env, runner=self._runner) for spec in BUILTIN_AGENTS]

    def _view_locked(self, state: dict[str, Any], *, force_scan: bool) -> dict[str, Any]:
        cache = state.get("builtin_cache")
        scanned_at = state.get("scanned_at")
        if force_scan or not isinstance(cache, list) or not isinstance(scanned_at, str):
            cache = self._scan_builtin()
            scanned_at = self._clock()
            state["format_version"] = 1
            state["builtin_cache"] = cache
            state["scanned_at"] = scanned_at
            if not isinstance(state.get("overrides"), dict):
                state["overrides"] = {}
            if not isinstance(state.get("custom"), list):
                state["custom"] = []
            self._save_state(state)

        overrides = self._overrides(state)
        items: list[dict[str, Any]] = []
        for card in cache:
            if isinstance(card, dict) and isinstance(card.get("id"), str):
                items.append(self._with_enabled(dict(card), overrides))
        for entry in self._custom_entries(state):
            card = probe_custom(entry, env=self._env, runner=self._runner)
            items.append(self._with_enabled(card, overrides))

        available = sum(1 for item in items if item.get("available"))
        enabled = sum(1 for item in items if item.get("enabled"))
        return {
            "items": items,
            "scanned_at": scanned_at,
            "counts": {"total": len(items), "available": available, "enabled": enabled},
        }

    @staticmethod
    def _with_enabled(card: dict[str, Any], overrides: Mapping[str, bool]) -> dict[str, Any]:
        available = bool(card.get("available"))
        wanted = overrides.get(str(card.get("id")), True)
        card["available"] = available
        card["configured"] = bool(card.get("configured"))
        card["enabled"] = bool(available and wanted)
        return card

    def view(self, *, rescan: bool = False) -> dict[str, Any]:
        """返回当前发现视图；首次访问或 rescan=True 时重新探测内置 CLI。"""
        with self._lock:
            state = self._load_state()
            return self._view_locked(state, force_scan=rescan)

    # —— 变更 ——

    def set_enabled(self, agent_id: str, enabled: bool) -> dict[str, Any]:
        with self._lock:
            state = self._load_state()
            current = self._view_locked(state, force_scan=False)
            card = next((item for item in current["items"] if item.get("id") == agent_id), None)
            if card is None:
                raise AgentNotFound(f"未找到智能体：{agent_id}")
            if enabled and not card.get("available"):
                raise AgentUnavailable(f"智能体未安装或不可用：{card.get('name') or agent_id}")
            overrides = self._overrides(state)
            overrides[agent_id] = bool(enabled)
            state["format_version"] = 1
            state["overrides"] = overrides
            self._save_state(state)
            return self._view_locked(state, force_scan=False)

    def add_custom(
        self,
        name: str,
        command: str,
        description: str = "",
        protocol: str = "pty",
    ) -> dict[str, Any]:
        clean_name = name.strip()
        clean_command = command.strip()
        clean_description = description.strip()
        if not clean_name:
            raise AgentInvalid("智能体名称不能为空")
        if len(clean_name) > _MAX_NAME_CHARS:
            raise AgentInvalid(f"智能体名称不能超过 {_MAX_NAME_CHARS} 个字符")
        if not clean_command:
            raise AgentInvalid("启动命令不能为空")
        if len(clean_command) > _MAX_COMMAND_CHARS:
            raise AgentInvalid(f"启动命令不能超过 {_MAX_COMMAND_CHARS} 个字符")
        if "\n" in clean_command or "\r" in clean_command:
            raise AgentInvalid("启动命令不能包含换行")
        if len(clean_description) > _MAX_DESCRIPTION_CHARS:
            raise AgentInvalid(f"说明不能超过 {_MAX_DESCRIPTION_CHARS} 个字符")
        if protocol not in _ALLOWED_PROTOCOLS:
            raise AgentInvalid(f"不支持的输出协议：{protocol}")
        if not parse_command(clean_command):
            raise AgentInvalid("启动命令无效")

        identifier = _custom_id(clean_name, clean_command)
        with self._lock:
            state = self._load_state()
            entries = self._custom_entries(state)
            existing = next((entry for entry in entries if entry["id"] == identifier), None)
            if existing is not None:
                if existing["command"] == clean_command:
                    return self._view_locked(state, force_scan=False)
                raise AgentInvalid("已存在同名且命令不同的自定义智能体，请换一个名称")
            if len(entries) >= _MAX_CUSTOM_AGENTS:
                raise AgentInvalid(f"自定义智能体最多登记 {_MAX_CUSTOM_AGENTS} 个")
            entries.append(
                {
                    "id": identifier,
                    "name": clean_name,
                    "command": clean_command,
                    "description": clean_description,
                    "protocol": protocol,
                    "created_at": self._clock(),
                }
            )
            state["format_version"] = 1
            state["custom"] = entries
            if not isinstance(state.get("overrides"), dict):
                state["overrides"] = {}
            self._save_state(state)
            return self._view_locked(state, force_scan=False)

    def remove_custom(self, agent_id: str) -> dict[str, Any]:
        with self._lock:
            state = self._load_state()
            entries = self._custom_entries(state)
            remaining = [entry for entry in entries if entry["id"] != agent_id]
            if len(remaining) == len(entries):
                if agent_id in _BUILTIN_IDS:
                    raise AgentNotCustom("内置智能体不能删除，只能停用")
                raise AgentNotFound(f"未找到智能体：{agent_id}")
            state["format_version"] = 1
            state["custom"] = remaining
            overrides = self._overrides(state)
            overrides.pop(agent_id, None)
            state["overrides"] = overrides
            self._save_state(state)
            return self._view_locked(state, force_scan=False)


__all__ = [
    "AGENT_HUB_FILE_NAME",
    "AgentHubError",
    "AgentHubStore",
    "AgentInvalid",
    "AgentNotCustom",
    "AgentNotFound",
    "AgentUnavailable",
]
