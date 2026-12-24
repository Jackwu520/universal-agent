"""`delete_path` 工具定义：删除量级阈值、参数契约、审批卡影响面注入、命令引导。

阈值集中在这里，执行层由 `build_delete_tools` 显式注入，不出现第二份数值来源。
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

from pydantic import BaseModel, Field

from universal_agent.kernel.errors import ErrorCode
from universal_agent.model.types import JsonValue
from universal_agent.security.permission import DangerLevel
from universal_agent.security.service import _destructive_command_reason
from universal_agent.tool.execution.delete import (
    DeleteExecutor,
    delete_approval_channel_rejection,
)
from universal_agent.tool.execution.local import LocalExecution
from universal_agent.tool.types import (
    ToolContext,
    ToolDefinition,
    ToolOutcome,
)

# 单次调用显式路径条数上限（超过让模型分批发起，每批一张审批卡）。
AI_DELETE_PATHS_LIMIT = 20
# 目录展开后的总条目数上界：超过即转人工弹卡并带警告。
AI_DELETE_BULK_WARN = 40
# 文件总大小门槛：超过不静默占用回收站，转人工并给出「彻底删除」的选择机会。
AI_DELETE_SIZE_ASK = 256 * 1024 * 1024
# 影响面枚举的限深限量：超界标 truncated，绝不无限递归。
AI_DELETE_TREE_DEPTH = 8
AI_DELETE_TREE_ENTRIES = 400

DELETE_COMMAND_GUIDANCE = (
    "删除文件/目录优先用本工具替代 shell 删除命令（rm / Remove-Item / del / find -delete）："
    "审批卡会逐条列出将被删除的条目与影响面，默认移入系统回收站、可恢复，且留下结构化审计；"
    "shell 删除命令没有逐条清单，也不进回收站。"
)


class DeletePathArgs(BaseModel):
    path: str | None = Field(
        default=None, description="单条文件或目录路径（普通字符串）；数组请放 paths"
    )
    paths: list[str] | str | None = Field(
        default=None,
        description=f"一次最多 {AI_DELETE_PATHS_LIMIT} 条显式路径；不支持通配符",
    )
    permanent: bool = Field(
        default=False, description="跳过回收站彻底删除（不可恢复）；任何档位都会强制弹卡"
    )
    # 审批卡影响面的可选承载位：由 `danger_when` 在权限判定前注入，模型不传。
    # 用现有 ApprovalRequest.arguments / ApprovalRecord.arguments 传递，向后兼容、不新增表结构。
    delete_impact: dict[str, Any] | None = Field(default=None, exclude=True)


# 显式 schema：模型只看到三个入参，看不到执行层注入的 delete_impact。
_DELETE_PARAMETERS: dict[str, Any] = {
    "type": "object",
    "properties": {
        "path": {
            "type": "string",
            "description": "单条文件或目录路径，相对工作区根；不支持 glob。给 paths 时忽略。",
        },
        "paths": {
            "type": "array",
            "items": {"type": "string"},
            "description": (
                f"一次最多 {AI_DELETE_PATHS_LIMIT} 条显式路径，一张审批卡覆盖整单；"
                "不支持通配符，先用 glob 查出具体路径再显式传入。"
            ),
        },
        "permanent": {
            "type": "boolean",
            "description": "跳过系统回收站彻底删除（不可恢复），始终强制人工确认。仅用于已确认的垃圾文件。",
        },
    },
    "required": [],
}


def delete_permanent(arguments: Mapping[str, Any]) -> bool:
    """卡面与 handler 共用的唯一 permanent 解析口径。

    模型原始参数可能塞 `"true"` / `1` / `"yes"` 这类宽松值；pydantic 会把它们
    校验成 bool。若卡面用 `is True` 而 handler 用校验结果，就会出现「卡上写可还原、
    实际硬删」。两者都从这里取值，保证卡面措辞 == 实际执行通道。
    `delete_impact` 已 `exclude=True`，重复调用时携带它也不会影响校验。
    """
    return DeletePathArgs.model_validate(dict(arguments)).permanent


def delete_command_hint(command: str) -> str | None:
    """识别 shell 删除命令时提示改用 `delete_path`。

    复用 `security/service.py` 的 `_destructive_command_reason` 判定，不重复造正则，
    也不改 `tool/executor.py` 的审批判定逻辑——只产出守则式提示文本。
    """
    reason = _destructive_command_reason(command)
    if reason is None:
        return None
    return f"检测到删除命令（{reason}）：请改用 delete_path 工具。{DELETE_COMMAND_GUIDANCE}"


def build_delete_tools(execution: LocalExecution) -> list[ToolDefinition]:
    """构建 `delete_path`；`execution.workspace` 就是路径监狱，不另造抽象。"""
    worker = DeleteExecutor(
        execution.workspace,
        paths_limit=AI_DELETE_PATHS_LIMIT,
        bulk_warn=AI_DELETE_BULK_WARN,
        size_ask=AI_DELETE_SIZE_ASK,
        tree_depth=AI_DELETE_TREE_DEPTH,
        tree_entries_limit=AI_DELETE_TREE_ENTRIES,
    )

    # `danger_when` 会被执行器的 `_effective_danger` / `_parallelizable` /
    # `_conflict_keys` 重复调用；按「除 delete_impact 外的参数」缓存卡面，避免重复 IO。
    # assess() 只读（快照只在 handler 内做），缓存不会掩盖任何副作用。
    _card_cache: dict[str, dict[str, JsonValue]] = {}

    def approval_impact(arguments: dict[str, JsonValue]) -> DangerLevel:
        """在权限判定前把影响面挂进同一份 arguments。

        `danger_when` 是现有执行链里唯一在 `_ask` 之前拿到**同一份**实际参数字典的
        同步回调；只追加可选展示字段，绝不改 danger、绝不改工具真正执行的参数对象
        （handler 用的是已校验的 `DeletePathArgs`）。`always_confirm=True` 与
        `DESTRUCTIVE → R4` 仍然兜住「无审批器即拒绝」。
        """
        try:
            key = json.dumps(
                {k: v for k, v in arguments.items() if k != "delete_impact"},
                ensure_ascii=False,
                sort_keys=True,
                default=str,
            )
            card = _card_cache.get(key)
            if card is None:
                card = worker.assess(
                    arguments, permanent=delete_permanent(arguments)
                ).card_payload()
                if len(_card_cache) >= 64:
                    _card_cache.pop(next(iter(_card_cache)))
                _card_cache[key] = card
            arguments["delete_impact"] = card
        except Exception:
            pass  # 影响面注入失败不降低危险等级，审批仍按 R4 走
        return DangerLevel.DESTRUCTIVE

    async def delete_path(ctx: ToolContext, args: DeletePathArgs) -> ToolOutcome:
        # 子代理没有审批通道：确定性拒绝（幻觉调用在这里兜住，不产生副作用）。
        rejection = delete_approval_channel_rejection(ctx)
        if rejection is not None:
            return ToolOutcome(content=rejection, is_error=True, code=str(ErrorCode.TOOL_DENIED))
        paths_value: JsonValue = None
        if isinstance(args.paths, list):
            paths_list: list[JsonValue] = [item for item in args.paths]
            paths_value = paths_list
        elif isinstance(args.paths, str):
            paths_value = args.paths
        arguments: dict[str, JsonValue] = {
            "path": args.path,
            "paths": paths_value,
            "permanent": args.permanent,
        }
        # 与 approval_impact 从同一份 DeletePathArgs 校验结果取 permanent。
        permanent = delete_permanent(arguments)
        assessment = worker.assess(arguments, permanent=permanent)
        if assessment.denied is not None:
            return ToolOutcome(
                content=f"删除清单未发起（整单拒绝）：{assessment.denied}",
                is_error=True,
                code=str(ErrorCode.TOOL_DENIED),
            )
        try:
            snapshots = worker.snapshot(assessment.entries)
        except Exception as exc:
            # 快照必须在工作区外；拿不到就整单拒，不带着「以为有备份」的心态硬删。
            return ToolOutcome(
                content=f"删除前快照失败，整单未执行：{exc}",
                is_error=True,
                code=str(ErrorCode.TOOL_FAILED),
            )
        result = worker.execute(assessment.entries, permanent=permanent)
        result.snapshots = snapshots
        if result.all_failed:
            return ToolOutcome(
                content="删除全部失败：" + "；".join(result.failures),
                is_error=True,
                code=str(ErrorCode.TOOL_FAILED),
            )
        value: dict[str, JsonValue] = {
            "deleted": result.ok_count,
            "total": result.total,
            "permanent": result.permanent,
            "failures": list(result.failures),
            "snapshots": list(result.snapshots),
            "impact": assessment.impact_payload(),
        }
        return ToolOutcome(content=result.message(), value=value)

    return [
        ToolDefinition(
            name="delete_path",
            priority=8,
            category="files",
            always_visible=True,
            description=(
                "删除文件或目录。"
                + DELETE_COMMAND_GUIDANCE
                + f" 支持单条 path 或最多 {AI_DELETE_PATHS_LIMIT} 条的 paths 数组，禁通配符；"
                f"展开总条目超过 {AI_DELETE_BULK_WARN}、目录树枚举截断、"
                f"文件总大小达到 {AI_DELETE_SIZE_ASK // (1024 * 1024)}MB、风险路径、"
                "脏文件或越界路径任一命中都转人工。默认进系统回收站可恢复；"
                "permanent=true 为不可恢复的彻底删除，始终强制弹卡。无「记住」选项。"
            ),
            args_model=DeletePathArgs,
            handler=delete_path,
            danger=DangerLevel.DESTRUCTIVE,
            always_confirm=True,
            target_args=("path", "paths"),
            concurrency_safe=False,
            danger_when=approval_impact,
            parameters=_DELETE_PARAMETERS,
        )
    ]


__all__ = [
    "AI_DELETE_BULK_WARN",
    "AI_DELETE_PATHS_LIMIT",
    "AI_DELETE_SIZE_ASK",
    "AI_DELETE_TREE_DEPTH",
    "AI_DELETE_TREE_ENTRIES",
    "DELETE_COMMAND_GUIDANCE",
    "DeletePathArgs",
    "build_delete_tools",
    "delete_command_hint",
    "delete_permanent",
]
