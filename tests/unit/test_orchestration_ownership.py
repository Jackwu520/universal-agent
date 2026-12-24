"""P1-C2 文件所有权隔离测试：纯函数 + 真实 `Runtime` / `_turn_deps` 执行层强制。

执行层两条防线：
- `_finalize_admission` → 授权 `pre_check` → `ownership_block`：写文件三件套
  （write_file / edit_file / propose_patch）只能写 owns 匹配的相对路径（越界/不匹配 → DENY）；
- `_validity_guard` → 白名单拦截：编排批次子会话的其余非 READ 工具（shell / delete_path 等）
  在 handler 前确定性拒绝；READ 工具与批次上报 `orchestration_report` 放行。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from fakes.fake_llm import FakeLlm
from universal_agent.bootstrap.application import Runtime
from universal_agent.bootstrap.orchestration_wiring import (
    OrchestrationService,
    normalize_rel,
    ownership_block,
    owns_matches,
)
from universal_agent.config.settings import Settings
from universal_agent.model.registry import LlmRegistry, ModelSelection
from universal_agent.model.types import ToolCallBlock
from universal_agent.security.permission import (
    ApprovalOutcome,
    ApprovalRequest,
    PermissionMode,
)
from universal_agent.session.log import SessionLog
from universal_agent.tool.types import ToolContext, ToolOutcome

SELECTION = ModelSelection(provider="fake", model="m")


class _Approver:
    def __init__(self) -> None:
        self.requests: list[ApprovalRequest] = []

    async def approve(self, request: ApprovalRequest) -> ApprovalOutcome:
        self.requests.append(request)
        return ApprovalOutcome(approved=True)


def _settings(tmp_path: Path) -> Settings:
    data = tmp_path / ".ua"
    return Settings(
        workspace=tmp_path,
        env_file=tmp_path / ".env",
        data_dir=data,
        skills_dir=data / "skills",
        memory_file=data / "memory.jsonl",
        permission=PermissionMode.ALLOW,
        task_driver=False,
    )


async def _runtime(tmp_path: Path) -> Runtime:
    registry = LlmRegistry()
    registry.register(FakeLlm([]), name="fake", make_default=SELECTION)
    return await Runtime.create(_settings(tmp_path), llm=registry)


def _turn(runtime: Runtime, log: SessionLog) -> tuple[Any, dict[str, object], ToolContext]:
    executor, services, _config = runtime._turn_deps(
        log,
        approver=_Approver(),
        permission=None,
        bus=None,
        profile="default",
        tools=None,
        allow_subagents=False,
        max_steps=5,
        config=None,
    )
    executor.begin_turn(1)
    ctx = ToolContext(session_id=str(log.session_id), turn=1, step=1, services=services)
    return executor, services, ctx


async def _run(
    executor: Any,
    ctx: ToolContext,
    name: str,
    arguments: dict[str, Any],
    *,
    call_id: str = "c1",
) -> ToolOutcome:
    run = await executor.run(ToolCallBlock(id=call_id, name=name, arguments=arguments), ctx)
    outcome: ToolOutcome = run.outcome
    return outcome


async def _batch_session(
    runtime: Runtime,
    owns: tuple[str, ...],
    *,
    parent: str | None = "s_orch_parent",
) -> tuple[SessionLog, Any, dict[str, object], ToolContext]:
    log = await runtime.new_session(title="orch-batch", parent_session=parent)
    runtime._batch_owns[str(log.session_id)] = owns
    executor, services, ctx = _turn(runtime, log)
    return log, executor, services, ctx


# —— 纯函数 ——


def test_normalize_rel_and_owns_matches() -> None:
    assert normalize_rel(" .\\src\\pkg\\a.py ") == "src/pkg/a.py"
    assert normalize_rel("./src/a.py") == "src/a.py"
    assert normalize_rel("././src/a.py") == "src/a.py"
    assert owns_matches(["src/a/**"], "src/a/x.py") is True
    assert owns_matches(["src/a/**"], "./src/a/nested/y.py") is True
    assert owns_matches(["src/a/**"], "src\\a\\z.py") is True
    assert owns_matches(["src/a/"], "src/a/deep/f.py") is True
    assert owns_matches(["docs/*.md"], "docs/readme.md") is True
    assert owns_matches(["src/a/**"], "src/b/x.py") is False
    assert owns_matches(["src/models.py"], "src/models.py") is True
    assert owns_matches(["src/a/**"], "") is False
    assert owns_matches([], "src/a.py") is False
    # fnmatch 语义写清：`*` 可以跨 `/`，区分大小写。
    assert owns_matches(["src/a/*.py"], "src/a/nested/x.py") is True
    assert owns_matches(["src/A.py"], "src/a.py") is False


def test_ownership_block_allows_matching_paths(tmp_path: Path) -> None:
    owns = ["src/a/**"]
    for tool in ("write_file", "edit_file", "propose_patch"):
        assert ownership_block(owns, tool, {"path": "src/a/x.py"}, tmp_path) is None
        assert ownership_block(owns, tool, {"path": "src\\a\\y.py"}, tmp_path) is None
        assert (
            ownership_block(owns, tool, {"path": str(tmp_path / "src" / "a" / "z.py")}, tmp_path)
            is None
        )
    assert ownership_block(["src/a/"], "write_file", {"path": "src/a/deep/f.py"}, tmp_path) is None
    assert (
        ownership_block(["src/a/**"], "write_file", {"path": ".\\src\\a\\f.py"}, tmp_path) is None
    )


def test_ownership_block_rejects_out_of_scope_paths(tmp_path: Path) -> None:
    reason = ownership_block(["src/a/**"], "write_file", {"path": "src/b/x.py"}, tmp_path)
    assert reason is not None
    assert "文件所有权隔离" in reason
    assert "src/b/x.py" in reason
    assert "不在本批次 owns 范围" in reason
    assert "src/a/**" in reason

    empty = ownership_block([], "edit_file", {"path": "src/a/x.py"}, tmp_path)
    assert empty is not None
    assert "（空）" in empty

    for tool in ("write_file", "edit_file", "propose_patch"):
        absolute_out = ownership_block(
            ["src/a/**"], tool, {"path": str(tmp_path / "src" / "b.py")}, tmp_path
        )
        assert absolute_out is not None
        assert "不在本批次 owns 范围" in absolute_out


def test_ownership_block_rejects_escapes_and_missing_path(tmp_path: Path) -> None:
    for tool in ("write_file", "edit_file", "propose_patch"):
        escape = ownership_block(["src/**"], tool, {"path": "../outside.py"}, tmp_path)
        assert escape is not None
        assert "越出工作区" in escape
        absolute = ownership_block(
            ["**"], tool, {"path": str(tmp_path.parent / "outside.py")}, tmp_path
        )
        assert absolute is not None
        assert "越出工作区" in absolute
        for bad_arguments in ({}, {"path": ""}, {"path": "   "}, {"path": 123}, {"path": None}):
            missing = ownership_block(["src/**"], tool, bad_arguments, tmp_path)
            assert missing is not None
            assert "缺少可校验的路径参数" in missing
    # 非写文件工具不在此函数处理（由 `_validity_guard` 白名单拒绝）。
    for tool in ("shell", "exec_argv", "delete_path", "apply_change", "revert_change", "read_file"):
        assert ownership_block(["src/**"], tool, {}, tmp_path) is None


# —— 执行层强制（真实 Runtime / _turn_deps / ToolExecutor） ——


async def test_runtime_wires_orchestrations_service_and_empty_batch_owns(tmp_path: Path) -> None:
    runtime = await _runtime(tmp_path)
    try:
        assert isinstance(runtime.orchestrations, OrchestrationService)
        assert runtime._batch_owns == {}
        log = await runtime.new_session(title="main")
        _executor, services, _ctx = _turn(runtime, log)
        assert services["orchestrations"] is runtime.orchestrations
    finally:
        await runtime.close()


async def test_batch_session_write_file_inside_owns_is_allowed_and_lands(tmp_path: Path) -> None:
    runtime = await _runtime(tmp_path)
    try:
        _log, executor, _services, ctx = await _batch_session(runtime, ("src/a/**", "docs/*.md"))
        write = await _run(
            executor,
            ctx,
            "write_file",
            {"path": "src/a/x.py", "content": "v1\n"},
        )
        assert not write.is_error, write.content
        assert (tmp_path / "src" / "a" / "x.py").read_text(encoding="utf-8") == "v1\n"

        docs = await _run(
            executor,
            ctx,
            "write_file",
            {"path": "docs/guide.md", "content": "# guide\n"},
            call_id="c2",
        )
        assert not docs.is_error, docs.content
        assert (tmp_path / "docs" / "guide.md").read_text(encoding="utf-8") == "# guide\n"

        edit = await _run(
            executor,
            ctx,
            "edit_file",
            {"path": "src/a/x.py", "old_string": "v1", "new_string": "v2"},
            call_id="c3",
        )
        assert not edit.is_error, edit.content
        assert (tmp_path / "src" / "a" / "x.py").read_text(encoding="utf-8") == "v2\n"

        absolute = await _run(
            executor,
            ctx,
            "write_file",
            {"path": str(tmp_path / "src" / "a" / "abs.py"), "content": "abs\n"},
            call_id="c4",
        )
        assert not absolute.is_error, absolute.content
        assert (tmp_path / "src" / "a" / "abs.py").read_text(encoding="utf-8") == "abs\n"
    finally:
        await runtime.close()


async def test_batch_session_write_outside_owns_denied_and_not_written(tmp_path: Path) -> None:
    runtime = await _runtime(tmp_path)
    try:
        _log, executor, _services, ctx = await _batch_session(runtime, ("src/a/**",))
        denied = await _run(
            executor,
            ctx,
            "write_file",
            {"path": "src/b/x.py", "content": "nope\n"},
        )
        assert denied.is_error
        assert denied.code == "TOOL_DENIED"
        assert "文件所有权隔离" in denied.content
        assert "src/b/x.py" in denied.content
        assert "不在本批次 owns 范围" in denied.content
        assert not (tmp_path / "src" / "b" / "x.py").exists()

        escape = await _run(
            executor,
            ctx,
            "write_file",
            {"path": "../escaped.py", "content": "nope\n"},
            call_id="c2",
        )
        assert escape.is_error
        assert escape.code == "TOOL_DENIED"
        assert "文件所有权隔离" in escape.content
        assert not (tmp_path.parent / "escaped.py").exists()

        denied_edit = await _run(
            executor,
            ctx,
            "edit_file",
            {"path": "src/b/other.py", "old_string": "a", "new_string": "b"},
            call_id="c3",
        )
        assert denied_edit.is_error
        assert denied_edit.code == "TOOL_DENIED"
        assert "文件所有权隔离" in denied_edit.content
    finally:
        await runtime.close()


async def test_batch_session_shell_exec_and_delete_blocked_by_validity_guard(
    tmp_path: Path,
) -> None:
    runtime = await _runtime(tmp_path)
    try:
        (_log, executor, _services, ctx) = await _batch_session(runtime, ("src/a/**",), parent=None)
        keep = tmp_path / "src" / "a" / "keep.py"
        keep.parent.mkdir(parents=True, exist_ok=True)
        keep.write_text("keep\n", encoding="utf-8")

        shell = await _run(executor, ctx, "shell", {"command": "echo hi"})
        assert shell.is_error
        assert shell.code == "TOOL_DENIED"
        assert "文件所有权隔离" in shell.content
        assert "shell" in shell.content
        assert "write_file / edit_file / propose_patch" in shell.content

        exec_argv = await _run(executor, ctx, "exec_argv", {"argv": ["echo", "hi"]}, call_id="c2")
        assert exec_argv.is_error
        assert exec_argv.code == "TOOL_DENIED"
        assert "文件所有权隔离" in exec_argv.content

        delete = await _run(
            executor,
            ctx,
            "delete_path",
            {"path": "src/a/keep.py"},
            call_id="c3",
        )
        assert delete.is_error
        assert delete.code == "TOOL_DENIED"
        assert "文件所有权隔离" in delete.content
        assert "delete_path" in delete.content
        assert keep.exists()
    finally:
        await runtime.close()


async def test_batch_session_read_tools_and_report_pass_the_ownership_gate(
    tmp_path: Path,
) -> None:
    runtime = await _runtime(tmp_path)
    try:
        (_log, executor, _services, ctx) = await _batch_session(runtime, ("src/a/**",))
        target = tmp_path / "src" / "a" / "readme.txt"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("hello\n", encoding="utf-8")

        read = await _run(executor, ctx, "read_file", {"path": "src/a/readme.txt"})
        assert not read.is_error, read.content
        assert "hello" in read.content

        # 读工具不受 owns 限制（只读批次 owns 为空也可读）。
        outside = await _run(executor, ctx, "read_file", {"path": "src/other.txt"}, call_id="c2")
        assert "文件所有权隔离" not in outside.content

        # orchestration_report 是批次子代理唯一上报通道：不被所有权守卫拦截，
        # 而是进入 handler 由服务判定「只有编排批次的子会话可以上报」→ TOOL_DENIED。
        report = await _run(
            executor,
            ctx,
            "orchestration_report",
            {"batch_id": "a", "status": "done", "changed_files": []},
            call_id="c3",
        )
        assert report.is_error
        assert report.code == "TOOL_DENIED"
        assert "只有编排批次的子会话可以上报" in report.content
        assert "文件所有权隔离" not in report.content
    finally:
        await runtime.close()


async def test_unregistered_session_and_cleanup_restore_unrestricted_writes(
    tmp_path: Path,
) -> None:
    runtime = await _runtime(tmp_path)
    try:
        log = await runtime.new_session(title="main")
        executor, _services, ctx = _turn(runtime, log)
        sid = str(log.session_id)

        # 未登记（主会话 / 普通 task 委派 / 只读批次）：不受所有权限制。
        free = await _run(
            executor, ctx, "write_file", {"path": "anywhere/free.txt", "content": "free\n"}
        )
        assert not free.is_error, free.content
        assert (tmp_path / "anywhere" / "free.txt").read_text(encoding="utf-8") == "free\n"

        # 登记后同一会话受限；清理后（模拟 spawner finally）恢复正常。
        runtime._batch_owns[sid] = ("src/a/**",)
        restricted = await _run(
            executor,
            ctx,
            "write_file",
            {"path": "anywhere/blocked.txt", "content": "nope\n"},
            call_id="c2",
        )
        assert restricted.is_error
        assert restricted.code == "TOOL_DENIED"
        assert "文件所有权隔离" in restricted.content
        assert not (tmp_path / "anywhere" / "blocked.txt").exists()

        runtime._batch_owns.pop(sid, None)
        restored = await _run(
            executor,
            ctx,
            "write_file",
            {"path": "anywhere/restored.txt", "content": "ok\n"},
            call_id="c3",
        )
        assert not restored.is_error, restored.content
        assert (tmp_path / "anywhere" / "restored.txt").read_text(encoding="utf-8") == "ok\n"
    finally:
        await runtime.close()
