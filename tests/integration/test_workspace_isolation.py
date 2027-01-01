"""工作区可靠性回归：跨项目撤销、个人会话隔离、后台执行根与恢复。

对应审查报告 `E:/ua-extras/UA_WORKSPACE_RELIABILITY_REVIEW_20261228.md` 的
P0-01 / P0-02 / P0-03 / P1-01 / P1-02。断言只认实际磁盘状态，不认接口返回成功。
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from fakes.fake_llm import FakeLlm, text_stream, tool_stream
from universal_agent.bootstrap.application import (
    Runtime,
    WorkspaceBindingError,
)
from universal_agent.bootstrap.persistent import RuntimeTaskHost
from universal_agent.config.settings import Settings
from universal_agent.interfaces.api.app import create_app
from universal_agent.model.registry import LlmRegistry, ModelSelection
from universal_agent.security.permission import PermissionMode
from universal_agent.tool.definitions.edit_guard import ReadObservation
from universal_agent.tool.definitions.files import build_file_tools
from universal_agent.tool.execution.changes import (
    APPLIED,
    FAILED,
    WORKSPACE_OWNERSHIP_MISMATCH,
    ChangeError,
    ChangeJournal,
    reconcile_intents,
    revert_record,
    sha256_hex,
)
from universal_agent.tool.execution.local import LocalExecution, Workspace


def _settings(a: Path, b: Path, tmp_path: Path) -> Settings:
    data = tmp_path / "data"
    data.mkdir(exist_ok=True)
    return Settings(
        workspace=a,
        workspaces=(b,),
        data_dir=data,
        skills_dir=data / "skills",
        memory_file=data / "memory.jsonl",
        permission=PermissionMode.ALLOW,
    )


async def _runtime(settings: Settings, *, model: FakeLlm | None = None) -> Runtime:
    registry = LlmRegistry()
    registry.register(
        model or FakeLlm([text_stream("ok")]),
        name="fake",
        make_default=ModelSelection(provider="fake", model="m"),
    )
    return await Runtime.create(settings, llm=registry)


def _client(settings: Settings, runtime: Runtime) -> tuple[TestClient, dict[str, str]]:
    app = create_app(settings, runtime=runtime)
    client = TestClient(app, client=("127.0.0.1", 50000))
    return client, {"x-ua-control-token": app.state.admin_token}


def test_revert_rejects_foreign_workspace_even_with_identical_content(tmp_path: Path) -> None:
    """P0-01：A 的变更不能撤销掉 B 的同名同内容文件；切回 A 才能正常撤销。"""
    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir()
    b.mkdir()
    journal = ChangeJournal(tmp_path / "changes", workspace=Workspace(a))
    raw = b"same"
    (a / "probe.txt").write_bytes(raw)
    record = journal.record(
        session_id="s1",
        path="probe.txt",
        existed=False,
        before=None,
        sha_before=None,
        sha_after=sha256_hex(raw),
        tool="write_file",
        after_size=len(raw),
    )
    (b / "probe.txt").write_bytes(raw)

    with pytest.raises(ChangeError) as exc:
        asyncio.run(revert_record(Workspace(b), journal, record, session_id="s1"))
    assert exc.value.code == WORKSPACE_OWNERSHIP_MISMATCH
    assert (b / "probe.txt").read_bytes() == raw
    assert (a / "probe.txt").read_bytes() == raw

    result = asyncio.run(revert_record(Workspace(a), journal, record, session_id="s1"))
    assert result["removed"] is True
    assert not (a / "probe.txt").exists()


@pytest.mark.asyncio
async def test_personal_session_does_not_follow_global_workspace(tmp_path: Path) -> None:
    """P0-02：取消挂载后的个人会话绝不随全局执行根写入其他项目。"""
    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir()
    b.mkdir()
    settings = _settings(a, b, tmp_path)
    model = FakeLlm(
        [
            tool_stream([("c1", "write_file", {"path": "probe.txt", "content": "x"})]),
            text_stream("done"),
        ]
    )
    runtime = await _runtime(settings, model=model)
    try:
        client, headers = _client(settings, runtime)
        with client:
            assert client.get("/api/admin/session", headers=headers).status_code == 200
            sid = client.post("/sessions", json={"personal": True}).json()["session_id"]
            assert (
                client.post(
                    f"/sessions/{sid}/workspace", headers=headers, json={"path": str(a)}
                ).status_code
                == 200
            )
            assert (
                client.post(
                    f"/sessions/{sid}/workspace", headers=headers, json={"detach": True}
                ).status_code
                == 200
            )
            assert (
                client.post("/workspace/switch", headers=headers, json={"path": str(b)}).status_code
                == 200
            )
            answer = client.post(f"/sessions/{sid}/messages", json={"text": "写文件"})
            assert answer.status_code == 200, answer.text
            assert not (b / "probe.txt").exists()
            assert not (a / "probe.txt").exists()
            assert runtime.personal_workspace.is_dir()
    finally:
        await runtime.close()


@pytest.mark.asyncio
async def test_background_host_refuses_stale_execution_root(tmp_path: Path) -> None:
    """P0-03：非 HTTP 后台宿主恢复会话时先对齐执行根，冲突则拒绝执行。"""
    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir()
    b.mkdir()
    settings = _settings(a, b, tmp_path)
    runtime = await _runtime(settings)
    try:
        log = await runtime.new_session(personal=True, cwd=a)
        runtime.switch_workspace(b)
        host = RuntimeTaskHost(runtime)
        ran: list[bool] = []

        async def body(*_args: object) -> None:
            ran.append(True)

        assert await host.with_session(str(log.session_id), body) is True
        assert ran == [True]
        assert runtime.execution.workspace.root == a

        # 绑定目录失效时宁可拒绝执行，也不能退回到当前全局项目。
        missing = tmp_path / "deleted"
        broken = await runtime.new_session(personal=True, cwd=missing)
        runtime.switch_workspace(b)
        ran.clear()

        async def fail_body(*_args: object) -> None:
            ran.append(True)

        with pytest.raises(WorkspaceBindingError):
            await host.with_session(str(broken.session_id), fail_body)
        assert not ran
        assert runtime.execution.workspace.root == b
    finally:
        await runtime.close()


@pytest.mark.asyncio
async def test_plain_directory_rebinds_on_idle(tmp_path: Path) -> None:
    """P1-01：普通目录 A→B→A 空闲发消息时自动恢复到 A，不再 409。"""
    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir()
    b.mkdir()
    settings = _settings(a, b, tmp_path)
    runtime = await _runtime(settings)
    try:
        client, headers = _client(settings, runtime)
        with client:
            assert client.get("/api/admin/session", headers=headers).status_code == 200
            sid = client.post("/sessions", json={"personal": True}).json()["session_id"]
            assert (
                client.post(
                    f"/sessions/{sid}/workspace", headers=headers, json={"path": str(a)}
                ).status_code
                == 200
            )
            assert (
                client.post("/workspace/switch", headers=headers, json={"path": str(b)}).status_code
                == 200
            )
            answer = client.post(f"/sessions/{sid}/messages", json={"text": "你好"})
            assert answer.status_code == 200, answer.text
            assert runtime.execution.workspace.root == a
    finally:
        await runtime.close()


@pytest.mark.asyncio
async def test_workspace_state_file_malformed_shape_falls_back(tmp_path: Path) -> None:
    """P1-02：workspace.json 为合法 JSON 但结构错误时不阻断启动。"""
    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir()
    b.mkdir()
    settings = _settings(a, b, tmp_path)
    (settings.data_dir / "workspace.json").write_text("[]", encoding="utf-8")
    runtime = await _runtime(settings)
    try:
        assert runtime.execution.workspace.root == a
    finally:
        await runtime.close()


def test_read_file_records_fingerprint_from_single_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P0-04：read_file 展示内容与观察指纹必须来自同一次读盘，不二次读文件。"""
    execution = LocalExecution(Workspace(tmp_path))
    seen = ReadObservation()
    (tmp_path / "a.txt").write_bytes(b"v1")
    expected_sha = sha256_hex(b"v1")
    calls: list[str] = []

    async def snapshot(path: str, *, limit: int = 200_000) -> tuple[str, bool, str]:
        calls.append(path)
        return "v1", False, expected_sha

    execution.read_text_with_sha = snapshot  # type: ignore[method-assign]

    def forbid_second_read(_self: Path) -> bytes:
        raise AssertionError("read_file should not read the file a second time")

    monkeypatch.setattr(Path, "read_bytes", forbid_second_read)
    tools = {tool.name: tool for tool in build_file_tools(execution, observation=seen)}
    outcome = asyncio.run(
        tools["read_file"].handler(
            SimpleNamespace(session_id="s1"), SimpleNamespace(path="a.txt", offset=1, limit=50)
        )
    )
    assert not outcome.is_error
    assert calls == ["a.txt"]
    assert seen.get("s1", "a.txt", workspace_root=str(tmp_path)) == expected_sha


def test_intent_reconciliation_distinguishes_applied_from_aborted(tmp_path: Path) -> None:
    """P0-05：中断后的 intent 按磁盘真实字节核实，已落盘可撤销、未落盘标记 failed。"""
    a = tmp_path / "a"
    a.mkdir()
    journal = ChangeJournal(tmp_path / "changes", workspace=Workspace(a))
    old, new = b"old", b"new"

    done = a / "done.txt"
    done.write_bytes(old)
    rec_done = journal.record_intent(
        session_id="s1",
        path="done.txt",
        existed=True,
        before=old,
        sha_before=sha256_hex(old),
        sha_after=sha256_hex(new),
        tool="edit_file",
        after_size=len(new),
    )
    done.write_bytes(new)  # 替换已发生，状态未及更新

    aborted = a / "aborted.txt"
    aborted.write_bytes(old)
    rec_aborted = journal.record_intent(
        session_id="s1",
        path="aborted.txt",
        existed=True,
        before=old,
        sha_before=sha256_hex(old),
        sha_after=sha256_hex(new),
        tool="edit_file",
        after_size=len(new),
    )

    stats = reconcile_intents(journal)
    assert stats == {"applied": 1, "failed": 1, "unresolved": 0}
    done_record = journal.get(rec_done.id)
    aborted_record = journal.get(rec_aborted.id)
    assert done_record is not None and aborted_record is not None
    assert done_record.status == APPLIED
    assert aborted_record.status == FAILED
    assert journal.list_records("s1") == [done_record]
    result = asyncio.run(revert_record(Workspace(a), journal, done_record, session_id="s1"))
    assert result["reverted"] is True
    assert done.read_bytes() == old


@pytest.mark.asyncio
async def test_tree_and_file_view_target_specified_workspace(tmp_path: Path) -> None:
    """P1-04：查看其他项目分组的文件树/预览时按目标 root 读取，不串用全局根。"""
    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir()
    b.mkdir()
    (a / "probe.txt").write_text("from-A", encoding="utf-8")
    (b / "probe.txt").write_text("from-B", encoding="utf-8")
    settings = _settings(a, b, tmp_path)
    runtime = await _runtime(settings)
    try:
        client, headers = _client(settings, runtime)
        with client:
            assert client.get("/workspace/tree").status_code == 403
            assert client.get("/api/admin/session", headers=headers).status_code == 200
            assert runtime.execution.workspace.root == a
            tree = client.get("/workspace/tree", params={"root": str(b)})
            assert tree.status_code == 200, tree.text
            assert any(item["name"] == "probe.txt" for item in tree.json()["entries"])
            preview = client.get("/workspace/file", params={"path": "probe.txt", "root": str(b)})
            assert preview.status_code == 200, preview.text
            assert preview.json()["content"] == "from-B"
            denied = client.get("/workspace/tree", params={"root": str(tmp_path / "outside")})
            assert denied.status_code == 400
    finally:
        await runtime.close()
