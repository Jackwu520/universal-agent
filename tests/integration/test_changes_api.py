"""变更审阅 REST 接口：列表 / 应用 / 撤销 / 全部撤销 / 跨会话隔离 / 回环限制。"""

from __future__ import annotations

import asyncio
import hashlib
from pathlib import Path

from fastapi.testclient import TestClient

from fakes.fake_llm import FakeLlm
from universal_agent.bootstrap.application import Runtime
from universal_agent.config.settings import Settings
from universal_agent.interfaces.api.app import create_app
from universal_agent.model.registry import LlmRegistry, ModelSelection
from universal_agent.security.permission import PermissionMode
from universal_agent.tool.execution.changes import ChangeJournal, ChangeRecord

SELECTION = ModelSelection(provider="fake", model="m")


def _settings(tmp_path: Path) -> Settings:
    data = tmp_path / ".ua"
    return Settings(
        workspace=tmp_path / "ws",
        env_file=tmp_path / ".env",
        data_dir=data,
        skills_dir=data / "skills",
        memory_file=data / "memory.jsonl",
        permission=PermissionMode.ALLOW,
        task_driver=False,
    )


async def _runtime(tmp_path: Path, *, sessions: int = 1) -> tuple[Runtime, list[str]]:
    (tmp_path / "ws").mkdir(parents=True, exist_ok=True)
    fake = FakeLlm([])
    registry = LlmRegistry()
    registry.register(fake, name="fake", make_default=SELECTION)
    runtime = await Runtime.create(_settings(tmp_path), llm=registry)
    ids: list[str] = []
    for index in range(sessions):
        log = await runtime.new_session(title=f"changes-{index}")
        ids.append(str(log.session_id))
    return runtime, ids


def _sha(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _journal(runtime: Runtime) -> ChangeJournal:
    journal = runtime.change_journal
    assert journal is not None
    return journal


def _stage_pending(
    runtime: Runtime, sid: str, rel: str, before: bytes, after: bytes
) -> ChangeRecord:
    return _journal(runtime).record_pending(
        path=rel,
        existed=True,
        before=before,
        after=after,
        sha_before=_sha(before),
        sha_after=_sha(after),
        tool="propose_patch",
        session_id=sid,
    )


def _stage_applied(
    runtime: Runtime, sid: str, rel: str, before: bytes, after: bytes, *, tool: str = "edit_file"
) -> ChangeRecord:
    return _journal(runtime).record(
        path=rel,
        existed=True,
        before=before,
        sha_before=_sha(before),
        sha_after=_sha(after),
        tool=tool,
        session_id=sid,
        after_size=len(after),
    )


def test_changes_list_apply_revert_flow(tmp_path: Path) -> None:
    runtime, [sid] = asyncio.run(_runtime(tmp_path))
    app = create_app(_settings(tmp_path), runtime=runtime)
    target = tmp_path / "ws" / "note.txt"
    target.write_bytes(b"v1\n")
    record = _stage_pending(runtime, sid, "note.txt", b"v1\n", b"v2\n")
    try:
        with TestClient(app, client=("127.0.0.1", 50000)) as client:
            listed = client.get(f"/sessions/{sid}/changes")
            assert listed.status_code == 200, listed.text
            changes = listed.json()["changes"]
            assert len(changes) == 1
            item = changes[0]
            assert item == {
                "id": record.id,
                "path": "note.txt",
                "tool": "propose_patch",
                "status": "pending",
                "existed": True,
                "backup": True,
                "created_at": record.created_at,
                "bytes_before": 3,
                "bytes_after": 3,
                "sha_before": _sha(b"v1\n"),
                "sha_after": _sha(b"v2\n"),
            }
            assert target.read_text(encoding="utf-8") == "v1\n"

            applied = client.post(f"/sessions/{sid}/changes/{record.id}/apply")
            assert applied.status_code == 200, applied.text
            body = applied.json()
            assert body["change_id"] == record.id
            assert body["path"] == "note.txt"
            assert body["applied"] is True
            assert body["status"] == "applied"
            assert "+v2" in body["diff"]
            assert target.read_text(encoding="utf-8") == "v2\n"
            stored = _journal(runtime).get(record.id)
            assert stored is not None and stored.status == "applied"

            # 已应用的记录不能再 apply（只有 pending 才能应用）。
            again = client.post(f"/sessions/{sid}/changes/{record.id}/apply")
            assert again.status_code == 409
            assert again.json()["detail"]["code"] == "TOOL_FAILED"

            after_apply = client.get(f"/sessions/{sid}/changes").json()["changes"]
            assert after_apply[0]["status"] == "applied"

            reverted = client.post(f"/sessions/{sid}/changes/{record.id}/revert", json={})
            assert reverted.status_code == 200, reverted.text
            rev_body = reverted.json()
            assert rev_body["change_id"] == record.id
            assert rev_body["reverted"] is True
            assert rev_body["removed"] is False
            assert target.read_text(encoding="utf-8") == "v1\n"
            stored = _journal(runtime).get(record.id)
            assert stored is not None and stored.status == "reverted"

            # 重复撤销被明确拒绝。
            repeated = client.post(f"/sessions/{sid}/changes/{record.id}/revert", json={})
            assert repeated.status_code == 409
            assert repeated.json()["detail"]["code"] == "TOOL_FAILED"
            assert target.read_text(encoding="utf-8") == "v1\n"
    finally:
        asyncio.run(runtime.close())


def test_revert_discards_pending_without_touching_disk(tmp_path: Path) -> None:
    runtime, [sid] = asyncio.run(_runtime(tmp_path))
    app = create_app(_settings(tmp_path), runtime=runtime)
    target = tmp_path / "ws" / "note.txt"
    target.write_bytes(b"v1\n")
    record = _stage_pending(runtime, sid, "note.txt", b"v1\n", b"v2\n")
    try:
        with TestClient(app, client=("127.0.0.1", 50000)) as client:
            discarded = client.post(f"/sessions/{sid}/changes/{record.id}/revert", json={})
            assert discarded.status_code == 200, discarded.text
            body = discarded.json()
            assert body["discarded"] is True
            assert body["removed"] is False
            assert target.read_text(encoding="utf-8") == "v1\n"
            stored = _journal(runtime).get(record.id)
            assert stored is not None and stored.status == "discarded"

            # 丢弃后的提议不能再应用。
            applied = client.post(f"/sessions/{sid}/changes/{record.id}/apply")
            assert applied.status_code == 409
            assert applied.json()["detail"]["code"] == "TOOL_FAILED"
            assert target.read_text(encoding="utf-8") == "v1\n"
    finally:
        asyncio.run(runtime.close())


def test_apply_and_revert_report_stale_version_conflict(tmp_path: Path) -> None:
    runtime, [sid] = asyncio.run(_runtime(tmp_path))
    app = create_app(_settings(tmp_path), runtime=runtime)
    target = tmp_path / "ws" / "note.txt"
    target.write_bytes(b"v1\n")
    pending = _stage_pending(runtime, sid, "note.txt", b"v1\n", b"v2\n")
    target.write_bytes(b"external\n")
    applied_record = _stage_applied(runtime, sid, "note.txt", b"external\n", b"v2\n")
    target.write_bytes(b"v2\n")
    target.write_bytes(b"later\n")
    try:
        with TestClient(app, client=("127.0.0.1", 50000)) as client:
            stale_apply = client.post(f"/sessions/{sid}/changes/{pending.id}/apply")
            assert stale_apply.status_code == 409
            assert stale_apply.json()["detail"]["code"] == "FS_STALE_VERSION"
            assert "message" in stale_apply.json()["detail"]
            assert target.read_text(encoding="utf-8") == "later\n"
            still = _journal(runtime).get(pending.id)
            assert still is not None and still.status == "pending"

            stale_revert = client.post(
                f"/sessions/{sid}/changes/{applied_record.id}/revert", json={}
            )
            assert stale_revert.status_code == 409
            assert stale_revert.json()["detail"]["code"] == "FS_STALE_VERSION"
            assert target.read_text(encoding="utf-8") == "later\n"

            forced = client.post(
                f"/sessions/{sid}/changes/{applied_record.id}/revert", json={"force": True}
            )
            assert forced.status_code == 200, forced.text
            assert forced.json()["reverted"] is True
            assert target.read_text(encoding="utf-8") == "external\n"
    finally:
        asyncio.run(runtime.close())


def test_revert_all_restores_in_reverse_and_reports_failures(tmp_path: Path) -> None:
    runtime, [sid, other] = asyncio.run(_runtime(tmp_path, sessions=2))
    app = create_app(_settings(tmp_path), runtime=runtime)
    a = tmp_path / "ws" / "a.txt"
    b = tmp_path / "ws" / "b.txt"
    a.write_bytes(b"a0\n")
    b.write_bytes(b"b0\n")
    first = _stage_applied(runtime, sid, "a.txt", b"a0\n", b"a1\n")
    a.write_bytes(b"a1\n")
    second = _stage_applied(runtime, sid, "a.txt", b"a1\n", b"a2\n")
    a.write_bytes(b"a2\n")
    other_record = _stage_applied(runtime, other, "b.txt", b"b0\n", b"b1\n")
    try:
        with TestClient(app, client=("127.0.0.1", 50000)) as client:
            result = client.post(f"/sessions/{sid}/changes/revert-all", json={})
            assert result.status_code == 200, result.text
            body = result.json()
            assert body["failed"] is None
            assert body["remaining"] == 0
            assert [entry["change_id"] for entry in body["reverted"]] == [second.id, first.id]
            assert a.read_text(encoding="utf-8") == "a0\n"
            # 别的会话的变更不受影响。
            assert b.read_text(encoding="utf-8") == "b0\n"
            untouched = _journal(runtime).get(other_record.id)
            assert untouched is not None and untouched.status == "applied"
    finally:
        asyncio.run(runtime.close())


def test_revert_all_stops_at_first_stale_failure(tmp_path: Path) -> None:
    runtime, [sid] = asyncio.run(_runtime(tmp_path))
    app = create_app(_settings(tmp_path), runtime=runtime)
    a = tmp_path / "ws" / "a.txt"
    b = tmp_path / "ws" / "b.txt"
    a.write_bytes(b"a1\n")
    b.write_bytes(b"b1\n")
    older = _stage_applied(runtime, sid, "a.txt", b"a0\n", b"a1\n")
    newer = _stage_applied(runtime, sid, "b.txt", b"b0\n", b"b1\n")
    a.write_bytes(b"manual\n")
    try:
        with TestClient(app, client=("127.0.0.1", 50000)) as client:
            result = client.post(f"/sessions/{sid}/changes/revert-all", json={})
            assert result.status_code == 200, result.text
            body = result.json()
            assert body["remaining"] == 1
            assert body["failed"]["change_id"] == older.id
            assert body["failed"]["code"] == "FS_STALE_VERSION"
            assert [entry["change_id"] for entry in body["reverted"]] == [newer.id]
            assert b.read_text(encoding="utf-8") == "b0\n"
            assert a.read_text(encoding="utf-8") == "manual\n"
    finally:
        asyncio.run(runtime.close())


def test_changes_are_isolated_between_sessions_and_unknown_is_404(tmp_path: Path) -> None:
    runtime, [sid, other] = asyncio.run(_runtime(tmp_path, sessions=2))
    app = create_app(_settings(tmp_path), runtime=runtime)
    target = tmp_path / "ws" / "note.txt"
    target.write_bytes(b"v1\n")
    mine = _stage_pending(runtime, sid, "note.txt", b"v1\n", b"v2\n")
    theirs = _stage_pending(runtime, other, "note.txt", b"v1\n", b"v3\n")
    try:
        with TestClient(app, client=("127.0.0.1", 50000)) as client:
            mine_list = client.get(f"/sessions/{sid}/changes").json()["changes"]
            assert [item["id"] for item in mine_list] == [mine.id]
            theirs_list = client.get(f"/sessions/{other}/changes").json()["changes"]
            assert [item["id"] for item in theirs_list] == [theirs.id]

            # 别的会话的 change_id：应用与撤销都按不存在处理（404，不泄露）。
            foreign_apply = client.post(f"/sessions/{sid}/changes/{theirs.id}/apply")
            assert foreign_apply.status_code == 404
            foreign_revert = client.post(f"/sessions/{sid}/changes/{theirs.id}/revert", json={})
            assert foreign_revert.status_code == 404
            assert target.read_text(encoding="utf-8") == "v1\n"

            # 自己的会话可以应用；另一会话 revert-all 不会撤销它。
            assert client.post(f"/sessions/{sid}/changes/{mine.id}/apply").status_code == 200
            assert target.read_text(encoding="utf-8") == "v2\n"
            other_all = client.post(f"/sessions/{other}/changes/revert-all", json={})
            assert other_all.status_code == 200
            assert target.read_text(encoding="utf-8") == "v2\n"
            assert _journal(runtime).get(mine.id).status == "applied"  # type: ignore[union-attr]

            assert client.get("/sessions/nope/changes").status_code == 404
            assert client.post(f"/sessions/{sid}/changes/chg_000000000000/apply").status_code == 404
            assert client.post(
                f"/sessions/{sid}/changes/../../escape/revert", json={}
            ).status_code in (404, 405)
    finally:
        asyncio.run(runtime.close())


def test_changes_write_endpoints_reject_non_loopback_and_bad_origin(tmp_path: Path) -> None:
    runtime, [sid] = asyncio.run(_runtime(tmp_path))
    app = create_app(_settings(tmp_path), runtime=runtime)
    target = tmp_path / "ws" / "note.txt"
    target.write_bytes(b"v1\n")
    record = _stage_pending(runtime, sid, "note.txt", b"v1\n", b"v2\n")
    try:
        with TestClient(app, client=("127.0.0.1", 50000)) as client:
            bad_origin = client.post(
                f"/sessions/{sid}/changes/{record.id}/apply",
                headers={"Origin": "https://evil.example"},
            )
            assert bad_origin.status_code == 403
            assert bad_origin.json()["detail"]["code"] == "UNTRUSTED_ORIGIN"
            assert target.read_text(encoding="utf-8") == "v1\n"

        # 非回环客户端（TestClient 默认来源）不能调用任何写端点。
        with TestClient(app) as remote:
            for path, payload in (
                (f"/sessions/{sid}/changes/{record.id}/apply", None),
                (f"/sessions/{sid}/changes/{record.id}/revert", {}),
                (f"/sessions/{sid}/changes/revert-all", {}),
            ):
                blocked = (
                    remote.post(path, json=payload) if payload is not None else remote.post(path)
                )
                assert blocked.status_code == 403, (path, blocked.text)
                assert blocked.json()["detail"]["code"] == "LOCAL_LOOPBACK_ONLY"
            assert target.read_text(encoding="utf-8") == "v1\n"
            stored = _journal(runtime).get(record.id)
            assert stored is not None and stored.status == "pending"
    finally:
        asyncio.run(runtime.close())
