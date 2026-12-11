"""Permission / Policy：把"要不要问人"变成 Runtime 能力，而不是每个工具里的 if。

三条设计约束：

1. **判定只发生在 ToolExecutor 里**。工具实现不接触审批——否则新增一个工具就要重新想一遍
   安全策略，而漏想的那一次就是事故。
2. **fail-closed**。没有 approver、approver 超时、规则写错，一律按拒绝处理。
   宁可让 Agent 停下来说"需要授权"，也不能悄悄执行了不该执行的命令。
3. **规则可解释**。每个结论都带 `rule` / `reason`，会写进审批事件——
   日后回答"为什么它当时能执行 rm -rf"靠的是这条记录，不是回忆。
"""

from __future__ import annotations

from collections.abc import Sequence
from enum import StrEnum
from fnmatch import fnmatchcase
from typing import Any, Protocol

from pydantic import Field

from universal_agent.agent.intelligence.contracts.types import StrictModel


class DangerLevel(StrEnum):
    """按"能否改变外部世界"分级，不按工具类别分。

    READ 是幂等且无副作用的；WRITE 改文件；EXEC 跑进程；DESTRUCTIVE 不可恢复。
    分四级而不是两级，是因为"写文件"和"删库"共用一个审批档位时，用户只能全放开或全拦。
    """

    READ = "read"
    WRITE = "write"
    EXEC = "exec"
    DESTRUCTIVE = "destructive"


class PermissionMode(StrEnum):
    ASK = "ask"  # 默认：只读放行，其余询问
    ALLOW = "allow"  # 全放行（仅在用户显式选择时）
    READONLY = "readonly"  # 只允许只读工具
    DENY = "deny"  # 全拒（无人值守默认）


class DecisionKind(StrEnum):
    ALLOW = "allow"
    ASK = "ask"
    DENY = "deny"


class Decision(StrictModel):
    kind: DecisionKind
    reason: str
    rule: str | None = None
    # 这次授权能否在本 turn 内复用给同名工具。默认可以——用户已经说过"允许控制灯光"，
    # 就不该为第二盏灯再问一遍。高风险动作由 `Rule.remember=False` 或
    # `ToolDefinition.always_confirm=True` 单独收紧，不是写死在某处判断。
    remember: bool = True


class Rule(StrictModel):
    """一条策略规则。`tool` 与 `value_pattern` 都是 glob，最后匹配者胜出。

    最后匹配者胜出（而不是第一个）是为了让配置文件能"先宽后紧"地写：
    开头 `*: allow`，末尾 `shell: deny`，读起来就是它的实际效果。
    """

    tool: str = "*"
    argument: str | None = None
    value_pattern: str | None = None
    decision: DecisionKind = DecisionKind.ASK
    note: str | None = None
    remember: bool = True

    def matches(self, tool: str, arguments: dict[str, Any]) -> bool:
        if not fnmatchcase(tool, self.tool):
            return False
        if self.argument is None:
            return True
        raw = arguments.get(self.argument)
        if not isinstance(raw, str):
            # 声明了参数匹配但参数不存在/不是字符串 → 不匹配，而不是"默认匹配"。
            # 宽松匹配会让 `argument="path", value_pattern="/etc/*"` 这类规则在参数缺失时误放行。
            return False
        return self.value_pattern is None or fnmatchcase(raw, self.value_pattern)


class ApprovalRequest(StrictModel):
    session_id: str
    tool_call_id: str
    tool: str
    arguments: dict[str, Any] = Field(default_factory=dict)
    danger: DangerLevel
    reason: str


class ApprovalOutcome(StrictModel):
    approved: bool
    note: str | None = None


class Approver(Protocol):
    """人工确认通道。CLI 用终端提示实现，Web 用前端弹窗实现，测试用脚本实现。"""

    async def approve(self, request: ApprovalRequest) -> ApprovalOutcome: ...


class Policy:
    def __init__(
        self,
        *,
        mode: PermissionMode = PermissionMode.ASK,
        rules: Sequence[Rule] = (),
    ) -> None:
        self._mode = mode
        self._rules = tuple(rules)

    @property
    def mode(self) -> PermissionMode:
        return self._mode

    @property
    def rules(self) -> tuple[Rule, ...]:
        return self._rules

    def check(self, tool: str, arguments: dict[str, Any], danger: DangerLevel) -> Decision:
        for rule in reversed(self._rules):
            if rule.matches(tool, arguments):
                return Decision(
                    kind=rule.decision,
                    reason=rule.note or f"matched rule {rule.tool}",
                    rule=rule.tool,
                    remember=rule.remember,
                )
        return self._by_mode(danger)

    def _by_mode(self, danger: DangerLevel) -> Decision:
        if self._mode is PermissionMode.ALLOW:
            return Decision(kind=DecisionKind.ALLOW, reason="mode=allow")
        if self._mode is PermissionMode.DENY:
            return Decision(kind=DecisionKind.DENY, reason="mode=deny")
        if self._mode is PermissionMode.READONLY:
            if danger is DangerLevel.READ:
                return Decision(kind=DecisionKind.ALLOW, reason="mode=readonly, read-only tool")
            return Decision(
                kind=DecisionKind.DENY, reason=f"mode=readonly blocks {danger} tool"
            )
        # ASK
        if danger is DangerLevel.READ:
            return Decision(kind=DecisionKind.ALLOW, reason="mode=ask, read-only tool")
        return Decision(kind=DecisionKind.ASK, reason=f"mode=ask, {danger} tool needs approval")
