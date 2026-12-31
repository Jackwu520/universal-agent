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

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from fnmatch import fnmatchcase
from typing import Any, Literal, Protocol

from pydantic import Field

from universal_agent.kernel.task import TaskOperationMode
from universal_agent.model.types import StrictModel


class DangerLevel(StrEnum):
    """按"能否改变外部世界"分级，不按工具类别分。

    READ 是幂等且无副作用的；WRITE 改文件；EXEC 跑进程；DESTRUCTIVE 不可恢复。
    分四级而不是两级，是因为"写文件"和"删库"共用一个审批档位时，用户只能全放开或全拦。
    """

    READ = "read"
    WRITE = "write"
    EXEC = "exec"
    DESTRUCTIVE = "destructive"


# 任务档位只做减法，不用 PermissionMode.ALLOW 表达“受控执行”。按 ID 写回、
# 环境修改、跨会话转发和外部工具均不隐式纳入；READ 使用参数细化后的有效等级。
_TASK_FILE_EDIT_TOOLS = frozenset({"write_file", "edit_file", "propose_patch"})
_TASK_EXECUTION_TOOLS = frozenset({"shell", "exec_argv"})


def task_operation_block_reason(
    mode: TaskOperationMode,
    tool: str,
    danger: DangerLevel,
    *,
    builtin: bool,
) -> str | None:
    """任务操作集合与既有系统策略取交集；此函数从不授予权限。"""
    try:
        mode = TaskOperationMode(mode)
    except (ValueError, TypeError):
        return "unknown task operation mode"
    if not builtin:
        return "task operation scope does not include external tools"
    if danger is DangerLevel.READ:
        return None
    if mode is not TaskOperationMode.READ_ONLY:
        if tool in _TASK_FILE_EDIT_TOOLS and danger is DangerLevel.WRITE:
            return None
        # task 是受约束委派，不是宿主进程执行；子任务必须继承同一上限和目录。
        if tool == "task" and danger is DangerLevel.EXEC:
            return None
    if (
        mode is TaskOperationMode.CONTROLLED_EXECUTION
        and tool in _TASK_EXECUTION_TOOLS
        and danger is DangerLevel.EXEC
    ):
        return None
    return f"task operation mode {mode.value} does not permit {tool} ({danger.value})"


class PermissionMode(StrEnum):
    ASK = "ask"  # 默认：只读放行，其余询问
    ALLOW = "allow"  # 全放行（产品默认档；仍可被系统配置收窄）
    READONLY = "readonly"  # 只允许只读工具
    DENY = "deny"  # 全拒（无人值守默认）


class DecisionKind(StrEnum):
    ALLOW = "allow"
    ASK = "ask"
    DENY = "deny"


# 宽严次序：数值越大越严格。调用方只允许把档位往更严的方向改，不能突破系统上限。
_PERMISSION_RANK: dict[PermissionMode, int] = {
    PermissionMode.ALLOW: 0,
    PermissionMode.ASK: 1,
    PermissionMode.READONLY: 2,
    PermissionMode.DENY: 3,
}


def narrow_permission(base: PermissionMode, requested: PermissionMode | None) -> PermissionMode:
    """统一权限收窄规则：`base` 是系统授权上限，`requested` 只能更严或相同。

    前台请求、后台宿主、恢复/重绑、子代理都走这一条，不能通过传一个更宽的档位
    把系统设置覆盖掉（`permission or settings.permission` 那种写法就是覆盖）。
    需要用户主动扩大授权时走显式的 `PermissionGrant` / 配置路径，不复用这里的普通覆盖。
    """
    if requested is None:
        return base
    return requested if _PERMISSION_RANK[requested] > _PERMISSION_RANK[base] else base


@dataclass(frozen=True, slots=True)
class PermissionGrant:
    """显式、限定工具范围的授权提升（独立于普通权限覆盖）。

    仅用于"用户在配置里明确开启、且作用范围被工具集严格限定"的后台动作（目前只有
    `UA_EXPERIENCE_EXTRACT=allow` 的候选写入）。约束：

    - 不能突破 READONLY / DENY：系统显式拒绝仍然是上限；
    - 只在注册表里的全部工具都落在 `tools` 白名单内时生效——注册表一变宽，授权自动失效；
    - 与普通 `permission=` 覆盖分开建模，调用方无法借普通覆盖悄悄提权。
    """

    mode: PermissionMode
    tools: frozenset[str]
    reason: str

    def resolve(self, base: PermissionMode, *, available_tools: Sequence[str]) -> PermissionMode:
        if base not in (PermissionMode.ALLOW, PermissionMode.ASK):
            return base
        if not available_tools or not set(available_tools) <= self.tools:
            return base
        if _PERMISSION_RANK[self.mode] < _PERMISSION_RANK[base]:
            return self.mode
        return base


class Decision(StrictModel):
    kind: DecisionKind
    reason: str
    rule: str | None = None
    # 这次授权能否在本 turn 内复用给同名工具。默认可以——用户已经说过"允许控制灯光"，
    # 就不该为第二盏灯再问一遍。高风险动作由 `Rule.remember=False` 或
    # `ToolDefinition.always_confirm=True` 单独收紧，不是写死在某处判断。
    remember: bool = True
    # 统一授权扩展字段：普通 Policy 不使用，默认空值保持既有行为。
    risk: str | None = None
    grant_id: str | None = None
    approval_id: str | None = None
    task_id: str | None = None
    must_confirm: bool = False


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
    # 强制确认：重放守卫 / `always_confirm` / 后台执行守卫触发的审批必须逐次确认，
    # 不能被审批器里的"本会话/本轮全部允许"自动批准，也不能被审批记忆复用。
    must_confirm: bool = False
    # 统一授权扩展：持久化审批 ID、风险等级、任务与授权依据。
    approval_id: str | None = None
    risk: str | None = None
    task_id: str | None = None
    grant_id: str | None = None
    # 由执行通道注入，不能从工具参数或用户填写的命令反推。
    execution_root: str | None = None
    source_member: str | None = None
    source_session_id: str | None = None
    schedule_trigger_id: str | None = Field(default=None, min_length=1)
    wait_until: datetime | None = None
    # 单调时钟仅本进程用于区分执行器超时与一般协程取消，绝不落盘。
    wait_deadline: float | None = Field(default=None, exclude=True)


class ApprovalOutcome(StrictModel):
    approved: bool
    note: str | None = None
    # 不可执行并不一定是用户拒绝。旧审批器只给布尔值时仍沿用原语义。
    blocked_by: Literal["expired", "unconfirmed", "cancelled"] | None = None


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

    async def check_async(
        self, tool: str, arguments: dict[str, Any], danger: DangerLevel
    ) -> Decision:
        """异步判定入口：统一授权服务用它读取持久化状态并原子消费限次授权。

        默认策略没有异步状态，直接转调 `check`，既有调用方行为不变。
        """
        return self.check(tool, arguments, danger)

    def peek(self, tool: str, arguments: dict[str, Any], danger: DangerLevel) -> Decision:
        """只读预判：用于同批次并行可行性判断，不得消耗次数或写审计。"""
        return self.check(tool, arguments, danger)

    def operation_block_reason(
        self, tool: str, arguments: Mapping[str, Any], danger: DangerLevel
    ) -> str | None:
        """钩子前的纯收窄检查；无正式任务的基类保持既有行为。"""
        return None

    def task_execution_block_reason(self, task_id: str | None, session_id: str) -> str | None:
        """执行前按显式 task_id 查终态（CANCELLED/ARCHIVED）。

        基类 Policy 没有任务事实源，默认放行以保持既有行为；统一授权 Policy
        覆盖本方法，返回终态任务的明确拒绝原因。签名新增，不改既有调用。
        """
        return None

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
            return Decision(kind=DecisionKind.DENY, reason=f"mode=readonly blocks {danger} tool")
        # ASK
        if danger is DangerLevel.READ:
            return Decision(kind=DecisionKind.ALLOW, reason="mode=ask, read-only tool")
        return Decision(kind=DecisionKind.ASK, reason=f"mode=ask, {danger} tool needs approval")
