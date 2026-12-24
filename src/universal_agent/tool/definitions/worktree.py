"""`worktree_manage`：目录快照隔离工作区（P1-C1）。

不依赖 git：`create` 把当前工作区按共享忽略规则快照到 `data_dir/worktrees/<id>/<label>`，
并复用 `Runtime.switch_workspace` 把本会话的文件/命令工具路由到快照；`discard` 切回源目录
并把快照归档到 `_trash/`（不物理删除）；`stat` / `export` 给出快照与源目录的改动清单与
补丁预览（只读源目录，不回写、不落盘到源目录）。

安全口径：
- 子代理禁用（`is_subagent` → `TOOL_BLOCKED`）：子代理没有独立审批通道，不能改父会话的
  工作区路由；
- 服务缺失（未装配 `WorktreeManager`）→ `TOOL_BLOCKED`；
- `create` / `discard` 改变工作区路由与归档目录，`danger_when` 把它们抬到 `DESTRUCTIVE`
  （R4 逐次确认）；`list` / `stat` / `export` 保持 `READ`；未知 action 按 `WRITE` fail-safe；
- 快照隔离只约束文件工具与相对路径命令，不构成 OS 级沙箱：命令字符串里的绝对路径仍可能
  操作外部文件，由审批层把关（与既有 `Workspace` 口径一致）。

本模块只依赖 tool/kernel/security/model 与 pydantic：服务实现经 `ctx.services["worktrees"]`
注入（bootstrap 装配 `WorktreeManager`），工具本身不 import 运行时。
"""

from __future__ import annotations

from typing import Any, Literal, Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field

from universal_agent.kernel.errors import ErrorCode
from universal_agent.model.types import JsonValue
from universal_agent.security.permission import DangerLevel
from universal_agent.tool.types import (
    ToolContext,
    ToolDefinition,
    ToolOutcome,
)

WorktreeAction = Literal["create", "list", "stat", "export", "discard"]

_SUBAGENT_BLOCKED = "子代理不能管理隔离工作区，请由主会话操作"
_NO_SERVICE_BLOCKED = "隔离工作区服务没有装配（当前运行不支持 worktree_manage）"

# 服务失败码 → 工具错误码闭集。未知码一律 TOOL_FAILED（不猜权限语义）。
_FAILURE_CODE_MAP: dict[str, ErrorCode] = {
    "denied": ErrorCode.TOOL_DENIED,
    str(ErrorCode.TOOL_DENIED): ErrorCode.TOOL_DENIED,
    "not_found": ErrorCode.TOOL_NOT_FOUND,
    str(ErrorCode.TOOL_NOT_FOUND): ErrorCode.TOOL_NOT_FOUND,
    "blocked": ErrorCode.TOOL_BLOCKED,
    str(ErrorCode.TOOL_BLOCKED): ErrorCode.TOOL_BLOCKED,
    "invalid": ErrorCode.TOOL_INVALID_ARGUMENTS,
    str(ErrorCode.TOOL_INVALID_ARGUMENTS): ErrorCode.TOOL_INVALID_ARGUMENTS,
}


@runtime_checkable
class WorktreeService(Protocol):
    """隔离工作区服务（bootstrap 装配 `WorktreeManager`；方法返回普通 dict）。

    约定：`{"ok": True, ...}` 成功；`{"ok": False, "error": "...", "code": "..."}` 失败，
    `code` 取值 `denied` / `not_found` / `blocked` / `invalid` / `failed`。
    """

    async def create(self, *, session_id: str, label: str, reason: str) -> dict[str, Any]: ...

    def list(self, *, session_id: str) -> dict[str, Any]: ...

    async def stat(self, *, session_id: str, snapshot_id: str) -> dict[str, Any]: ...

    async def export(self, *, session_id: str, snapshot_id: str) -> dict[str, Any]: ...

    async def discard(
        self, *, session_id: str, snapshot_id: str, reason: str
    ) -> dict[str, Any]: ...


class WorktreeArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: WorktreeAction = Field(
        default="list",
        description=(
            "操作：create 创建当前工作区的隔离快照并路由过去；list 列出本会话快照；"
            "stat 对比快照与源目录的改动；export 生成补丁预览（只读源目录）；"
            "discard 切回源目录并归档快照（移入 _trash/，不物理删除）"
        ),
    )
    label: str = Field(
        default="",
        max_length=60,
        description="快照目录短标签（仅 create 使用，可省略；默认 snap，非法字符会被替换）",
    )
    snapshot_id: str = Field(
        default="",
        max_length=64,
        description="快照 id，形如 wt_1a2b3c4d（stat / export / discard 必填）",
    )
    reason: str = Field(
        default="",
        max_length=200,
        description="操作原因（create / discard 可填，仅记入注册表）",
    )


def _worktree_danger(arguments: dict[str, JsonValue]) -> DangerLevel:
    """按 action 细化危险等级：create/discard 是 DESTRUCTIVE，读类 READ，未知 WRITE。"""
    action = arguments.get("action")
    if action in ("create", "discard"):
        return DangerLevel.DESTRUCTIVE
    if action in ("list", "stat", "export"):
        return DangerLevel.READ
    return DangerLevel.WRITE


def _blocked(content: str) -> ToolOutcome:
    return ToolOutcome(content=content, is_error=True, code=str(ErrorCode.TOOL_BLOCKED))


def _invalid(content: str) -> ToolOutcome:
    return ToolOutcome(content=content, is_error=True, code=str(ErrorCode.TOOL_INVALID_ARGUMENTS))


def _failure_outcome(result: dict[str, Any]) -> ToolOutcome:
    raw_code = str(result.get("code") or "")
    code = _FAILURE_CODE_MAP.get(raw_code, ErrorCode.TOOL_FAILED)
    error = str(result.get("error") or "").strip() or "隔离工作区操作失败"
    return ToolOutcome(
        content=f"隔离工作区操作失败：{error}",
        is_error=True,
        code=str(code),
        value={"ok": False, "code": str(code)},
    )


def _as_str_list(value: Any) -> list[str]:
    if not isinstance(value, list):
        return []
    return [str(item) for item in value]


def _as_int(value: Any, default: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        return default
    return value


def _success_content(action: str, result: dict[str, Any]) -> str:
    """把服务结果渲成模型可读的一段文本（固定格式，token 有界）。"""
    if action == "create":
        snapshot_id = str(result.get("snapshot_id") or "?")
        path = str(result.get("path") or "")
        source = str(result.get("source_workspace") or "")
        files = _as_int(result.get("files"), 0)
        return (
            f"已创建隔离工作区快照 {snapshot_id}：新工作区 {path}（源工作区 {source}，"
            f"{files} 个文件）。本会话后续文件工具与相对路径命令都在该快照内执行；"
            "快照隔离不构成 OS 级沙箱，绝对路径命令仍受审批约束。"
        )
    if action == "list":
        snapshots = result.get("snapshots")
        if not isinstance(snapshots, list) or not snapshots:
            return "当前会话没有隔离工作区快照。"
        lines = [f"当前会话的隔离工作区快照（{len(snapshots)} 个）："]
        for item in snapshots:
            if not isinstance(item, dict):
                continue
            current = "（当前工作区）" if item.get("current") else ""
            lines.append(
                f"- {item.get('snapshot_id', '?')} · {item.get('label', '') or 'snap'} · "
                f"{item.get('path', '')} · {item.get('status', '')}{current}"
            )
        return "\n".join(lines)
    if action == "stat":
        added = _as_str_list(result.get("added"))
        deleted = _as_str_list(result.get("deleted"))
        modified = _as_str_list(result.get("modified"))
        added_total = _as_int(result.get("added_total"), len(added))
        deleted_total = _as_int(result.get("deleted_total"), len(deleted))
        modified_total = _as_int(result.get("modified_total"), len(modified))
        truncated = "（列表已截断）" if result.get("truncated") else ""
        current = "当前工作区" if result.get("is_current") else "非当前工作区"
        lines = [
            f"快照 {result.get('snapshot_id', '?')}（{current}）对比结果："
            f"新增 {added_total} · 修改 {modified_total} · 删除 {deleted_total}{truncated}",
            f"源工作区：{result.get('source_workspace', '')}",
        ]
        if added:
            lines.append("新增：" + "、".join(added))
        if modified:
            lines.append("修改：" + "、".join(modified))
        if deleted:
            lines.append("删除：" + "、".join(deleted))
        return "\n".join(lines)
    if action == "export":
        patch = str(result.get("patch") or "")
        lines = [
            f"快照 {result.get('snapshot_id', '?')} 补丁预览（只读源目录，未回写）："
            f"新增 {_as_int(result.get('added_total'), 0)} · "
            f"修改 {_as_int(result.get('modified_total'), 0)} · "
            f"删除 {_as_int(result.get('deleted_total'), 0)}"
        ]
        skipped = result.get("skipped")
        if isinstance(skipped, list) and skipped:
            skipped_paths = [
                str(item.get("path", "")) if isinstance(item, dict) else str(item)
                for item in skipped
            ]
            lines.append("跳过（二进制/不可解码/过大）：" + "、".join(skipped_paths))
        if patch:
            lines.append(patch)
            if result.get("truncated"):
                lines.append("…（补丁已截断，仅预览前段）")
        else:
            lines.append("（没有可生成补丁的文本改动）")
        return "\n".join(lines)
    if action == "discard":
        return (
            f"已归档隔离工作区快照 {result.get('snapshot_id', '?')}："
            f"归档路径 {result.get('archived_to', '') or '（目录不存在，仅更新注册表）'}；"
            f"当前工作区 {result.get('current_workspace', '')}"
        )
    return str(result)


def _as_mapping(value: Any) -> dict[str, Any] | None:
    """服务返回值必须是 dict；经 `Any` 收口一次，运行时的类型守卫不被静态判成恒真。"""
    raw: Any = value
    return raw if isinstance(raw, dict) else None


async def _worktree_manage(ctx: ToolContext, args: WorktreeArgs) -> ToolOutcome:
    if ctx.services.get("is_subagent"):
        return _blocked(_SUBAGENT_BLOCKED)
    service = ctx.services.get("worktrees")
    if not isinstance(service, WorktreeService):
        return _blocked(_NO_SERVICE_BLOCKED)

    action = args.action
    # 显式声明为 object：服务实现可能返回任何东西，下面的 dict 守卫在运行时是防御，
    # 类型上也必须不是"恒真"（否则 mypy 判不可达）。
    result: object
    try:
        if action == "create":
            result = await service.create(
                session_id=ctx.session_id,
                label=args.label.strip(),
                reason=args.reason,
            )
        elif action == "list":
            result = service.list(session_id=ctx.session_id)
        else:
            if not args.snapshot_id.strip():
                return _invalid(
                    f"action={action} 必须提供 snapshot_id（快照 id，形如 wt_xxxxxxxx）"
                )
            if action == "stat":
                result = await service.stat(
                    session_id=ctx.session_id, snapshot_id=args.snapshot_id.strip()
                )
            elif action == "export":
                result = await service.export(
                    session_id=ctx.session_id, snapshot_id=args.snapshot_id.strip()
                )
            else:
                result = await service.discard(
                    session_id=ctx.session_id,
                    snapshot_id=args.snapshot_id.strip(),
                    reason=args.reason,
                )
    except Exception as exc:  # 服务异常收敛为工具失败，不向 loop 抛
        return ToolOutcome(
            content=f"隔离工作区操作失败：{type(exc).__name__}: {exc}",
            is_error=True,
            code=str(ErrorCode.TOOL_FAILED),
        )
    payload = _as_mapping(result)
    if payload is None:
        return ToolOutcome(
            content="隔离工作区服务返回了无法识别的结果",
            is_error=True,
            code=str(ErrorCode.TOOL_FAILED),
        )
    if payload.get("ok") is not True:
        return _failure_outcome(payload)
    return ToolOutcome(content=_success_content(action, payload), value=payload)


def build_worktree_tools() -> list[ToolDefinition]:
    return [
        ToolDefinition(
            name="worktree_manage",
            priority=8,
            category="workspace",
            always_visible=False,
            description=(
                "隔离工作区（目录快照，不依赖 git）：create 把当前工作区快照到 "
                "data_dir/worktrees 下的隔离目录并让本会话后续文件/命令工具在快照内执行"
                "（DESTRUCTIVE，逐次确认；同会话同时只允许一个活动快照）；list 列出本会话快照；"
                "stat/export 对比快照与源目录给出改动清单与补丁预览（export 只读源目录、"
                "不回写）；discard 切回源目录并把快照归档到 _trash/（DESTRUCTIVE，不物理删除）。"
                "stat/export/discard 需传 snapshot_id。隔离只约束文件工具与相对路径命令，"
                "不构成 OS 级沙箱。仅主会话可用（子代理禁用）。"
            ),
            args_model=WorktreeArgs,
            handler=_worktree_manage,
            # 静态 READ 保留（处置库列表可见）；真实审批档位由 danger_when 按 action 抬升。
            danger=DangerLevel.READ,
            danger_when=_worktree_danger,
            concurrency_safe=False,
            timeout_s=300.0,
        )
    ]


__all__ = [
    "WorktreeAction",
    "WorktreeArgs",
    "WorktreeService",
    "build_worktree_tools",
]
