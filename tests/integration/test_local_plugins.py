"""Local plugin lifecycle: isolated fixtures only, no pip/network or real-user deletion."""

from __future__ import annotations

import asyncio
import json
import os
import sys
import threading
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from fakes.fake_llm import FakeLlm
from universal_agent.bootstrap.application import Runtime
from universal_agent.config.settings import Settings
from universal_agent.interfaces.api.app import create_app
from universal_agent.mcp import install as module
from universal_agent.mcp.install import LocalPluginInstaller
from universal_agent.model.registry import LlmRegistry, ModelSelection

SERVER = Path(__file__).parents[1] / "fixtures" / "mcp_echo_server.py"


def source_at(root: Path) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / "plugin.json").write_text(
        json.dumps(
            {
                "id": "fixture-module",
                "name": "Fixture",
                "version": "1",
                "module": "fixture_module",
                "panel": "panel.html",
                "agent_tools": ["echo"],
                "panel_tools": ["echo"],
                "read_tools": ["echo"],
            }
        ),
        encoding="utf-8",
    )
    (root / "pyproject.toml").write_text(
        '[project]\nname="fixture-module"\nversion="1"', encoding="utf-8"
    )
    (root / "panel.html").write_text("<html>fixture</html>", encoding="utf-8")
    return root


@pytest.fixture
def installer(tmp_path: Path, monkeypatch):
    home = tmp_path / "external-home"
    monkeypatch.setenv("UA_PLUGIN_HOME", str(home))
    value = LocalPluginInstaller(tmp_path / "state" / "mcp.json", home)

    def create(_builder, directory):
        python = Path(directory) / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        python.parent.mkdir(parents=True)
        python.write_text("not executed in this test", encoding="utf-8")

    monkeypatch.setattr(module.venv.EnvBuilder, "create", create)
    monkeypatch.setattr(module, "_run_install", AsyncMock())
    return value


async def test_install_trust_preview_and_isolated_configuration(installer, tmp_path):
    source = source_at(tmp_path / "source")
    original = {
        "note": "preserve",
        "servers": [{"name": "existing", "command": ["not-run"], "enabled": False}],
    }
    installer.config.parent.mkdir()
    installer.config.write_text(json.dumps(original), encoding="utf-8")
    assert installer.preview(str(source))["id"] == "fixture-module"
    module._run_install.assert_not_awaited()
    with pytest.raises(ValueError, match="信任"):
        await installer.install(str(source), trusted=False)
    result = await installer.install(str(source), trusted=True)
    config = json.loads(installer.config.read_text(encoding="utf-8"))
    assert config["note"] == "preserve" and config["servers"][0] == original["servers"][0]
    raw = config["servers"][1]
    assert raw["inherit_env"] is False and raw["include"] == ["echo"]
    assert raw["env"]["UA_PLUGIN_DATA"] == str(installer.home / "data" / "fixture-module")
    assert Path(raw["command"][0]).is_relative_to(installer.home)
    assert Path(result["source"]) != source and source.is_dir()
    assert (Path(result["source"]) / "panel.html").is_file()
    with pytest.raises(ValueError, match="已安装"):
        await installer.install(str(source), trusted=True)


async def test_failed_build_rolls_back_and_preserves_existing_data(
    installer, tmp_path, monkeypatch
):
    source = source_at(tmp_path / "source")
    data = installer.home / "data" / "fixture-module"
    data.mkdir(parents=True)
    marker = data / "knowledge.sqlite3"
    marker.write_bytes(b"existing knowledge")
    monkeypatch.setattr(module, "_run_install", AsyncMock(side_effect=ValueError("build failed")))
    with pytest.raises(ValueError, match="build failed"):
        await installer.install(str(source), trusted=True)
    assert not installer.config.exists()
    assert not list((installer.home / "packages" / "fixture-module").iterdir())
    assert marker.read_bytes() == b"existing knowledge"
    assert source.is_dir()


async def test_uninstall_preserves_data_and_source_and_other_servers(installer, tmp_path):
    source = source_at(tmp_path / "source")
    result = await installer.install(str(source), trusted=True)
    data = Path(result["data_dir"])
    (data / "document.txt").write_text("keep", encoding="utf-8")
    original, entries = installer._load()
    entries.append({"name": "other", "command": ["other"]})
    installer._save(original, entries)
    deleted = installer.uninstall("fixture-module")
    assert deleted["data_preserved"] is True and source.is_dir()
    assert (data / "document.txt").read_text(encoding="utf-8") == "keep"
    assert not Path(result["source"]).parent.exists()
    assert installer._load()[1] == [{"name": "other", "command": ["other"]}]


async def test_invalid_config_and_path_escape_do_not_modify_files(installer, tmp_path):
    source = source_at(tmp_path / "source")
    installer.config.parent.mkdir()
    installer.config.write_text('{"servers":"bad"}', encoding="utf-8")
    with pytest.raises(ValueError, match="格式"):
        await installer.install(str(source), trusted=True)
    assert installer.config.read_text(encoding="utf-8") == '{"servers":"bad"}'
    installer.config.write_text(
        json.dumps(
            {
                "servers": [
                    {
                        "name": "plugin-fixture-module",
                        "_comment": "ua-local-plugin:fixture-module",
                        "cwd": str(source),
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="托管目录"):
        installer.uninstall("fixture-module")
    assert source.is_dir()
    with pytest.raises(KeyError):
        installer.installed("../../source")


async def runtime_at(tmp_path: Path, *, allowed: bool) -> Runtime:
    registry = LlmRegistry()
    registry.register(
        FakeLlm([]), name="fake", make_default=ModelSelection(provider="fake", model="fixture")
    )
    settings = Settings(
        workspace=tmp_path,
        data_dir=tmp_path / "state",
        skills_dir=tmp_path / "skills",
        memory_file=tmp_path / "state/memory.jsonl",
        mcp_servers_file=tmp_path / "state/mcp.json",
        allow_external_tools=allowed,
        task_driver=False,
    )
    return await Runtime.create(settings, llm=registry)


async def prepared(installer, tmp_path):
    source = source_at(tmp_path / "source")
    result = await installer.install(str(source), trusted=True)
    original, entries = installer._load()
    entries[-1]["command"] = [sys.executable, str(SERVER)]
    installer._save(original, entries)
    return result


async def test_hot_install_and_panel_reuse_mcp_gates_and_schema(installer, tmp_path, monkeypatch):
    runtime = await runtime_at(tmp_path, allowed=True)
    result = await prepared(installer, tmp_path)
    monkeypatch.setattr(runtime._plugin_installer, "install", AsyncMock(return_value=result))
    try:
        installed = await runtime.install_local_plugin(str(tmp_path / "source"), trusted=True)
        assert installed["runtime"]["enabled"] is True
        assert "fixture_module_echo" in runtime.tools.names
        assert "fixture_module_fail" not in runtime.tools.names
        with pytest.raises(ValueError, match="未声明"):
            await runtime.call_local_plugin_panel("fixture-module", "fail", {})
        with pytest.raises(ValidationError):
            await runtime.call_local_plugin_panel("fixture-module", "echo", {"text": 123})
        assert (await runtime.call_local_plugin_panel("fixture-module", "echo", {"text": "local"}))[
            "text"
        ] == "echo:local"
        await runtime.set_external_tools_enabled(False)
        with pytest.raises(ValueError, match="未启用"):
            await runtime.call_local_plugin_panel("fixture-module", "echo", {"text": "denied"})
        await runtime.uninstall_local_plugin("fixture-module")
        assert not runtime._mcp_records and "fixture_module_echo" not in runtime.tools.names
        assert await asyncio.to_thread(Path(result["data_dir"]).exists)
    finally:
        await runtime.close()


async def test_admin_gate_does_not_start_installed_plugin(installer, tmp_path, monkeypatch):
    runtime = await runtime_at(tmp_path, allowed=False)
    result = await prepared(installer, tmp_path)
    monkeypatch.setattr(runtime._plugin_installer, "install", AsyncMock(return_value=result))
    try:
        item = await runtime.install_local_plugin("unused", trusted=True)
        assert item["runtime"]["ok"] is False and item["runtime"]["enabled"] is False
        assert runtime._mcp_records["plugin-fixture-module"].client is None
        assert "fixture_module_echo" not in runtime.tools.names
    finally:
        await runtime.close()


async def test_api_token_origin_panel_csp_and_no_trust(installer, tmp_path):
    await prepared(installer, tmp_path)
    runtime = await runtime_at(tmp_path, allowed=False)
    try:
        app = create_app(runtime.settings, runtime=runtime, control_token="fixture-admin")
        with TestClient(app, client=("127.0.0.1", 50000)) as client:
            assert client.get("/plugins").status_code == 403
            headers = {"x-ua-control-token": "fixture-admin"}
            assert (
                client.get(
                    "/plugins", headers={**headers, "origin": "https://evil.example"}
                ).status_code
                == 403
            )
            assert client.get("/plugins", headers=headers).json()[0]["id"] == "fixture-module"
            panel = client.get("/plugins/fixture-module/panel", headers=headers)
            assert panel.status_code == 200
            assert "sandbox allow-scripts" in panel.headers["content-security-policy"]
            assert "connect-src 'none'" in panel.headers["content-security-policy"]
            assert panel.headers["referrer-policy"] == "no-referrer"
            response = client.post(
                "/plugins/install", headers=headers, json={"path": str(tmp_path / "source")}
            )
            assert response.status_code == 409 and "信任" in response.text
            denied = client.post(
                "/plugins/fixture-module/call",
                headers=headers,
                json={"tool": "echo", "arguments": {"text": "denied"}},
            )
            assert denied.status_code == 409
    finally:
        await runtime.close()


async def test_queued_enable_cannot_resurrect_removed_record(installer, tmp_path):
    await prepared(installer, tmp_path)
    runtime = await runtime_at(tmp_path, allowed=True)
    try:
        record = runtime._mcp_records["plugin-fixture-module"]
        await runtime.set_mcp_server_enabled(record.name, False)
        await record.lock.acquire()
        enable = asyncio.create_task(runtime.set_mcp_server_enabled(record.name, True))
        await asyncio.sleep(0)
        runtime._mcp_records.pop(record.name)
        record.lock.release()
        result = await enable
        assert result["ok"] is False and record.client is None
    finally:
        await runtime.close()


@pytest.mark.parametrize("phase", ["snapshot", "venv"])
async def test_cancel_waits_for_blocking_writer_before_rollback(
    installer, tmp_path, monkeypatch, phase
):
    source = source_at(tmp_path / "source")
    started, release = threading.Event(), threading.Event()
    owner, name = (
        (module, "_snapshot") if phase == "snapshot" else (module.venv.EnvBuilder, "create")
    )
    original = getattr(owner, name)

    def slow(*args):
        started.set()
        if not release.wait(5):
            raise TimeoutError("test did not release its writer")
        original(*args)

    monkeypatch.setattr(owner, name, slow)
    task = asyncio.create_task(installer.install(str(source), trusted=True))
    try:
        assert await asyncio.to_thread(started.wait, 5)
        task.cancel()
        await asyncio.sleep(0)
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done(), "rollback must wait for the non-cancellable writer"
    finally:
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=10)
    assert not installer.config.exists()
    assert not list((installer.home / "packages" / "fixture-module").iterdir())
    assert source.is_dir()
    module._run_install.assert_not_awaited()


async def test_close_serializes_with_plugin_membership_removal(installer, tmp_path, monkeypatch):
    await prepared(installer, tmp_path)
    runtime = await runtime_at(tmp_path, allowed=False)
    stop = AsyncMock(wraps=runtime.lifecycle.stop)
    monkeypatch.setattr(runtime.lifecycle, "stop", stop)
    record = runtime._mcp_records["plugin-fixture-module"]
    await record.lock.acquire()
    uninstall = asyncio.create_task(runtime.uninstall_local_plugin("fixture-module"))
    closing = None
    try:
        await asyncio.sleep(0)
        assert runtime._plugin_lock.locked()
        closing = asyncio.create_task(runtime.close())
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert runtime._runtime_closed and not closing.done()
    finally:
        record.lock.release()
        await uninstall
        if closing:
            await closing
        await runtime.close()
    stop.assert_awaited_once()
    assert not runtime._mcp_records
    with pytest.raises(ValueError, match="已关闭"):
        await runtime.uninstall_local_plugin("fixture-module")
