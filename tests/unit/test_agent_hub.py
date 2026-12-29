"""智能体发现层（Agent Hub M0）单测：只读探测、启用持久化、自定义登记与容错。"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from universal_agent.agenthub import discovery
from universal_agent.agenthub.catalog import BUILTIN_AGENTS
from universal_agent.agenthub.store import (
    AGENT_HUB_FILE_NAME,
    AgentHubStore,
    AgentInvalid,
    AgentNotCustom,
    AgentNotFound,
    AgentUnavailable,
)


def _runner(stdout: str) -> Any:
    def run(*args: Any, **kwargs: Any) -> Any:
        del args, kwargs
        return SimpleNamespace(stdout=stdout, stderr="", returncode=0)

    return run


def _fake_env(home: Path) -> dict[str, str]:
    return {"HOME": str(home), "USERPROFILE": str(home), "PATH": ""}


def test_probe_spec_detects_executable_version_and_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    (home / ".claude").mkdir(parents=True)
    found: list[list[str]] = []

    def fake_find(names: Any, *, env: Any = None) -> str | None:
        del env
        found.append(list(names))
        return "C:/fake/claude.cmd" if list(names) == ["claude"] else None

    monkeypatch.setattr(discovery, "find_executable", fake_find)
    spec = next(spec for spec in BUILTIN_AGENTS if spec.id == "claude-code")
    card = discovery.probe_spec(spec, env=_fake_env(home), runner=_runner("2.1.0 (Claude Code)\n"))

    assert found[0] == ["claude"]
    assert card["id"] == "claude-code"
    assert card["available"] is True
    assert card["configured"] is True
    assert card["version"] == "2.1.0 (Claude Code)"

    codex = next(spec for spec in BUILTIN_AGENTS if spec.id == "codex")
    missing = discovery.probe_spec(codex, env=_fake_env(home), runner=_runner(""))
    assert missing["available"] is False
    assert missing["configured"] is False
    assert missing["version"] is None


def test_probe_version_tolerates_failure() -> None:
    def broken(*args: Any, **kwargs: Any) -> Any:
        del args, kwargs
        raise OSError("not executable")

    assert discovery.probe_version("C:/fake/x", runner=broken) is None
    assert discovery.probe_version("C:/fake/x", runner=_runner("  \n")) is None
    assert (
        discovery.probe_version(
            "C:/fake/copilot.EXE", runner=_runner("GitHub Copilot CLI was not found.\n")
        )
        is None
    )


def test_store_view_persists_override_and_survives_corrupt_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    (home / ".claude").mkdir(parents=True)

    def fake_find(names: Any, *, env: Any = None) -> str | None:
        del env
        for name in names:
            if name == "claude":
                return "C:/fake/claude.cmd"
        return None

    monkeypatch.setattr(discovery, "find_executable", fake_find)
    store = AgentHubStore(tmp_path / "data", env=_fake_env(home), runner=_runner("1.0.0"))
    view = store.view()
    assert view["counts"] == {"total": len(BUILTIN_AGENTS), "available": 1, "enabled": 1}
    claude = next(item for item in view["items"] if item["id"] == "claude-code")
    assert claude["enabled"] is True and claude["version"] == "1.0.0"

    # 停用后，重新扫描不会把用户手动关掉的开关又打开。
    store.set_enabled("claude-code", False)
    rescanned = store.view(rescan=True)
    claude_after = next(item for item in rescanned["items"] if item["id"] == "claude-code")
    assert claude_after["enabled"] is False

    # 新实例读取同一份文件，仍保持停用。
    reloaded = AgentHubStore(tmp_path / "data", env=_fake_env(home), runner=_runner("1.0.0"))
    claude_reloaded = next(item for item in reloaded.view()["items"] if item["id"] == "claude-code")
    assert claude_reloaded["enabled"] is False

    # 未安装的不能启用。
    with pytest.raises(AgentUnavailable):
        store.set_enabled("codex", True)
    with pytest.raises(AgentNotFound):
        store.set_enabled("no-such-agent", False)

    # 文件损坏时容错并按空状态重新探测。
    (tmp_path / "data" / AGENT_HUB_FILE_NAME).write_text("[1,2,3]", encoding="utf-8")
    recovered = store.view()
    assert recovered["counts"]["available"] == 1


def test_custom_agent_lifecycle_and_validation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(
        discovery,
        "find_executable",
        lambda names, *, env=None: "C:/fake/my-agent.exe" if list(names) == ["my-agent"] else None,
    )
    store = AgentHubStore(tmp_path / "data", env=_fake_env(home), runner=_runner("0.3.0"))

    with pytest.raises(AgentInvalid):
        store.add_custom(" ", "my-agent")
    with pytest.raises(AgentInvalid):
        store.add_custom("Bad", "my-agent\nrm -rf /")
    with pytest.raises(AgentInvalid):
        store.add_custom("Bad", "my-agent", protocol="xml")

    created = store.add_custom("My Agent", "my-agent --headless", "自定义演示", "stream-json")
    custom = next(item for item in created["items"] if item["kind"] == "custom")
    assert custom["name"] == "My Agent"
    assert custom["available"] is True and custom["configured"] is True
    assert custom["enabled"] is True and custom["version"] == "0.3.0"
    assert custom["command"] == "my-agent --headless"

    # 同 id 同命令幂等，不重复追加。
    again = store.add_custom("My Agent", "my-agent --headless", "自定义演示", "stream-json")
    assert sum(1 for item in again["items"] if item["kind"] == "custom") == 1

    store.set_enabled(custom["id"], False)
    removed = store.remove_custom(custom["id"])
    assert not any(item["kind"] == "custom" for item in removed["items"])

    with pytest.raises(AgentNotCustom):
        store.remove_custom("claude-code")
    with pytest.raises(AgentNotFound):
        store.remove_custom("custom:nope")

    # 落盘内容不包含任何凭据字段。
    saved = json.loads((tmp_path / "data" / AGENT_HUB_FILE_NAME).read_text(encoding="utf-8"))
    assert saved["format_version"] == 1
    assert "claude-code" not in json.dumps(saved.get("overrides", {}))
