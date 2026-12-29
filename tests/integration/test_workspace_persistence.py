"""工作区选择跨重启持久化。

2026-12-22 桌面版真实故障：用户在 UI 里把工作区切到项目目录，之后后端重启
（修 bug 的正常重启），工作区静默回落到配置默认——会话绑着旧工作区，每条
消息都被 WORKSPACE_MISMATCH 拒掉，附件上传成功、turn 却一次都起不来，用户
看到的是"输入图片和问题没反应"。

这里的断言钉住两件事：切换要落盘、重启（重建 Runtime）要恢复。恢复的所有
失败路径都必须静默降级，绝不能反过来让启动挂掉。
"""

from __future__ import annotations

import asyncio
import json
import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from fakes.fake_llm import FakeLlm, text_stream, tool_stream
from universal_agent.bootstrap.application import Runtime
from universal_agent.config.settings import Settings
from universal_agent.interfaces.api.app import create_app
from universal_agent.model.registry import (
    LlmRegistry,
    ModelSelection,
)
from universal_agent.security.permission import ApprovalOutcome, ApprovalRequest, PermissionMode
from universal_agent.session.events import TurnEndReason
from universal_agent.subagent.runs import SubagentRunRecord, SubagentRunState


@pytest.fixture
def _workspaces(tmp_path: Path) -> tuple[Path, Path]:
    """A 是配置默认工作区，B 在白名单里——与 UI"能切过去"的形态一致。"""
    a = tmp_path / "a"
    b = tmp_path / "b"
    a.mkdir()
    b.mkdir()
    return a.resolve(), b.resolve()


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


class _WorktreeApprover:
    def __init__(self) -> None:
        self.requests: list[ApprovalRequest] = []

    async def approve(self, request: ApprovalRequest) -> ApprovalOutcome:
        self.requests.append(request)
        return ApprovalOutcome(approved=True)


def _init_repository(path: Path) -> None:
    subprocess.run(["git", "init", "-b", "main"], cwd=path, check=True, capture_output=True)
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.invalid",
            "commit",
            "--allow-empty",
            "-m",
            "initial",
        ],
        cwd=path,
        check=True,
        capture_output=True,
    )


async def test_agent_edits_and_runs_git_in_worktree_after_restart(
    _workspaces: tuple[Path, Path],
) -> None:
    a, b = _workspaces
    await asyncio.to_thread(_init_repository, a)
    approval = _WorktreeApprover()
    first = await _runtime(
        a,
        b,
        model=FakeLlm(
            [
                tool_stream([("c1", "worktree_manage", {"action": "create", "mode": "git"})]),
                text_stream("Ready"),
            ]
        ),
    )
    try:
        log = await first.new_session()
        agent = first.agent(
            log,
            tools=first.tools.subset(["worktree_manage"]),
            approver=approval,
            permission=PermissionMode.ALLOW,
        )
        agent.send("用 Git 工作树隔离这次代码任务")
        result = await agent.run_turn()
        assert result is not None and result.reason is TurnEndReason.COMPLETED
        assert [request.tool for request in approval.requests] == ["worktree_manage"]
        assert first.worktrees is not None
        [worktree] = first.worktrees.list_snapshots(session_id=str(log.session_id))["snapshots"]
        target = Path(worktree["path"])
        assert first.execution.workspace.root == target
    finally:
        await first.close()

    second = await _runtime(
        a,
        b,
        model=FakeLlm(
            [
                tool_stream([("c2", "write_file", {"path": "feature.txt", "content": "isolated"})]),
                tool_stream([("c3", "exec_argv", {"argv": ["git", "branch", "--show-current"]})]),
                text_stream("Done"),
            ]
        ),
    )
    try:
        restored = await second.open_session(str(log.session_id))
        assert Path(restored.meta.cwd or "") == target == second.execution.workspace.root
        agent = second.agent(
            restored,
            tools=second.tools.subset(["write_file", "exec_argv"]),
            permission=PermissionMode.ALLOW,
        )
        agent.send("在当前工作树写文件并检查分支")
        result = await agent.run_turn()
        assert result is not None and result.reason is TurnEndReason.COMPLETED
        assert (target / "feature.txt").read_text(encoding="utf-8") == "isolated"
        assert not (a / "feature.txt").exists()
        assert any(worktree["branch"] in str(event.data) for event in restored.events)
    finally:
        await second.close()


async def test_api_routes_git_session_back_without_exposing_it_to_other_sessions(
    _workspaces: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    a, b = _workspaces
    await asyncio.to_thread(_init_repository, a)
    runtime = await _runtime(a, b, model=FakeLlm([text_stream("Other"), text_stream("Owner")]))
    try:
        owner = await runtime.new_session(personal=True)
        assert runtime.worktrees is not None
        tree = await runtime.worktrees.create(
            session_id=str(owner.session_id), label="", reason="", mode="git"
        )
        assert tree["ok"], tree
        target = Path(tree["path"])
        # 兼容已有数据：另一会话的 cwd 可能此前已被绑定到共享执行根。
        other = await runtime.new_session(personal=True, cwd=target)
        with TestClient(
            create_app(_settings(a, b), runtime=runtime), client=("127.0.0.1", 50000)
        ) as client:
            rejected = client.post(
                f"/sessions/{other.session_id}/messages", json={"text": "写文件"}
            )
            assert rejected.status_code == 409
            assert runtime.execution.workspace.root == target

            created = client.post("/sessions", json={"personal": True})
            assert created.status_code == 200, created.text
            assert Path(created.json()["cwd"]) == a
            session_id = created.json()["session_id"]
            active_run = SubagentRunRecord(
                run_id="run-active",
                parent_session=str(owner.session_id),
                state=SubagentRunState.RUNNING,
            )
            with monkeypatch.context() as patch:
                patch.setattr(runtime.subagent_runs, "list_runs", lambda: [active_run])
                busy = client.post(f"/sessions/{session_id}/messages", json={"text": "你好"})
                assert busy.status_code == 409
                assert busy.json()["detail"]["code"] == "WORKSPACE_BUSY"
                assert runtime.execution.workspace.root == target
            answer = client.post(f"/sessions/{session_id}/messages", json={"text": "你好"})
            assert answer.status_code == 200, answer.text
            assert runtime.execution.workspace.root == a

            resumed = client.post(f"/sessions/{owner.session_id}/messages", json={"text": "继续"})
            assert resumed.status_code == 200, resumed.text
            assert runtime.execution.workspace.root == target
    finally:
        await runtime.close()


async def test_switch_persists_and_restart_restores(
    _workspaces: tuple[Path, Path],
) -> None:
    """切到 B 落盘；重建 Runtime（等价重启）后自动回到 B，而不是回落默认。"""
    a, b = _workspaces
    first = await _runtime(a, b)
    try:
        first.switch_workspace(b)
        assert first.settings.workspace == b
    finally:
        await first.close()

    state = json.loads((a / ".ua" / "workspace.json").read_text(encoding="utf-8"))
    assert Path(state["workspace"]) == b

    # 重建 = "重启"：新 Runtime 从磁盘恢复上次选择。
    second = await _runtime(a, b)
    try:
        assert second.settings.workspace == b
        assert second.execution.workspace.root == b
    finally:
        await second.close()


async def test_restart_without_state_file_falls_back(
    _workspaces: tuple[Path, Path],
) -> None:
    """没有持久化文件（多数场景与全部既有环境）：启动零行为，用配置默认。"""
    a, b = _workspaces
    runtime = await _runtime(a, b)
    try:
        assert runtime.settings.workspace == a
        assert not (a / ".ua" / "workspace.json").exists()
    finally:
        await runtime.close()


async def test_stale_state_file_never_blocks_startup(
    _workspaces: tuple[Path, Path], tmp_path: Path
) -> None:
    """状态文件指向白名单外/不存在的目录：静默跳过，绝不让启动失败。"""
    a, b = _workspaces
    state = a / ".ua" / "workspace.json"
    state.parent.mkdir(parents=True, exist_ok=True)
    state.write_text(json.dumps({"workspace": str(tmp_path / "gone")}), encoding="utf-8")
    runtime = await _runtime(a, b)
    try:
        assert runtime.settings.workspace == a
    finally:
        await runtime.close()

    # 损坏的 JSON 同样静默跳过。
    state.write_text("not json at all", encoding="utf-8")
    broken = await _runtime(a, b)
    try:
        assert broken.settings.workspace == a
    finally:
        await broken.close()


async def test_user_picked_workspace_persists_and_binds_session(
    _workspaces: tuple[Path, Path], tmp_path: Path, monkeypatch
) -> None:
    """用户从本机挑的项目目录不在 UA_WORKSPACES 里，也应能登记、切换、建会话并跨重启恢复。"""
    from universal_agent.interfaces.api import workspace_picker
    from universal_agent.kernel.errors import ConfigError

    a, b = _workspaces
    project = tmp_path / "my-project"
    project.mkdir()
    runtime = await _runtime(a, b)
    try:
        option = runtime.add_workspace(project)
        assert option["path"] == str(project)
        assert any(item["path"] == str(project) for item in runtime.workspace_options())
        runtime.switch_workspace(project)
        assert runtime.settings.workspace == project
        session = await runtime.new_session(title="项目会话", personal=False, cwd=project)
        assert session.meta.cwd == str(project)

        bad = tmp_path / "missing"
        with pytest.raises(ConfigError):
            runtime.add_workspace(bad)

        app = create_app(_settings(a, b), runtime=runtime)
        headers = {"x-ua-control-token": app.state.admin_token}  # type: ignore[attr-defined]
        monkeypatch.setattr(
            workspace_picker, "pick_folder", lambda initial=None: str(project)
        )
        with TestClient(app, client=("127.0.0.1", 50000)) as client:
            assert client.post("/workspaces/pick", headers=headers).json() == {"path": str(project)}
            added = client.post("/workspaces", headers=headers, json={"path": str(project)})
            assert added.status_code == 200
            assert added.json()["name"] == "my-project"
            rejected = client.post("/workspaces", headers=headers, json={"path": str(bad)})
            assert rejected.status_code == 400
    finally:
        await runtime.close()

    # 模拟重启：从 user_workspaces.json 恢复登记目录与上次选中的工作区。
    restarted = await _runtime(a, b)
    try:
        assert restarted.settings.workspace == project
        assert any(item["path"] == str(project) for item in restarted.workspace_options())
    finally:
        await restarted.close()


async def test_each_session_gets_own_git_worktree(
    _workspaces: tuple[Path, Path], tmp_path: Path
) -> None:
    """新建会话可各自从项目仓库拉独立 Git Worktree，侧栏通过 /worktrees 逐会话标注。"""
    a, b = _workspaces
    await asyncio.to_thread(_init_repository, a)
    await asyncio.to_thread(_init_repository, b)
    plain = tmp_path / "plain"
    plain.mkdir()
    runtime = await _runtime(a, b)
    try:
        app = create_app(_settings(a, b), runtime=runtime)
        with TestClient(app, client=("127.0.0.1", 50000)) as client:
            first = client.post(
                "/sessions",
                json={
                    "title": "任务 A",
                    "personal": False,
                    "workspace_root": str(a),
                    "worktree": True,
                },
            )
            assert first.status_code == 200, first.text
            second = client.post(
                "/sessions",
                json={
                    "title": "任务 B",
                    "personal": False,
                    "workspace_root": str(a),
                    "worktree": True,
                },
            )
            assert second.status_code == 200, second.text
            p1, p2 = first.json()["cwd"], second.json()["cwd"]
            assert p1 != p2
            assert runtime.worktrees is not None
            assert runtime.worktrees.git_route(Path(p1))[0] == first.json()["session_id"]
            assert runtime.worktrees.git_route(Path(p2))[0] == second.json()["session_id"]

            view = client.get("/worktrees").json()["items"]
            by_session = {item["session_id"]: item for item in view}
            assert by_session[first.json()["session_id"]]["source_workspace"] == str(a)
            assert by_session[second.json()["session_id"]]["branch"].startswith("ua/")
            assert (
                by_session[first.json()["session_id"]]["branch"]
                != by_session[second.json()["session_id"]]["branch"]
            )

            assert (
                client.post(
                    "/sessions",
                    json={
                        "title": "非仓库",
                        "personal": False,
                        "workspace_root": str(plain),
                        "worktree": True,
                    },
                ).status_code
                == 400
            )
            assert (
                client.post(
                    "/sessions",
                    json={"title": "个人", "personal": True, "worktree": True},
                ).status_code
                == 400
            )
    finally:
        await runtime.close()


async def test_blank_session_can_attach_switch_and_detach_workspace(
    _workspaces: tuple[Path, Path], tmp_path: Path
) -> None:
    """新建空白会话后可随时挂载任意工作区、创建 worktree 与取消挂载。"""
    a, b = _workspaces
    await asyncio.to_thread(_init_repository, a)
    runtime = await _runtime(a, b)
    try:
        app = create_app(_settings(a, b), runtime=runtime)
        headers = {"x-ua-control-token": app.state.admin_token}
        with TestClient(app, client=("127.0.0.1", 50000)) as client:
            blank = client.post("/sessions", json={"title": "空白会话", "personal": True})
            assert blank.status_code == 200, blank.text
            sid = blank.json()["session_id"]
            assert blank.json()["personal"] is True

            bad = client.post(
                f"/sessions/{sid}/workspace", headers=headers, json={"path": str(tmp_path / "nope")}
            )
            assert bad.status_code == 400

            attached = client.post(
                f"/sessions/{sid}/workspace", headers=headers, json={"path": str(a)}
            )
            assert attached.status_code == 200, attached.text
            assert attached.json()["personal"] is False
            assert attached.json()["cwd"] == str(a)

            wt = client.post(
                f"/sessions/{sid}/workspace",
                headers=headers,
                json={"path": str(a), "worktree": True},
            )
            assert wt.status_code == 200, wt.text
            assert wt.json()["cwd"] != str(a)
            assert await asyncio.to_thread(Path(wt.json()["cwd"]).is_dir)
            view = client.get("/worktrees").json()["items"]
            assert any(
                item["session_id"] == sid and item["source_workspace"] == str(a) for item in view
            )

            detached = client.post(
                f"/sessions/{sid}/workspace", headers=headers, json={"detach": True}
            )
            assert detached.status_code == 200, detached.text
            assert detached.json()["personal"] is True
            assert detached.json()["cwd"] is None

            # 取消挂载后仍可再次挂到另一个项目
            again = client.post(
                f"/sessions/{sid}/workspace", headers=headers, json={"path": str(b)}
            )
            assert again.status_code == 200, again.text
            assert again.json()["cwd"] == str(b)
    finally:
        await runtime.close()


async def test_create_workspace_and_attach_to_session(
    _workspaces: tuple[Path, Path], tmp_path: Path
) -> None:
    """新建工作区：创建本机目录、登记白名单，并可直接挂载到会话。"""
    a, b = _workspaces
    parent = tmp_path / "projects"
    parent.mkdir()
    runtime = await _runtime(a, b)
    try:
        app = create_app(_settings(a, b), runtime=runtime)
        headers = {"x-ua-control-token": app.state.admin_token}
        with TestClient(app, client=("127.0.0.1", 50000)) as client:
            created = client.post(
                "/workspaces/create",
                headers=headers,
                json={"name": "新项目", "parent": str(parent)},
            )
            assert created.status_code == 200, created.text
            path = Path(created.json()["path"])
            assert path == parent / "新项目"
            assert await asyncio.to_thread(path.is_dir)
            assert created.json()["name"] == "新项目"
            options = client.get("/workspaces").json()["options"]
            assert any(item["path"] == str(path) for item in options)

            # 同名目录幂等复用，不覆盖内容
            marker = path / "keep.txt"
            marker.write_text("keep", encoding="utf-8")
            again = client.post(
                "/workspaces/create",
                headers=headers,
                json={"name": "新项目", "parent": str(parent)},
            )
            assert again.status_code == 200
            assert marker.read_text(encoding="utf-8") == "keep"

            for bad_name in ("../escape", "a/b", "..", "bad:name"):
                bad = client.post(
                    "/workspaces/create",
                    headers=headers,
                    json={"name": bad_name, "parent": str(parent)},
                )
                assert bad.status_code == 400, bad_name
            internal_root = a / ".ua" / "worktrees"
            internal_root.mkdir(parents=True, exist_ok=True)
            internal = client.post(
                "/workspaces/create",
                headers=headers,
                json={"name": "inside", "parent": str(internal_root)},
            )
            assert internal.status_code == 400

            blank = client.post("/sessions", json={"title": "空白会话", "personal": True})
            sid = blank.json()["session_id"]
            attached = client.post(
                f"/sessions/{sid}/workspace", headers=headers, json={"path": str(path)}
            )
            assert attached.status_code == 200, attached.text
            assert attached.json()["cwd"] == str(path)
            assert attached.json()["personal"] is False
    finally:
        await runtime.close()
