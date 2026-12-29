"""P1-C1 `worktree_manage` 工具：定义契约、危险等级细化、参数校验与失败码映射。

安全口径：`danger` 静态为 READ（处置库可见），`danger_when` 把 create/discard 抬到
DESTRUCTIVE、读类保持 READ、未知 action 按 WRITE fail-safe；子代理与缺少服务一律
`TOOL_BLOCKED`；服务失败码 denied/not_found/blocked/invalid 映射到对应工具错误码，
其余（含异常/非 dict 返回）收敛为 `TOOL_FAILED`，绝不向 loop 抛。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from universal_agent.bootstrap.default_tools import build_default_tools
from universal_agent.bootstrap.worktree_wiring import WorktreeManager
from universal_agent.kernel.errors import ErrorCode
from universal_agent.security.permission import DangerLevel
from universal_agent.session.store import JsonlStore
from universal_agent.tool.definitions.worktree import (
    WorktreeArgs,
    WorktreeService,
    build_worktree_tools,
)
from universal_agent.tool.execution.local import LocalExecution, Workspace
from universal_agent.tool.types import ToolContext, ToolDefinition, ToolOutcome

SESSION = "s_worktree_tool"


class _FakeService:
    """满足 `WorktreeService` 协议：记录调用参数，按方法名返回预设结果或抛错。"""

    def __init__(
        self,
        responses: dict[str, Any] | None = None,
        errors: dict[str, Exception] | None = None,
    ) -> None:
        self.responses = responses or {}
        self.errors = errors or {}
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def _resolve(self, name: str, kwargs: dict[str, Any]) -> Any:
        self.calls.append((name, kwargs))
        error = self.errors.get(name)
        if error is not None:
            raise error
        return self.responses.get(name)

    async def create(
        self,
        *,
        session_id: str,
        label: str,
        reason: str,
        mode: str = "snapshot",
        base_ref: str = "",
    ) -> Any:
        kwargs = {"session_id": session_id, "label": label, "reason": reason}
        if mode == "git":
            kwargs.update(mode=mode, base_ref=base_ref)
        return self._resolve("create", kwargs)

    def list_snapshots(self, *, session_id: str) -> Any:
        return self._resolve("list", {"session_id": session_id})

    async def stat(self, *, session_id: str, snapshot_id: str) -> Any:
        return self._resolve("stat", {"session_id": session_id, "snapshot_id": snapshot_id})

    async def export(self, *, session_id: str, snapshot_id: str) -> Any:
        return self._resolve("export", {"session_id": session_id, "snapshot_id": snapshot_id})

    async def discard(self, *, session_id: str, snapshot_id: str, reason: str) -> Any:
        return self._resolve(
            "discard", {"session_id": session_id, "snapshot_id": snapshot_id, "reason": reason}
        )


def _definition() -> ToolDefinition:
    tools = build_worktree_tools()
    assert len(tools) == 1
    return tools[0]


async def _call(services: dict[str, object], payload: dict[str, Any]) -> ToolOutcome:
    ctx = ToolContext(session_id=SESSION, turn=1, step=1, services=services)
    return await _definition().handler(ctx, WorktreeArgs.model_validate(payload))


def test_definition_contract() -> None:
    definition = _definition()
    assert definition.name == "worktree_manage"
    assert definition.category == "workspace"
    assert definition.priority == 8
    assert definition.always_visible is False
    assert definition.concurrency_safe is False
    assert definition.timeout_s == 300.0
    assert definition.danger is DangerLevel.READ
    assert definition.danger_when is not None
    assert definition.args_model is WorktreeArgs
    assert definition.description.startswith("隔离工作区")
    assert "DESTRUCTIVE" in definition.description
    assert "不构成 OS 级沙箱" in definition.description


@pytest.mark.parametrize(
    ("action", "expected"),
    [
        ("create", DangerLevel.DESTRUCTIVE),
        ("discard", DangerLevel.DESTRUCTIVE),
        ("list", DangerLevel.READ),
        ("stat", DangerLevel.READ),
        ("export", DangerLevel.READ),
        ("bogus", DangerLevel.WRITE),
        ("", DangerLevel.WRITE),
    ],
)
def test_danger_when_maps_action(action: str, expected: DangerLevel) -> None:
    danger_when = _definition().danger_when
    assert danger_when is not None
    assert danger_when({"action": action}) is expected


def test_danger_when_unknown_or_missing_is_write_fail_safe() -> None:
    danger_when = _definition().danger_when
    assert danger_when is not None
    assert danger_when({}) is DangerLevel.WRITE
    assert danger_when({"action": None}) is DangerLevel.WRITE
    assert danger_when({"action": 3}) is DangerLevel.WRITE


def test_args_defaults_and_rejections() -> None:
    defaults = WorktreeArgs()
    assert defaults.action == "list"
    assert defaults.label == ""
    assert defaults.snapshot_id == ""
    assert defaults.reason == ""

    with pytest.raises(ValidationError):
        WorktreeArgs.model_validate({"action": "rm_rf"})
    with pytest.raises(ValidationError):
        WorktreeArgs.model_validate({"action": "list", "extra": 1})
    with pytest.raises(ValidationError):
        WorktreeArgs.model_validate({"action": "create", "label": "x" * 61})
    with pytest.raises(ValidationError):
        WorktreeArgs.model_validate({"action": "stat", "snapshot_id": "x" * 65})
    with pytest.raises(ValidationError):
        WorktreeArgs.model_validate({"action": "create", "reason": "x" * 201})


def test_real_manager_satisfies_service_protocol(tmp_path: Path) -> None:
    manager = WorktreeManager(
        data_dir=tmp_path / "data",
        store=JsonlStore(tmp_path / "data" / "sessions"),
        current_root=lambda: tmp_path,
        switch_workspace=lambda path: {"path": str(path)},
    )
    assert isinstance(manager, WorktreeService)
    assert not isinstance(object(), WorktreeService)


async def test_git_mode_passes_requested_baseline_and_reports_branch() -> None:
    service = _FakeService(
        {"create": {"ok": True, "mode": "git", "branch": "ua/wt_1234", "base_commit": "abc123"}}
    )
    outcome = await _call(
        {"worktrees": service},
        {"action": "create", "mode": "git", "base_ref": " origin/main "},
    )
    assert not outcome.is_error
    assert "ua/wt_1234" in outcome.content
    assert service.calls == [
        (
            "create",
            {
                "session_id": SESSION,
                "label": "",
                "reason": "",
                "mode": "git",
                "base_ref": "origin/main",
            },
        )
    ]


async def test_subagent_is_blocked_without_calling_service() -> None:
    service = _FakeService({"list": {"ok": True, "snapshots": []}})

    outcome = await _call({"is_subagent": True, "worktrees": service}, {"action": "list"})

    assert outcome.is_error is True
    assert outcome.code == str(ErrorCode.TOOL_BLOCKED)
    assert "子代理" in outcome.content
    assert service.calls == []


@pytest.mark.parametrize("worktrees", [None, "not-a-service", object()])
async def test_missing_or_invalid_service_is_blocked(worktrees: object) -> None:
    services: dict[str, object] = {} if worktrees is None else {"worktrees": worktrees}

    outcome = await _call(services, {"action": "list"})

    assert outcome.is_error is True
    assert outcome.code == str(ErrorCode.TOOL_BLOCKED)
    assert "没有装配" in outcome.content


async def test_create_success_content_and_call_args() -> None:
    result = {
        "ok": True,
        "snapshot_id": "wt_1234abcd",
        "label": "demo",
        "path": "/snap/wt_1234abcd/demo",
        "source_workspace": "/proj",
        "files": 12,
        "bytes": 340,
        "skipped": 2,
        "reason": "试一下",
    }
    service = _FakeService({"create": result})

    outcome = await _call(
        {"worktrees": service},
        {"action": "create", "label": "demo", "reason": "试一下"},
    )

    assert outcome.is_error is False
    assert outcome.code is None
    assert outcome.value == result
    assert "wt_1234abcd" in outcome.content
    assert "/snap/wt_1234abcd/demo" in outcome.content
    assert "/proj" in outcome.content
    assert "12 个文件" in outcome.content
    assert "不构成 OS 级沙箱" in outcome.content
    assert service.calls == [
        ("create", {"session_id": SESSION, "label": "demo", "reason": "试一下"})
    ]


async def test_list_success_empty_and_non_empty() -> None:
    empty = _FakeService({"list": {"ok": True, "snapshots": [], "current_root": "/proj"}})
    outcome_empty = await _call({"worktrees": empty}, {"action": "list"})
    assert outcome_empty.is_error is False
    assert "没有隔离工作区快照" in outcome_empty.content
    assert empty.calls == [("list", {"session_id": SESSION})]

    listed = {
        "ok": True,
        "snapshots": [
            {
                "snapshot_id": "wt_aaaa0001",
                "label": "one",
                "path": "/data/worktrees/wt_aaaa0001/one",
                "source_workspace": "/proj",
                "status": "active",
                "created_at": "2026-12-24T00:00:00+00:00",
                "current": True,
            },
            {
                "snapshot_id": "wt_bbbb0002",
                "label": "",
                "path": "/data/worktrees/wt_bbbb0002/snap",
                "source_workspace": "/proj",
                "status": "discarded",
                "created_at": "2026-12-23T00:00:00+00:00",
                "current": False,
            },
        ],
        "current_root": "/data/worktrees/wt_aaaa0001/one",
    }
    service = _FakeService({"list": listed})
    outcome = await _call({"worktrees": service}, {"action": "list"})
    assert outcome.is_error is False
    assert "2 个" in outcome.content
    assert "wt_aaaa0001" in outcome.content
    assert "（当前工作区）" in outcome.content
    assert "wt_bbbb0002" in outcome.content
    assert "snap" in outcome.content
    assert "discarded" in outcome.content


async def test_stat_content_lists_totals_and_truncation_flag() -> None:
    result = {
        "ok": True,
        "snapshot_id": "wt_stat0001",
        "is_current": True,
        "source_workspace": "/proj",
        "added": ["new.py"],
        "modified": ["a.txt"],
        "deleted": ["old.txt"],
        "added_total": 1,
        "modified_total": 1,
        "deleted_total": 1,
        "truncated": True,
    }
    service = _FakeService({"stat": result})

    outcome = await _call({"worktrees": service}, {"action": "stat", "snapshot_id": "wt_stat0001"})

    assert outcome.is_error is False
    assert "wt_stat0001" in outcome.content
    assert "当前工作区" in outcome.content
    assert "新增 1 · 修改 1 · 删除 1" in outcome.content
    assert "列表已截断" in outcome.content
    assert "新增：new.py" in outcome.content
    assert "修改：a.txt" in outcome.content
    assert "删除：old.txt" in outcome.content
    assert "/proj" in outcome.content
    assert service.calls == [("stat", {"session_id": SESSION, "snapshot_id": "wt_stat0001"})]


async def test_stat_empty_and_not_current_content() -> None:
    result = {
        "ok": True,
        "snapshot_id": "wt_stat0002",
        "is_current": False,
        "source_workspace": "/proj",
        "added": [],
        "modified": [],
        "deleted": [],
        "added_total": 0,
        "modified_total": 0,
        "deleted_total": 0,
        "truncated": False,
    }
    outcome = await _call(
        {"worktrees": _FakeService({"stat": result})},
        {"action": "stat", "snapshot_id": "wt_stat0002"},
    )
    assert outcome.is_error is False
    assert "非当前工作区" in outcome.content
    assert "新增 0 · 修改 0 · 删除 0" in outcome.content
    assert "列表已截断" not in outcome.content
    assert "新增：" not in outcome.content


async def test_export_content_patch_skipped_and_truncated() -> None:
    result = {
        "ok": True,
        "snapshot_id": "wt_exp00001",
        "is_current": True,
        "added": ["x.txt"],
        "modified": [],
        "deleted": [],
        "added_total": 1,
        "modified_total": 0,
        "deleted_total": 0,
        "patch": "--- a/x.txt\n+++ b/x.txt\n+hello\n",
        "truncated": True,
        "skipped": [{"path": "bin.dat", "reason": "binary"}],
    }
    service = _FakeService({"export": result})

    outcome = await _call(
        {"worktrees": service}, {"action": "export", "snapshot_id": "wt_exp00001"}
    )

    assert outcome.is_error is False
    assert "补丁预览" in outcome.content
    assert "只读源目录" in outcome.content
    assert "新增 1 · 修改 0 · 删除 0" in outcome.content
    assert "bin.dat" in outcome.content
    assert "--- a/x.txt" in outcome.content
    assert "+hello" in outcome.content
    assert "补丁已截断" in outcome.content
    assert service.calls == [("export", {"session_id": SESSION, "snapshot_id": "wt_exp00001"})]


async def test_export_content_without_patch_or_skipped() -> None:
    result = {
        "ok": True,
        "snapshot_id": "wt_exp00002",
        "is_current": False,
        "added_total": 0,
        "modified_total": 0,
        "deleted_total": 1,
        "patch": "",
        "truncated": False,
        "skipped": [],
    }
    outcome = await _call(
        {"worktrees": _FakeService({"export": result})},
        {"action": "export", "snapshot_id": "wt_exp00002"},
    )
    assert outcome.is_error is False
    assert "没有可生成补丁的文本改动" in outcome.content
    assert "跳过" not in outcome.content
    assert "补丁已截断" not in outcome.content


async def test_discard_content_and_args() -> None:
    result = {
        "ok": True,
        "snapshot_id": "wt_disc0001",
        "archived_to": "/data/worktrees/_trash/wt_disc0001_20261224T000000",
        "restored_workspace": "/proj",
        "current_workspace": "/proj",
        "status": "discarded",
    }
    service = _FakeService({"discard": result})

    outcome = await _call(
        {"worktrees": service},
        {"action": "discard", "snapshot_id": "wt_disc0001", "reason": "收工"},
    )

    assert outcome.is_error is False
    assert "wt_disc0001" in outcome.content
    assert "/data/worktrees/_trash/wt_disc0001_20261224T000000" in outcome.content
    assert "/proj" in outcome.content
    assert service.calls == [
        (
            "discard",
            {"session_id": SESSION, "snapshot_id": "wt_disc0001", "reason": "收工"},
        )
    ]


@pytest.mark.parametrize("action", ["stat", "export", "discard"])
@pytest.mark.parametrize("snapshot_id", ["", "   "])
async def test_snapshot_actions_require_snapshot_id(action: str, snapshot_id: str) -> None:
    service = _FakeService()

    outcome = await _call({"worktrees": service}, {"action": action, "snapshot_id": snapshot_id})

    assert outcome.is_error is True
    assert outcome.code == str(ErrorCode.TOOL_INVALID_ARGUMENTS)
    assert "snapshot_id" in outcome.content
    assert service.calls == []


async def test_snapshot_id_and_label_are_stripped_for_service() -> None:
    service = _FakeService(
        {
            "stat": {"ok": True, "snapshot_id": "wt_abc", "is_current": False},
            "create": {"ok": True, "snapshot_id": "wt_new"},
        }
    )

    await _call({"worktrees": service}, {"action": "stat", "snapshot_id": "  wt_abc  "})
    await _call({"worktrees": service}, {"action": "create", "label": "  demo  "})

    assert service.calls[0] == ("stat", {"session_id": SESSION, "snapshot_id": "wt_abc"})
    assert service.calls[1] == ("create", {"session_id": SESSION, "label": "demo", "reason": ""})


@pytest.mark.parametrize(
    ("raw_code", "expected"),
    [
        ("denied", ErrorCode.TOOL_DENIED),
        (str(ErrorCode.TOOL_DENIED), ErrorCode.TOOL_DENIED),
        ("not_found", ErrorCode.TOOL_NOT_FOUND),
        (str(ErrorCode.TOOL_NOT_FOUND), ErrorCode.TOOL_NOT_FOUND),
        ("blocked", ErrorCode.TOOL_BLOCKED),
        (str(ErrorCode.TOOL_BLOCKED), ErrorCode.TOOL_BLOCKED),
        ("invalid", ErrorCode.TOOL_INVALID_ARGUMENTS),
        (str(ErrorCode.TOOL_INVALID_ARGUMENTS), ErrorCode.TOOL_INVALID_ARGUMENTS),
        ("failed", ErrorCode.TOOL_FAILED),
        ("something_else", ErrorCode.TOOL_FAILED),
        ("", ErrorCode.TOOL_FAILED),
    ],
)
async def test_failure_codes_map_to_tool_error_codes(raw_code: str, expected: ErrorCode) -> None:
    service = _FakeService({"list": {"ok": False, "code": raw_code, "error": "服务说不行"}})

    outcome = await _call({"worktrees": service}, {"action": "list"})

    assert outcome.is_error is True
    assert outcome.code == str(expected)
    assert "服务说不行" in outcome.content
    assert outcome.value == {"ok": False, "code": str(expected)}


async def test_failure_without_message_gets_generic_text() -> None:
    service = _FakeService({"list": {"ok": False, "code": "failed"}})

    outcome = await _call({"worktrees": service}, {"action": "list"})

    assert outcome.is_error is True
    assert outcome.code == str(ErrorCode.TOOL_FAILED)
    assert "隔离工作区操作失败" in outcome.content


async def test_service_exception_and_non_dict_result_become_failed() -> None:
    broken = _FakeService(errors={"create": RuntimeError("磁盘炸了")})
    outcome_exc = await _call({"worktrees": broken}, {"action": "create"})
    assert outcome_exc.is_error is True
    assert outcome_exc.code == str(ErrorCode.TOOL_FAILED)
    assert "RuntimeError" in outcome_exc.content
    assert "磁盘炸了" in outcome_exc.content

    weird = _FakeService({"list": ["not", "a", "dict"]})
    outcome_weird = await _call({"worktrees": weird}, {"action": "list"})
    assert outcome_weird.is_error is True
    assert outcome_weird.code == str(ErrorCode.TOOL_FAILED)
    assert "无法识别" in outcome_weird.content


def test_worktree_manage_registered_in_default_tools(tmp_path: Path) -> None:
    execution = LocalExecution(Workspace(tmp_path))
    names = [definition.name for definition in build_default_tools(execution)]
    assert "worktree_manage" in names
    assert names.count("worktree_manage") == 1
