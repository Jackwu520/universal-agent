"""智能体发现层（Agent Hub M0）单测：只读探测、启用持久化、自定义登记与容错。"""

from __future__ import annotations

import json
import os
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


def test_probe_spec_command_override_uses_full_argv(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    calls: list[list[str]] = []

    def fake_find(names: Any, *, env: Any = None) -> str | None:
        del env
        return "C:/fake/my-claude.cmd" if list(names) == ["my-claude"] else None

    def runner(argv: Any, **kwargs: Any) -> Any:
        del kwargs
        calls.append(list(argv))
        return SimpleNamespace(stdout="9.9.9\n", stderr="", returncode=0)

    monkeypatch.setattr(discovery, "find_executable", fake_find)
    spec = next(spec for spec in BUILTIN_AGENTS if spec.id == "claude-code")
    card = discovery.probe_spec(
        spec,
        env=_fake_env(home),
        runner=runner,
        command_override="my-claude --profile work",
    )
    assert card["available"] is True
    assert card["version"] == "9.9.9"
    assert card["executable"] == "C:/fake/my-claude.cmd"
    assert card["command"] == "my-claude --profile work"
    assert calls == [["C:/fake/my-claude.cmd", "--profile", "work", "--version"]]

    missing = discovery.probe_spec(
        spec, env=_fake_env(home), runner=runner, command_override="nope-cli --x"
    )
    assert missing["available"] is False
    assert missing["executable"] is None
    assert missing["version"] is None
    assert missing["command"] == "nope-cli --x"
    assert len(calls) == 1


def test_probe_custom_supports_command_with_arguments(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    calls: list[list[str]] = []

    def fake_find(names: Any, *, env: Any = None) -> str | None:
        del env
        return "C:/fake/node.exe" if list(names) == ["node"] else None

    def runner(argv: Any, **kwargs: Any) -> Any:
        del kwargs
        calls.append(list(argv))
        return SimpleNamespace(stdout="agent 1.4.0\n", stderr="", returncode=0)

    monkeypatch.setattr(discovery, "find_executable", fake_find)
    card = discovery.probe_custom(
        {
            "id": "custom:demo-1",
            "name": "Demo",
            "command": "node C:/fake/agent.js --stdio",
            "protocol": "json",
        },
        env=_fake_env(home),
        runner=runner,
    )
    assert card["available"] is True
    assert card["version"] == "agent 1.4.0"
    assert card["executable"] == "C:/fake/node.exe"
    assert calls == [["C:/fake/node.exe", "C:/fake/agent.js", "--stdio", "--version"]]


def test_windows_app_bin_dirs_include_codex_installed_copy(tmp_path: Path) -> None:
    local = tmp_path / "Local"
    bin_root = local / "OpenAI" / "Codex" / "bin"
    good = bin_root / "45e19b"
    good.mkdir(parents=True)
    (good / "codex.exe").write_bytes(b"")
    only_rg = bin_root / "329a9f"
    only_rg.mkdir(parents=True)
    (only_rg / "rg.exe").write_bytes(b"")

    dirs = discovery._windows_app_bin_dirs(local)
    assert good in dirs
    assert only_rg not in dirs
    assert local / "Programs" / "OpenAI" / "Codex" / "bin" in dirs
    assert local / "agy" / "bin" in dirs
    assert local / "qwen-code" / "bin" in dirs


def test_workbuddy_embedded_cli_shim_generated_and_cleaned(tmp_path: Path) -> None:
    home = tmp_path / "home"
    old_node = home / ".workbuddy" / "binaries" / "node" / "versions" / "9.0.0" / "node.exe"
    new_node = home / ".workbuddy" / "binaries" / "node" / "versions" / "22.23.4-6" / "node.exe"
    for node in (old_node, new_node):
        node.parent.mkdir(parents=True)
        node.write_bytes(b"")
    root = tmp_path / "WorkBuddy"
    script = (
        root
        / "versions"
        / "5.13.2"
        / "resources"
        / "app.asar.unpacked"
        / "cli"
        / "bin"
        / "codebuddy"
    )
    script.parent.mkdir(parents=True)
    script.write_text("#!/usr/bin/env node\n", encoding="utf-8")
    env = {**_fake_env(home), "WORKBUDDY_RESOURCES_PATH": str(root)}
    plain_env = _fake_env(home)

    assert discovery.find_workbuddy_embedded_cli(env) == (str(new_node), str(script))
    assert discovery.find_workbuddy_embedded_cli(env, platform="linux") is None

    bin_dir = tmp_path / "bin"
    shim = discovery.ensure_embedded_cli_shims(bin_dir, env=env)
    assert shim == bin_dir / "codebuddy.cmd"
    content = shim.read_text(encoding="utf-8")
    assert "rem generated-by-universal-agent-workbuddy" in content
    assert str(new_node) in content and str(script) in content and "%*" in content

    before = shim.read_bytes()
    assert discovery.ensure_embedded_cli_shims(bin_dir, env=env) == shim
    assert shim.read_bytes() == before

    # 找不到 WorkBuddy 时清理带标记的垫片，但不碰用户手写的同名文件。
    assert discovery.ensure_embedded_cli_shims(bin_dir, env=plain_env) is None
    assert not shim.exists()
    bin_dir.mkdir(parents=True, exist_ok=True)
    manual = bin_dir / "codebuddy.cmd"
    manual.write_text("@echo off\r\necho manual\r\n", encoding="utf-8")
    assert discovery.ensure_embedded_cli_shims(bin_dir, env=plain_env) is None
    assert manual.read_text(encoding="utf-8").startswith("@echo off")


def test_store_prepends_embedded_bin_dir_to_scan_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    bin_dir = tmp_path / "data" / "agenthub-bin"
    bin_dir.mkdir(parents=True)
    (bin_dir / "codebuddy.cmd").write_text("@echo off\r\n", encoding="utf-8")
    seen: list[dict[str, str]] = []

    def fake_find(names: Any, *, env: Any = None) -> str | None:
        del names
        seen.append(dict(env or {}))
        return None

    monkeypatch.setattr(discovery, "find_executable", fake_find)
    store = AgentHubStore(tmp_path / "data", env=_fake_env(home), runner=_runner(""))
    store.view()
    assert seen
    assert seen[0]["PATH"].split(os.pathsep)[0] == str(bin_dir)


def test_store_command_override_persists_refreshes_and_clears(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    calls: list[list[str]] = []

    def fake_find(names: Any, *, env: Any = None) -> str | None:
        del env
        return "C:/fake/my-claude.cmd" if list(names) == ["my-claude"] else None

    def runner(argv: Any, **kwargs: Any) -> Any:
        del kwargs
        calls.append(list(argv))
        return SimpleNamespace(stdout="5.0.0\n", stderr="", returncode=0)

    monkeypatch.setattr(discovery, "find_executable", fake_find)
    store = AgentHubStore(tmp_path / "data", env=_fake_env(home), runner=runner)
    initial = store.view()
    claude = next(item for item in initial["items"] if item["id"] == "claude-code")
    assert claude["available"] is False

    view = store.set_command_override("claude-code", "my-claude --profile work")
    claude = next(item for item in view["items"] if item["id"] == "claude-code")
    assert claude["available"] is True and claude["version"] == "5.0.0"
    assert claude["executable"] == "C:/fake/my-claude.cmd"
    assert claude["command"] == "my-claude --profile work"
    # 只重探被覆盖的条目，其它内置条目不会被再次执行 `--version`。
    assert calls == [["C:/fake/my-claude.cmd", "--profile", "work", "--version"]]

    reloaded = AgentHubStore(tmp_path / "data", env=_fake_env(home), runner=runner)
    cached = next(item for item in reloaded.view()["items"] if item["id"] == "claude-code")
    assert cached["command"] == "my-claude --profile work"
    assert cached["available"] is True

    with pytest.raises(AgentInvalid):
        store.set_command_override("claude-code", "x" * 301)
    with pytest.raises(AgentInvalid):
        store.set_command_override("claude-code", "bad\ncommand")
    with pytest.raises(AgentNotFound):
        store.set_command_override("no-such-agent", "my-claude")
    created = store.add_custom("My Agent", "my-claude")
    custom = next(item for item in created["items"] if item["kind"] == "custom")
    with pytest.raises(AgentInvalid):
        store.set_command_override(custom["id"], "my-claude --fast")

    cleared = store.clear_command_override("claude-code")
    claude = next(item for item in cleared["items"] if item["id"] == "claude-code")
    assert claude["available"] is False and claude["command"] is None
    saved = json.loads((tmp_path / "data" / AGENT_HUB_FILE_NAME).read_text(encoding="utf-8"))
    assert saved["agent_cmd_overrides"] == {}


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


def test_store_rescans_when_cached_builtin_list_is_stale(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(discovery, "find_executable", lambda names, *, env=None: None)
    data = tmp_path / "data"
    data.mkdir()
    stale = {
        "format_version": 1,  # 旧版本（无 agent_cmd_overrides、白名单 10 条）写下的缓存
        "scanned_at": "2026-01-01T00:00:00+00:00",
        "builtin_cache": [{"id": "claude-code"}],
        "overrides": {},
        "custom": [],
    }
    (data / AGENT_HUB_FILE_NAME).write_text(json.dumps(stale), encoding="utf-8")
    store = AgentHubStore(data, env=_fake_env(home), runner=_runner(""))
    view = store.view()
    assert len(view["items"]) == len(BUILTIN_AGENTS)
    assert view["scanned_at"] != "2026-01-01T00:00:00+00:00"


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
    assert saved["format_version"] == 2
    assert "claude-code" not in json.dumps(saved.get("overrides", {}))
