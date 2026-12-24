"""delete_path 的定义、参数、阈值、清单解析与影响面合成（纯单测，不碰审批执行链）。"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from universal_agent.bootstrap.default_tools import build_default_tools
from universal_agent.interfaces.api.product_views import approval_payload
from universal_agent.model.types import JsonValue
from universal_agent.security.permission import DangerLevel
from universal_agent.tool.definitions.delete import (
    AI_DELETE_BULK_WARN,
    AI_DELETE_PATHS_LIMIT,
    AI_DELETE_SIZE_ASK,
    AI_DELETE_TREE_DEPTH,
    AI_DELETE_TREE_ENTRIES,
    DeletePathArgs,
    build_delete_tools,
    delete_command_hint,
    delete_permanent,
)
from universal_agent.tool.execution.delete import (
    PERMANENT_WORDING,
    RECYCLE_WORDING,
    DeleteExecutor,
    channel_wording,
    delete_approval_channel_rejection,
)
from universal_agent.tool.execution.local import (
    ExecError,
    LocalExecution,
    Workspace,
)


def _executor(tmp_path: Path, **kwargs: object) -> DeleteExecutor:
    options: dict[str, object] = {
        "paths_limit": AI_DELETE_PATHS_LIMIT,
        "bulk_warn": AI_DELETE_BULK_WARN,
        "size_ask": AI_DELETE_SIZE_ASK,
        "tree_depth": AI_DELETE_TREE_DEPTH,
        "tree_entries_limit": AI_DELETE_TREE_ENTRIES,
    }
    options.update(kwargs)
    return DeleteExecutor(Workspace(tmp_path), **options)  # type: ignore[arg-type]


def _definition() -> object:
    tools = build_delete_tools(LocalExecution(Workspace(Path.cwd())))
    assert len(tools) == 1
    return tools[0]


# ————————————————————————— 定义与装配 —————————————————————————


def test_delete_definition_is_destructive_and_always_confirm() -> None:
    definition = _definition()
    assert definition.name == "delete_path"  # type: ignore[attr-defined]
    assert definition.danger is DangerLevel.DESTRUCTIVE  # type: ignore[attr-defined]
    assert definition.always_confirm is True  # type: ignore[attr-defined]
    assert definition.concurrency_safe is False  # type: ignore[attr-defined]
    assert definition.target_args == ("path", "paths")  # type: ignore[attr-defined]
    assert definition.danger_when is not None  # type: ignore[attr-defined]


def test_delete_definition_description_prefers_tool_over_shell() -> None:
    description = _definition().description  # type: ignore[attr-defined]
    assert "优先用本工具替代 shell 删除命令" in description
    assert "回收站" in description
    assert "可恢复" in description
    assert "无「记住」选项" in description
    assert "permanent=true" in description
    assert "禁通配符" in description


def test_delete_schema_has_exactly_three_model_facing_parameters() -> None:
    schema = _definition().schema()  # type: ignore[attr-defined]
    assert schema.name == "delete_path"
    assert set(schema.parameters["properties"]) == {"path", "paths", "permanent"}
    assert schema.parameters["required"] == []
    # 影响面注入位不给模型看
    assert "delete_impact" not in schema.parameters["properties"]


def test_delete_tool_is_in_default_assembly_once() -> None:
    tools = build_default_tools(LocalExecution(Workspace(Path.cwd())))
    names = [tool.name for tool in tools]
    assert names.count("delete_path") == 1
    # 媒体工具先装配（read_image/read_video 在 delete_path 之前），不锁死下标。
    assert names.index("read_image") < names.index("delete_path") < names.index("shell")


def test_thresholds_match_reference_constants() -> None:
    assert AI_DELETE_PATHS_LIMIT == 20
    assert AI_DELETE_BULK_WARN == 40
    assert AI_DELETE_SIZE_ASK == 256 * 1024 * 1024
    assert AI_DELETE_TREE_DEPTH == 8
    assert AI_DELETE_TREE_ENTRIES == 400
    args = DeletePathArgs()
    assert args.path is None and args.paths is None and args.permanent is False


# ————————————————————————— 清单解析 —————————————————————————


def test_collect_targets_single_path_and_shape_tolerance(tmp_path: Path) -> None:
    ex = _executor(tmp_path)
    assert ex.collect_targets({"path": "a.txt"}).raw_list == ("a.txt",)
    assert ex.collect_targets({"paths": ["a.txt", "b.txt"]}).raw_list == ("a.txt", "b.txt")
    assert ex.collect_targets({"paths": " a.txt "}).raw_list == ("a.txt",)
    assert ex.collect_targets({"path": ["a.txt", "b.txt"]}).raw_list == ("a.txt", "b.txt")
    assert ex.collect_targets({"path": "a.txt", "paths": ["b.txt"]}).raw_list == ("b.txt",)


def test_collect_targets_rejects_missing_glob_empty_and_bad_entries(tmp_path: Path) -> None:
    ex = _executor(tmp_path)
    assert ex.collect_targets({}).ok is False
    assert "需要提供 path" in ex.collect_targets({}).error
    assert ex.collect_targets({"paths": ["*.py"]}).ok is False
    assert "通配符" in ex.collect_targets({"paths": ["a?", "b.txt"]}).error
    assert ex.collect_targets({"paths": ["a.txt", "  "]}).ok is False
    assert ex.collect_targets({"paths": ["a.txt", {"x": 1}]}).ok is False


def test_collect_targets_rejects_over_limit_whole_order(tmp_path: Path) -> None:
    ex = _executor(tmp_path)
    result = ex.collect_targets({"paths": [f"f{i}.txt" for i in range(21)]})
    assert result.ok is False
    assert "一次最多删除 20 个条目" in result.error
    assert ex.collect_targets({"paths": [f"f{i}.txt" for i in range(20)]}).ok is True


# ————————————————————————— 影响面 / risky 合成 —————————————————————————


def test_inspect_reports_file_and_directory_impact(tmp_path: Path) -> None:
    (tmp_path / "a.txt").write_text("hello", encoding="utf-8")
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "b.txt").write_text("world", encoding="utf-8")
    assessment = _executor(tmp_path).assess({"paths": ["a.txt", "sub"]})
    assert assessment.denied is None
    assert assessment.total_entries == 2
    # totalSize 只计非目录条目：目录树内的 b.txt 不并入。
    assert assessment.total_size == 5
    card = assessment.card_payload()
    assert card["permanent"] is False
    assert card["risky"] is False
    entries = card["entries"]
    assert isinstance(entries, list) and len(entries) == 2
    first, second = entries
    assert isinstance(first, dict) and isinstance(second, dict)
    assert first["relPath"] == "a.txt"
    assert first["impact"] == {"isDir": False, "entries": 0, "truncated": False, "size": 5}
    assert second["impact"]["isDir"] is True
    assert second["impact"]["entries"] == 1
    assert second["impact"]["size"] == 0


def test_inspect_marks_deep_tree_truncated(tmp_path: Path) -> None:
    deep = tmp_path / "d0"
    for _ in range(10):
        deep = deep / "next"
        deep.mkdir(parents=True, exist_ok=True)
    (deep / "leaf.txt").write_text("x", encoding="utf-8")
    assessment = _executor(tmp_path).assess({"path": "d0"})
    assert assessment.any_truncated is True
    assert "截断" in assessment.reasons
    assert assessment.risky is True
    assert assessment.ask is True


def test_risky_composition_covers_all_seven_triggers(tmp_path: Path) -> None:
    (tmp_path / "a.txt").write_text("hello", encoding="utf-8")
    (tmp_path / ".git").mkdir()
    (tmp_path / ".git" / "config").write_text("x", encoding="utf-8")
    ex = _executor(tmp_path)

    cases: list[tuple[object, str]] = [
        ({"path": "../outside.txt"}, "越界"),
        ({"path": ".git/config"}, "风险路径"),
        ({"path": "bulk"}, "超批量"),
        ({"path": "a.txt", "permanent": True}, "permanent"),
    ]
    bulk = tmp_path / "bulk"
    bulk.mkdir()
    # 显式清单最多 20 条，超批量只能由单目录展开触发。
    for index in range(41):
        (bulk / f"f{index}.txt").write_text("x", encoding="utf-8")
    for arguments, reason in cases:
        permanent = bool(isinstance(arguments, dict) and arguments.get("permanent") is True)
        assessment = ex.assess(arguments, permanent=permanent)  # type: ignore[arg-type]
        assert reason in assessment.reasons, (arguments, assessment.reasons)
        assert assessment.risky is True and assessment.ask is True

    dirty = _executor(tmp_path, dirty_check=lambda _path: True)
    assert "脏文件" in dirty.assess({"path": "a.txt"}).reasons
    small_size = _executor(tmp_path, size_ask=4)
    assert "超体积" in small_size.assess({"path": "a.txt"}).reasons


def test_non_windows_recycle_channel_fails_closed(tmp_path: Path) -> None:
    (tmp_path / "a.txt").write_text("x", encoding="utf-8")
    ex = _executor(tmp_path, windows=False)
    assessment = ex.assess({"path": "a.txt"})
    result = ex.execute(assessment.entries)
    assert result.all_failed is True
    assert "仅支持 Windows" in result.message()
    assert (tmp_path / "a.txt").exists()


def test_permanent_channel_is_explicit_and_irreversible(tmp_path: Path) -> None:
    (tmp_path / "a.txt").write_text("x", encoding="utf-8")
    ex = _executor(tmp_path, windows=False)
    assessment = ex.assess({"path": "a.txt"}, permanent=True)
    assert "permanent" in assessment.reasons
    assert assessment.card_payload()["permanent"] is True
    result = ex.execute(assessment.entries, permanent=True)
    assert result.permanent is True and result.ok_count == 1
    assert not (tmp_path / "a.txt").exists()
    assert "不可恢复" in result.message()


def test_snapshot_is_files_only_and_outside_workspace(tmp_path: Path) -> None:
    (tmp_path / "a.txt").write_text("hello", encoding="utf-8")
    (tmp_path / "sub").mkdir()
    ex = _executor(tmp_path)
    assessment = ex.assess({"paths": ["a.txt", "sub"]})
    outside = tmp_path.parent / f"{tmp_path.name}-snap"
    ex_out = _executor(tmp_path, snapshot_root=outside)
    copies = ex_out.snapshot(assessment.entries)
    assert len(copies) == 1
    assert copies[0]["relPath"] == "a.txt"
    assert Path(str(copies[0]["backup"])).read_text(encoding="utf-8") == "hello"
    with pytest.raises(ExecError):
        _executor(tmp_path, snapshot_root=tmp_path / "inside").snapshot(assessment.entries)


def test_deny_whole_order_and_mixed_ask_allow(tmp_path: Path) -> None:
    (tmp_path / "a.txt").write_text("x", encoding="utf-8")
    (tmp_path / ".git").mkdir()
    (tmp_path / ".git" / "config").write_text("x", encoding="utf-8")
    ex = _executor(tmp_path)
    escaped = ex.assess({"paths": ["a.txt", "../outside.txt"]})
    assert escaped.denied is not None
    assert "越界" in escaped.reasons
    mixed = ex.assess({"paths": ["a.txt", ".git/config"]})
    assert mixed.denied is None
    assert mixed.ask is True and mixed.mixed is True


# ————————————————————————— 命令引导与拒绝语义 —————————————————————————


def test_delete_command_hint_reuses_security_destructive_reason() -> None:
    assert delete_command_hint("echo hi") is None
    assert delete_command_hint("ls -la") is None
    for command in ("rm foo.txt", "del foo.txt", "Remove-Item foo.txt", "find . -delete"):
        hint = delete_command_hint(command)
        assert hint is not None and "delete_path" in hint
        assert "检测到删除命令" in hint


def test_subagent_context_deterministically_rejected() -> None:
    normal = SimpleNamespace(meta={}, services={})
    assert delete_approval_channel_rejection(normal) is None
    for ctx in (
        SimpleNamespace(meta={"subagent": True}, services={}),
        SimpleNamespace(meta={"parent_session_id": "s_parent"}, services={}),
        SimpleNamespace(meta={"approval_channel": False}, services={}),
        SimpleNamespace(meta={}, services={"subagent": True}),
    ):
        reason = delete_approval_channel_rejection(ctx)
        assert reason is not None and "子代理没有审批通道" in reason


def test_approval_payload_passes_optional_delete_fields() -> None:
    card = {
        "entries": [{"relPath": "a.txt", "impact": {"size": 1}}],
        "impact": {"entriesCount": 1, "totalEntries": 1, "totalSize": 1, "anyTruncated": False},
        "permanent": True,
        "risky": True,
    }
    item = SimpleNamespace(
        tool_call_id="c1",
        session_id="s1",
        tool="delete_path",
        arguments={"path": "a.txt", "delete_impact": card, "password": "secret"},
        danger="destructive",
        reason="risk R4 requires approval",
        must_confirm=True,
    )
    payload = approval_payload(item, {})
    assert payload["must_confirm"] is True
    assert payload["rememberable"] is False
    assert payload["delete_permanent"] is True
    assert payload["delete_risky"] is True
    assert payload["delete_impact"]["totalEntries"] == 1
    assert payload["delete_entries"][0]["relPath"] == "a.txt"
    assert payload["arguments"]["password"] == "[REDACTED]"
    assert payload["arguments"]["delete_impact"]["permanent"] is True


def test_approval_payload_shell_delete_command_hint() -> None:
    item = SimpleNamespace(
        tool_call_id="c2",
        session_id="s1",
        tool="shell",
        arguments={"command": "rm foo.txt"},
        danger="exec",
        reason="mode=ask",
        must_confirm=False,
    )
    payload = approval_payload(item, {})
    assert payload["delete_hint"] is not None
    assert "delete_path" in payload["delete_hint"]
    assert "delete_entries" not in payload


# ————————————————————————— 返工 P0/P1 新增断言 —————————————————————————


@pytest.mark.parametrize(
    ("raw", "expected"),
    [("true", True), (1, True), ("yes", True), (False, False), ("false", False)],
)
def test_delete_permanent_uses_single_validated_source(raw: object, expected: bool) -> None:
    assert delete_permanent({"path": "a.txt", "permanent": raw}) is expected
    assert DeletePathArgs.model_validate({"path": "a.txt", "permanent": raw}).permanent is expected


def test_card_wording_and_channel_follow_permanent() -> None:
    assert channel_wording(True) == PERMANENT_WORDING
    assert channel_wording(False) == RECYCLE_WORDING
    assert "不可恢复" in PERMANENT_WORDING
    assert "可在系统回收站还原" in RECYCLE_WORDING


def test_card_wording_matches_execution_result_message(tmp_path: Path) -> None:
    """卡面措辞 == 实际执行通道：permanent 与回收站两个方向都钉死。"""
    for index, permanent in enumerate((False, True)):
        (tmp_path / f"f{index}.txt").write_text("x", encoding="utf-8")
        ex = _executor(tmp_path)
        assessment = ex.assess({"path": f"f{index}.txt"}, permanent=permanent)
        card = assessment.card_payload()
        result = ex.execute(assessment.entries, permanent=permanent)
        assert card["channel"] == assessment.channel == result.channel
        assert card["wording"] == result.wording
        assert card["permanent"] is result.permanent
        if permanent:
            assert card["channel"] == "permanent"
            assert "不可恢复" in result.message()
            assert "可在系统回收站还原" not in result.message()
        else:
            assert card["channel"] == "recycle"
            assert "可在系统回收站还原" in result.message()
            assert "不可恢复" not in result.message()


def test_approval_impact_is_idempotent_and_assess_has_no_writes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """danger_wen 重复触发时只 assess 一次；assess 不快照、不改动文件。"""
    (tmp_path / "a.txt").write_text("hello", encoding="utf-8")
    definition = _definition()
    assert definition.danger_when is not None  # type: ignore[attr-defined]
    calls: list[dict[str, object]] = []
    original_assess = DeleteExecutor.assess

    def counting(self: DeleteExecutor, arguments: object, *, permanent: bool = False) -> object:
        calls.append(dict(arguments))  # type: ignore[arg-type]
        return original_assess(self, arguments, permanent=permanent)  # type: ignore[arg-type]

    def forbidden_snapshot(self: DeleteExecutor, entries: object) -> object:
        raise AssertionError("assess() 不得产生写副作用（快照只在 handler 内做）")

    monkeypatch.setattr(DeleteExecutor, "assess", counting)
    monkeypatch.setattr(DeleteExecutor, "snapshot", forbidden_snapshot)
    arguments: dict[str, JsonValue] = {"path": "a.txt", "permanent": "true"}
    for _ in range(4):
        assert definition.danger_when(arguments) is DangerLevel.DESTRUCTIVE  # type: ignore[attr-defined]
    assert len(calls) == 1
    card = arguments["delete_impact"]
    assert isinstance(card, dict)
    assert card["channel"] == "permanent"
    assert card["wording"] == PERMANENT_WORDING
    assert (tmp_path / "a.txt").read_text(encoding="utf-8") == "hello"


def test_tree_skips_vcs_and_dependency_directories(tmp_path: Path) -> None:
    # 用一个非根目录的容器承载跳过目录：根目录本身会被 inspect 判为 deny，
    # 不会走 _tree，测不到跳过语义。
    scope = tmp_path / "scope"
    scope.mkdir()
    (scope / "keep.txt").write_text("x", encoding="utf-8")
    for name in (".git", "node_modules", ".venv", "__pycache__", "dist"):
        directory = scope / name
        directory.mkdir()
        (directory / "inside.txt").write_text("x", encoding="utf-8")
        (directory / "deeper").mkdir()
        (directory / "deeper" / "leaf.txt").write_text("x", encoding="utf-8")
    ex = _executor(tmp_path)
    assessment = ex.assess({"path": "scope"})
    # 跳过是口径不是截断：不因跳过目录而标 truncated。
    assert assessment.any_truncated is False
    assert "截断" not in assessment.reasons
    # 只有 keep.txt 一个条目进入影响面；五个跳过目录及其后代都不计入。
    assert assessment.entries[0].impact.entries == 1
    assert assessment.entries[0].impact.size == 0
    assert assessment.total_size == 0
    # 显式列出顶层文件时，其字节才进入 totalSize；目录树内的字节仍不计。
    assert ex.assess({"paths": ["scope/keep.txt", "scope"]}).total_size == 1


def test_total_size_only_non_directory_entries_controls_size_ask(tmp_path: Path) -> None:
    (tmp_path / "big.txt").write_bytes(b"x" * 32)
    (tmp_path / "tree").mkdir()
    for index in range(8):
        (tmp_path / "tree" / f"f{index}.bin").write_bytes(b"x" * 32)
    # 目录树内 256 字节不得并入 totalSize，因此不触发超体积。
    ex = _executor(tmp_path, size_ask=64)
    tree = ex.assess({"path": "tree"})
    assert tree.total_size == 0
    assert "超体积" not in tree.reasons
    both = ex.assess({"paths": ["big.txt", "tree"]})
    assert both.total_size == 32
    assert "超体积" not in both.reasons
    tight = _executor(tmp_path, size_ask=32)
    assert "超体积" in tight.assess({"path": "big.txt"}).reasons


def test_approval_payload_passes_channel_and_wording() -> None:
    card = {
        "entries": [],
        "impact": {"totalEntries": 0, "totalSize": 0},
        "permanent": False,
        "risky": False,
        "channel": "recycle",
        "wording": RECYCLE_WORDING,
    }
    item = SimpleNamespace(
        tool_call_id="c3",
        session_id="s1",
        tool="delete_path",
        arguments={"path": "a.txt", "delete_impact": card},
        danger="destructive",
        reason="risk R4 requires approval",
        must_confirm=True,
    )
    payload = approval_payload(item, {})
    assert payload["delete_channel"] == "recycle"
    assert payload["delete_wording"] == RECYCLE_WORDING
    assert payload["delete_permanent"] is False
