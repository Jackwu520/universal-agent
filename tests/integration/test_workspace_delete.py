"""显式工作区磁盘删除：仅临时目录，覆盖确认、边界和兼容性。"""

from __future__ import annotations

import asyncio
import json
import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from fakes.fake_llm import FakeLlm
from universal_agent.bootstrap.application import Runtime
from universal_agent.config.settings import Settings
from universal_agent.interfaces.api.app import create_app
from universal_agent.kernel.errors import ConfigError
from universal_agent.model.registry import LlmRegistry, ModelSelection


@pytest.fixture
async def workspace_runtime(tmp_path: Path):
    a, b = tmp_path / "current", tmp_path / "project"
    a.mkdir()
    b.mkdir()
    settings = Settings(
        workspace=a,
        workspaces=(b,),
        data_dir=a / ".ua",
        skills_dir=a / ".ua" / "skills",
        memory_file=a / ".ua" / "memory.jsonl",
    )
    registry = LlmRegistry()
    registry.register(
        FakeLlm([]), name="fake", make_default=ModelSelection(provider="fake", model="m")
    )
    runtime = await Runtime.create(settings, llm=registry)
    try:
        yield runtime, a.resolve(), b.resolve()
    finally:
        await runtime.close()


async def test_delete_removes_files_registration_and_hidden_state(workspace_runtime):
    runtime, a, b = workspace_runtime
    runtime.add_workspace(b)
    runtime.hide_workspace(b)
    nested = b / "nested"
    nested.mkdir()
    (nested / "file.txt").write_text("delete fixture only", encoding="utf-8")
    app = create_app(runtime.settings, runtime=runtime, control_token="fixture-admin-token")
    with TestClient(app, client=("127.0.0.1", 50000)) as client:
        response = client.post(
            "/workspaces/delete",
            headers={"x-ua-control-token": app.state.admin_token},
            json={"path": str(b), "confirm_path": str(b)},
        )
        assert response.status_code == 200, response.text
        assert str(b) not in {item["path"] for item in response.json()["options"]}
        assert str(b) not in {item["path"] for item in response.json()["hidden"]}
    assert not b.exists()
    assert a.is_dir()
    stored = json.loads((a / ".ua" / "user_workspaces.json").read_text(encoding="utf-8"))
    assert str(b) not in stored["paths"]
    assert str(b) not in stored["hidden"]


async def test_delete_requires_confirmation_and_admin_origin(workspace_runtime):
    runtime, _, b = workspace_runtime
    marker = b / "keep.txt"
    marker.write_text("keep", encoding="utf-8")
    app = create_app(runtime.settings, runtime=runtime, control_token="fixture-admin-token")
    payload = {"path": str(b), "confirm_path": str(b)}
    headers = {"x-ua-control-token": app.state.admin_token}
    with TestClient(app, client=("127.0.0.1", 50000)) as client:
        assert client.post("/workspaces/delete", json=payload).status_code in (401, 403)
        assert (
            client.post(
                "/workspaces/delete",
                headers={**headers, "Origin": "https://evil.example"},
                json=payload,
            ).status_code
            == 403
        )
        assert (
            client.post("/workspaces/delete", headers=headers, json={"path": str(b)}).status_code
            == 422
        )
        mismatch = client.post(
            "/workspaces/delete", headers=headers, json={**payload, "confirm_path": str(b.parent)}
        )
        assert mismatch.status_code == 400
        assert "确认路径" in mismatch.text
    assert marker.read_text(encoding="utf-8") == "keep"


async def test_current_unregistered_and_ancestor_are_preserved(workspace_runtime):
    runtime, a, b = workspace_runtime
    unknown = a.parent / "unknown"
    unknown.mkdir()
    runtime.add_workspace(a.parent)
    for target in (a, a.parent, unknown):
        with pytest.raises(ConfigError):
            await runtime.delete_workspace(str(target), confirm_path=str(target))
        assert target.is_dir()
    assert b.is_dir()
    with pytest.raises(ConfigError, match="绝对路径"):
        await runtime.delete_workspace("project", confirm_path="project")


async def test_internal_and_nested_workspaces_are_preserved(workspace_runtime):
    runtime, a, b = workspace_runtime
    nested = b / "child"
    nested.mkdir()
    runtime.add_workspace(nested)
    with pytest.raises(ConfigError, match="子工作区"):
        await runtime.delete_workspace(str(b), confirm_path=str(b))
    internal = a / ".ua" / "private"
    internal.mkdir()
    runtime.add_workspace(internal)
    with pytest.raises(ConfigError, match="运行数据"):
        await runtime.delete_workspace(str(internal), confirm_path=str(internal))
    assert nested.is_dir() and internal.is_dir()


@pytest.mark.parametrize("descendant", [False, True])
async def test_session_bound_workspace_is_preserved(workspace_runtime, descendant):
    runtime, _, b = workspace_runtime
    cwd = b / "nested" if descendant else b
    cwd.mkdir(exist_ok=True)
    await runtime.new_session(title="bound", cwd=cwd, personal=False)
    with pytest.raises(ConfigError, match="仍被会话使用"):
        await runtime.delete_workspace(str(b), confirm_path=str(b))
    assert b.is_dir()


async def test_failed_delete_keeps_registration(workspace_runtime, monkeypatch):
    runtime, _, b = workspace_runtime
    runtime.add_workspace(b)

    def fail(_path):
        raise PermissionError("fixture: file in use")

    monkeypatch.setattr("universal_agent.bootstrap.application.shutil.rmtree", fail)
    with pytest.raises(ConfigError, match="登记已保留"):
        await runtime.delete_workspace(str(b), confirm_path=str(b))
    assert b.is_dir()
    assert str(b) in {item["path"] for item in runtime.workspace_options()}


async def test_directory_link_does_not_delete_target(workspace_runtime):
    runtime, a, b = workspace_runtime
    alias = a.parent / "alias"
    # Windows junction 无需开发者模式；非 Windows 使用目录 symlink。
    import os

    if os.name == "nt":
        result = await asyncio.to_thread(
            subprocess.run,
            ["cmd", "/c", "mklink", "/J", str(alias), str(b)],
            capture_output=True,
            text=True,
        )
        assert result.returncode == 0, result.stderr
    else:
        alias.symlink_to(b, target_is_directory=True)
    runtime.add_workspace(alias)
    with pytest.raises(ConfigError, match="符号链接或目录联接"):
        await runtime.delete_workspace(str(alias), confirm_path=str(b))
    assert alias.is_dir() and b.is_dir()
