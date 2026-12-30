"""工作区候选隐藏登记 + 会话移出工作区归属。

隐藏只是 UI 列表过滤：绝不删 `paths` 登记、绝不碰磁盘目录、绝不改 UA_WORKSPACES；
重启后仍隐藏，重新登记或恢复后回到候选列表。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from fakes.fake_llm import FakeLlm, text_stream
from universal_agent.bootstrap.application import Runtime
from universal_agent.config.settings import Settings
from universal_agent.interfaces.api.app import create_app
from universal_agent.kernel.errors import ConfigError
from universal_agent.model.registry import LlmRegistry, ModelSelection
from universal_agent.session.events import SessionEventType


@pytest.fixture
def _workspaces(tmp_path: Path) -> tuple[Path, Path, Path]:
    """A 是配置默认执行根，B 在白名单里，C 是用户本机登记目录。"""
    a = tmp_path / "a"
    b = tmp_path / "b"
    c = tmp_path / "c"
    for path in (a, b, c):
        path.mkdir()
    return a.resolve(), b.resolve(), c.resolve()


def _settings(a: Path, b: Path) -> Settings:
    data = a / ".ua"
    return Settings(
        workspace=a,
        workspaces=(b,),
        data_dir=data,
        skills_dir=data / "skills",
        memory_file=data / "memory.jsonl",
    )


async def _runtime(a: Path, b: Path, *, model: FakeLlm | None = None) -> Runtime:
    registry = LlmRegistry()
    registry.register(
        model or FakeLlm([]), name="fake", make_default=ModelSelection(provider="fake", model="m")
    )
    return await Runtime.create(_settings(a, b), llm=registry)


def _headers(app) -> dict[str, str]:
    return {"x-ua-control-token": app.state.admin_token}  # type: ignore[attr-defined]


async def test_hide_removes_option_without_touching_disk_or_paths(
    _workspaces: tuple[Path, Path, Path],
) -> None:
    a, b, c = _workspaces
    marker = b / "keep.txt"
    marker.write_text("untouched", encoding="utf-8")
    runtime = await _runtime(a, b)
    try:
        runtime.add_workspace(c)
        app = create_app(_settings(a, b), runtime=runtime)
        with TestClient(app, client=("127.0.0.1", 50000)) as client:
            headers = _headers(app)
            before = client.get("/workspaces").json()
            assert before["hidden"] == []
            assert {item["path"] for item in before["options"]} >= {str(a), str(b), str(c)}
            paths_before = json.loads(
                (a / ".ua" / "user_workspaces.json").read_text(encoding="utf-8")
            )["paths"]

            hidden_view = client.request(
                "DELETE", "/workspaces", headers=headers, json={"path": str(b)}
            )
            assert hidden_view.status_code == 200, hidden_view.text
            view = hidden_view.json()
            assert str(b) not in {item["path"] for item in view["options"]}
            assert str(c) in {item["path"] for item in view["options"]}
            [hidden] = [item for item in view["hidden"] if item["path"] == str(b)]
            assert hidden["name"] == "b"
            assert hidden["exists"] is True
            assert hidden["current"] is False

            stored = json.loads((a / ".ua" / "user_workspaces.json").read_text(encoding="utf-8"))
            assert stored["paths"] == paths_before
            assert str(b) in stored["hidden"]
            assert b.is_dir() and marker.read_text(encoding="utf-8") == "untouched"
            # 隐藏后不能以该目录新建项目会话
            rejected = client.post(
                "/sessions", json={"personal": False, "workspace_root": str(b)}
            )
            assert rejected.status_code == 400
    finally:
        await runtime.close()


async def test_hide_survives_runtime_restart(
    _workspaces: tuple[Path, Path, Path],
) -> None:
    a, b, c = _workspaces
    runtime = await _runtime(a, b)
    try:
        runtime.add_workspace(c)
        runtime.hide_workspace(b)
        runtime.hide_workspace(c)
    finally:
        await runtime.close()

    # 旧格式：只有 paths、没有 hidden 时也能正常读取（向后兼容）。
    legacy = a / ".ua" / "user_workspaces.json"
    raw = json.loads(legacy.read_text(encoding="utf-8"))
    assert "hidden" in raw

    restarted = await _runtime(a, b)
    try:
        options = {item["path"] for item in restarted.workspace_options()}
        assert str(b) not in options
        assert str(c) not in options
        assert str(a) in options
        assert {str(b), str(c)} <= {
            item["path"] for item in restarted.hidden_workspace_options()
        }
        assert c in restarted._user_workspaces
        assert b.is_dir() and c.is_dir()
    finally:
        await restarted.close()

    legacy.write_text(json.dumps({"paths": [str(c)]}), encoding="utf-8")
    compat = await _runtime(a, b)
    try:
        assert compat._hidden_workspaces == set()
        assert str(c) in {item["path"] for item in compat.workspace_options()}
    finally:
        await compat.close()


async def test_current_execution_root_cannot_be_hidden(
    _workspaces: tuple[Path, Path, Path],
) -> None:
    a, b, _ = _workspaces
    runtime = await _runtime(a, b)
    try:
        with pytest.raises(ConfigError, match="当前执行根不能从候选列表隐藏"):
            runtime.hide_workspace(a)
        with pytest.raises(ConfigError, match="不是可用的工作区候选"):
            runtime.hide_workspace(a.parent / "never-registered")
        app = create_app(_settings(a, b), runtime=runtime)
        with TestClient(app, client=("127.0.0.1", 50000)) as client:
            rejected = client.request(
                "DELETE", "/workspaces", headers=_headers(app), json={"path": str(a)}
            )
            assert rejected.status_code == 400
            assert "当前执行根不能从候选列表隐藏" in rejected.text
            assert str(a) in {item["path"] for item in client.get("/workspaces").json()["options"]}
    finally:
        await runtime.close()


async def test_readd_hidden_path_clears_hidden(
    _workspaces: tuple[Path, Path, Path],
) -> None:
    a, b, c = _workspaces
    runtime = await _runtime(a, b)
    try:
        runtime.add_workspace(c)
        runtime.hide_workspace(b)
        runtime.hide_workspace(c)
        app = create_app(_settings(a, b), runtime=runtime)
        with TestClient(app, client=("127.0.0.1", 50000)) as client:
            headers = _headers(app)
            added = client.post("/workspaces", headers=headers, json={"path": str(c)})
            assert added.status_code == 200, added.text
            view = client.get("/workspaces").json()
            assert str(c) in {item["path"] for item in view["options"]}
            assert str(b) in {item["path"] for item in view["hidden"]}
            assert str(c) not in {item["path"] for item in view["hidden"]}
            stored = json.loads((a / ".ua" / "user_workspaces.json").read_text(encoding="utf-8"))
            assert str(c) in stored["paths"] and str(c) not in stored["hidden"]
    finally:
        await runtime.close()


async def test_restore_all_and_single_path(
    _workspaces: tuple[Path, Path, Path],
) -> None:
    a, b, c = _workspaces
    runtime = await _runtime(a, b)
    try:
        runtime.add_workspace(c)
        runtime.hide_workspace(b)
        runtime.hide_workspace(c)
        app = create_app(_settings(a, b), runtime=runtime)
        with TestClient(app, client=("127.0.0.1", 50000)) as client:
            headers = _headers(app)
            one = client.post(
                "/workspaces/restore", headers=headers, json={"path": str(b)}
            )
            assert one.status_code == 200, one.text
            view = one.json()
            assert str(b) in {item["path"] for item in view["options"]}
            assert str(c) in {item["path"] for item in view["hidden"]}

            all_restored = client.post("/workspaces/restore", headers=headers, json={})
            assert all_restored.status_code == 200, all_restored.text
            view = all_restored.json()
            assert view["hidden"] == []
            assert {str(a), str(b), str(c)} <= {
                item["path"] for item in view["options"]
            }
            stored = json.loads((a / ".ua" / "user_workspaces.json").read_text(encoding="utf-8"))
            assert stored["hidden"] == []
            assert str(c) in stored["paths"]
    finally:
        await runtime.close()


async def test_session_detach_keeps_event_history_and_busy_guard(
    _workspaces: tuple[Path, Path, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    a, b, _ = _workspaces
    runtime = await _runtime(a, b, model=FakeLlm([text_stream("你好")]))
    try:
        created = await runtime.new_session(title="项目会话", personal=False, cwd=b)
        sid = str(created.session_id)
        created.append(SessionEventType.TURN_START, {"turn": 1, "permission": "allow"})
        await created.flush(durable=True)
        before = await runtime.open_session(sid)
        seqs_before = [event.seq for event in before.events]
        assert len(seqs_before) > 0

        app = create_app(_settings(a, b), runtime=runtime)
        with TestClient(app, client=("127.0.0.1", 50000)) as client:
            headers = _headers(app)
            import universal_agent.interfaces.api.app as app_module

            with monkeypatch.context() as patch:
                patch.setattr(
                    app_module, "_workspace_occupants", lambda state: [{"session_id": "other"}]
                )
                busy = client.post(
                    f"/sessions/{sid}/workspace", headers=headers, json={"detach": True}
                )
                assert busy.status_code == 409
                assert busy.json()["detail"]["code"] == "WORKSPACE_BUSY"

            detached = client.post(
                f"/sessions/{sid}/workspace", headers=headers, json={"detach": True}
            )
            assert detached.status_code == 200, detached.text
            assert detached.json()["personal"] is True
            assert detached.json()["cwd"] is None

            after = await runtime.open_session(sid)
            assert [event.seq for event in after.events] == seqs_before
            assert after.meta.personal is True and after.meta.cwd is None
            assert b.is_dir()
    finally:
        await runtime.close()
