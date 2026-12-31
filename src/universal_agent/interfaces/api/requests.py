"""API 请求模型（R1-09 内部拆分）：create_app 路由体的 Pydantic 请求/载荷模型集中于此，模型与路由注册解耦；字段与校验逐字搬移。"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, Field

from universal_agent.kernel.goal import (
    AcceptanceCondition,
)
from universal_agent.kernel.ids import ExternalModelName
from universal_agent.kernel.task import (
    DEFAULT_TASK_ROUNDS,
    MAX_ROUND_INCREMENT,
    PlanMode,
    PlanStep,
    TaskCategory,
    TaskOperationMode,
)

# FE 产品接口层（补齐新后端尚未覆盖的产品 API）
from universal_agent.security.contracts import (
    ApprovalDecisionScope,
    GrantScope,
    RiskLevel,
)
from universal_agent.security.permission import (
    PermissionMode,
)


class PairDeviceRequest(BaseModel):
    code: str = Field(min_length=1, max_length=128)
    device_name: str = Field(min_length=1, max_length=60, pattern=r"^[^\x00-\x1f\x7f]+$")


class CreateUnifiedTaskRequest(BaseModel):
    """用户/可信入口创建统一任务；权威验收条件只能从这里写入。"""

    task_id: str = Field(min_length=1, max_length=64)
    name: str = Field(min_length=1, max_length=240)
    objective: str = Field(min_length=1, max_length=2_000)
    description: str = Field(default="", max_length=2_000)
    category: TaskCategory = TaskCategory.IMMEDIATE
    priority: int = Field(default=50, ge=0, le=100)
    round_limit: int = Field(default=DEFAULT_TASK_ROUNDS, strict=True, ge=1, le=MAX_ROUND_INCREMENT)
    operation_mode: TaskOperationMode = TaskOperationMode.READ_ONLY
    requirements: list[str] = Field(default_factory=list, max_length=50)
    constraints: list[str] = Field(default_factory=list, max_length=50)
    deliverables: list[str] = Field(default_factory=list, max_length=50)
    conditions: list[AcceptanceCondition] = Field(default_factory=list, max_length=20)
    authorization_ref: str | None = None
    session_id: str | None = None
    # 只核对用户选中会话时看到的项目，绝不将请求中的目录作为实际工作区。
    workspace_root: str | None = Field(default=None, min_length=1, max_length=1_000)


class AmendUnifiedTaskRequest(BaseModel):
    objective: str | None = Field(default=None, max_length=2_000)
    requirements: list[str] | None = None
    constraints: list[str] | None = None
    deliverables: list[str] | None = None
    conditions: list[AcceptanceCondition] | None = None
    expected_revision: int | None = Field(default=None, ge=1)
    reason: str = ""
    # FIX-05：MODEL 提案的显式确认令牌；界面确认走 /brief-change/confirm，
    # 这里保留直连 PATCH 的等价通道（替代手工在 reason 里拼 CONFIRM:<token>）。
    confirm_token: str | None = Field(default=None, max_length=64)


class BriefChangeDecisionRequest(BaseModel):
    """CLOSE-03：用户确认/拒绝提案时携带**页面实际展示**的提案指纹。

    后端与当前存储的提案比对，不一致返回 409（提案已被替换或已处理），
    保证"用户看到 A → 确认/拒绝 A"，无论后台是否已更新为提案 B。
    """

    proposal_hash: str = Field(min_length=8, max_length=128)
    reason: str = Field(default="", max_length=500)


class UnifiedTaskControlRequest(BaseModel):
    reason: str = ""


class ExtendTaskBudgetRequest(BaseModel, extra="forbid"):
    expected_revision: int = Field(strict=True, ge=1)
    additional_rounds: int = Field(strict=True, ge=1, le=MAX_ROUND_INCREMENT)


class UnifiedTaskAutonomyRequest(BaseModel):
    enabled: bool
    direction: str | None = None
    max_rounds: int | None = Field(default=None, ge=0)


class UnifiedTaskVerifyRequest(BaseModel):
    verified: bool
    reason: str = ""
    evidence: list[str] = Field(default_factory=list)


class UnifiedTaskReverifyRequest(BaseModel):
    """B3/D1：触发后端权威重新核验（不接收前端 verified 结论）。"""

    reason: str = ""


class UnifiedTaskPlanRequest(BaseModel):
    steps: list[PlanStep]
    mode: PlanMode | None = None


class GroupParticipantInput(BaseModel):
    """群聊参与者输入：`builtin:amo` 或 `cli:<card-id>`。"""

    agent_id: str = Field(min_length=1, max_length=120)
    name: str | None = Field(default=None, max_length=80)
    role: Literal["host", "member"] = "member"
    model: ExternalModelName | None = None


class NewSession(BaseModel):
    title: str | None = None
    # 个人会话：不加载项目 AGENTS.md。聊天 UI 新建的会话默认置 True，
    # 避免默认 cwd 恰好是服务安装仓库时无端继承其项目规范；真正进入项目工作
    # （从 /workspaces 候选里明确选一个）传 personal=false + workspace_root，规则完整加载。
    personal: bool = False
    # R09：项目会话必须绑定工作区。缺省保持向后兼容（沿用当前工作区）；
    # 前端创建项目会话时必传，后端按 UA_WORKSPACES 允许列表规范化校验。
    workspace_root: str | None = Field(default=None, max_length=1_000)
    # 可选模型档案 id（models.json）；缺省/null = 跟随默认模型。
    model_id: str | None = Field(default=None, max_length=64)
    # 会话级 Git Worktree：建会话时从项目仓库 HEAD 拉独立分支与工作树，
    # 该会话的文件/Shell 都在自己的隔离目录里执行。仅项目会话可用。
    worktree: bool = False
    # 绑定外部智能体（Agent Hub M1，如 `claude-code`/`codex`）；缺省/null = 内置阿墨。
    agent_id: str | None = Field(default=None, max_length=120)
    # 群聊会话（Agent Hub M2）：kind="group" 时携带参与者与默认路由；普通会话保持默认值。
    kind: Literal["chat", "group"] = "chat"
    participants: list[GroupParticipantInput] = Field(default_factory=list, max_length=8)
    routing: Literal["mention", "host", "parallel"] = "mention"
    # 轮次预算：群聊累计可发起的参与者调用次数上限（普通会话忽略）。
    turn_budget: int | None = Field(default=None, ge=1, le=200)


class ExternalToolsToggle(BaseModel):
    enabled: bool


class RenameSession(BaseModel):
    title: str = Field(min_length=1, max_length=200)


class SessionWorkspacePatch(BaseModel):
    """会话创建后挂载/切换工作区；`path=None` 或 `detach=True` 表示取消挂载。"""

    path: str | None = Field(default=None, max_length=1_000)
    worktree: bool = False
    detach: bool = False


class AttachmentRef(BaseModel):
    """一条已上传附件的引用（前端从 `/attachments` 的响应原样带回）。

    只带标识与元数据，不带字节：后端按 id 在磁盘上重新定位，绝不信任调用方
    传来的路径——那样等于把任意路径读的能力交给前端。
    """

    attachment_id: str = Field(min_length=1, max_length=64)
    name: str | None = Field(default=None, max_length=200)
    category: str | None = Field(default=None, max_length=20)
    mime: str | None = Field(default=None, max_length=100)
    text_path: str | None = Field(default=None, max_length=500)
    workspace_path: str | None = Field(default=None, max_length=500)


class SendMessage(BaseModel):
    text: str = Field(min_length=1)
    # 随消息一起发送的附件引用（聊天窗口粘贴/上传）。默认空，纯文本输入不变。
    attachments: list[AttachmentRef] = Field(default_factory=list, max_length=20)
    # 每轮显式声明权限档位，而不是读服务端那份全局配置：同一进程里可以一个会话
    # 在只读分析、另一个在全自动重构，互不影响。非法值由 pydantic 拦成 422。
    permission: PermissionMode | None = None
    # 每轮的步数上限。默认 None = 用服务端配置（24 步）。
    # 存在的理由是**通道的耐心不一样**：终端里等 24 步无所谓，电话里没人等得住——
    # 语音实测一个"去翻源码找答案"的 turn 走了 15 步、花了 150 秒。而步数是
    # 每个 turn 的属性，不是进程的属性，所以它跟着请求走，不跟着配置走。
    max_steps: int | None = Field(default=None, ge=1, le=100)


class ConfirmCompletion(BaseModel):
    """人工确认完成请求体。

    必须精确指明被确认的目标 `goal_id` 与修订 `revision`（CAS）：会话目标变了或
    版本已推进时返回明确冲突，不修改任何状态。`note` 只用于审计说明，不改目标本身。
    """

    goal_id: str = Field(min_length=1, max_length=64)
    revision: int = Field(ge=1)
    note: str | None = Field(default=None, max_length=500)


class CreateGoalRequest(BaseModel):
    """用户/可信入口创建目标并（可选）设定权威验收条件。"""

    objective: str = Field(min_length=1, max_length=2_000)
    max_rounds: int | None = Field(default=None, ge=1, le=1_000)
    conditions: list[AcceptanceCondition] = Field(default_factory=list, max_length=20)
    source: str = Field(default="user:api", max_length=120)
    note: str | None = Field(default=None, max_length=500)


class AmendGoalRequest(BaseModel):
    """用户/可信入口修改目标定义或权威验收条件（版本更新 + 作废旧核验结论）。"""

    goal_id: str = Field(min_length=1, max_length=64)
    revision: int = Field(ge=1)
    objective: str | None = Field(default=None, max_length=2_000)
    max_rounds: int | None = Field(default=None, ge=1, le=1_000)
    conditions: list[AcceptanceCondition] | None = Field(default=None, max_length=20)
    source: str = Field(default="user:api", max_length=120)
    note: str | None = Field(default=None, max_length=500)


class ChangeForceRequest(BaseModel):
    """变更审阅写操作（回滚/全部回滚）的请求体。

    `force=true` 才允许覆盖"变更之后又被改过"的文件；默认拒绝（409 FS_STALE_VERSION）。
    """

    force: bool = False


class InboxText(BaseModel):
    """`/steer` 与 `/inject` 的请求体。

    刻意不复用 `SendMessage`：那里面有 `permission` 与 `max_steps`，而插话**不启动
    turn**，这两个字段没有意义。给了也不会生效的字段，比不给更容易误导人。
    """

    text: str = Field(min_length=1)


class HomeAction(BaseModel):
    """页面控制请求。动作名与世界层方法一一对应，不在 HTTP 层发明新动作。"""

    action: Literal["turn_on", "turn_off", "set_brightness"]
    parameters: dict[str, Any] = Field(default_factory=dict)


class ApprovalDecision(BaseModel):
    approved: bool
    note: str | None = None
    scope: ApprovalDecisionScope = ApprovalDecisionScope.ONCE
    version: int | None = None


class GrantCreate(BaseModel):
    id: str = Field(min_length=1, max_length=120)
    name: str = ""
    scope: GrantScope
    tools: tuple[str, ...] = ()
    resources: tuple[str, ...] = ()
    actions: tuple[str, ...] = ()
    max_risk: RiskLevel = RiskLevel.R2
    session_id: str | None = None
    task_id: str | None = None
    subject: str | None = None
    expires_at: datetime | None = None
    max_uses: int | None = None
    reason: str = ""


class GrantUpdate(BaseModel):
    name: str | None = None
    tools: tuple[str, ...] | None = None
    resources: tuple[str, ...] | None = None
    actions: tuple[str, ...] | None = None
    max_risk: RiskLevel | None = None
    expires_at: datetime | None = None
    max_uses: int | None = None
    subject: str | None = None
    task_id: str | None = None
    session_id: str | None = None


class DenyRuleRequest(BaseModel):
    pattern: str = Field(min_length=1, max_length=200)


class PluginClaimRequest(BaseModel):
    plugin_id: str = Field(min_length=1, max_length=120)
    claims: dict[str, Any] = Field(default_factory=dict)


class WorldToggle(BaseModel):
    """切换一组能力的开关（手机 / 家居 / 某个 MCP server / 某个 Skill）。"""

    enabled: bool


class SkillInstallRequest(BaseModel):
    """从本地技能目录或 ZIP 包导入/更新技能（路径由 Runtime 再做允许根校验）。"""

    path: str = Field(min_length=1)
    name: str | None = None
    overwrite: bool = False


class WorkspaceSwitchRequest(BaseModel):
    path: str = Field(min_length=1)


class WorkspaceHideRequest(BaseModel):
    """从工作区候选列表隐藏一个目录；只改 UI 隐藏集合，不删登记或磁盘文件。"""

    path: str = Field(min_length=1, max_length=1_000)


class WorkspaceDeleteRequest(BaseModel):
    """显式、不可逆的磁盘删除；确认路径必须与目标完整路径一致。"""

    path: str = Field(min_length=1, max_length=1_000)
    confirm_path: str = Field(min_length=1, max_length=1_000)


class WorkspaceRestoreRequest(BaseModel):
    """恢复隐藏的工作区候选；`path` 为空/省略表示全部恢复。"""

    path: str | None = Field(default=None, max_length=1_000)


class WorkspaceCreateRequest(BaseModel):
    """新建本机文件夹并登记为会话工作区；`parent` 为空时落在用户主目录。"""

    name: str = Field(min_length=1, max_length=80)
    parent: str | None = Field(default=None, max_length=1_000)


class WorkspacePickRequest(BaseModel):
    """调起系统文件夹选择框；`initial` 为初始定位目录（可空，默认系统位置）。"""

    initial: str | None = Field(default=None, max_length=1_000)


class SettingsPatch(BaseModel):
    """前端设置页可改的字段。`api_key` 留空表示不改——掩码回显不能当新值写回去。"""

    base_url: str | None = None
    api_key: str | None = None
    model: str | None = None
    provider: str | None = None
    session_header: str | None = None
    usage_schema: str | None = None
    timeout: float | None = None
    max_tokens: int | None = None
    images: bool | None = None
    # C1-C/M24：上下文窗口与输出/余量预算。None = 不改；非法值由配置校验拒绝（400）。
    context_window: int | None = None
    max_output_tokens: int | None = None
    safety_margin_tokens: int | None = None
    # 媒体读取上限（read_image / read_video）：None = 不改；正整数校验在路由层做
    # （帧数上限复用工具层的 MAX_VIDEO_FRAMES，避免请求模型反向依赖工具实现）。
    media_max_image_bytes: int | None = None
    media_max_video_bytes: int | None = None
    media_max_video_frames: int | None = None


class ModelProfileCreate(BaseModel):
    """新增一条模型档案（`models.json`）。`api_key` 可缺省（本地无鉴权网关）。"""

    name: str = Field(min_length=1, max_length=80)
    provider: str = Field(default="openai_compat", min_length=1, max_length=64)
    base_url: str = Field(min_length=1)
    model: str = Field(min_length=1)
    api_key: str | None = None
    session_header: str | None = None
    usage_schema: Literal["openai", "anthropic"] | None = None
    timeout: float | None = Field(default=None, gt=0)
    max_tokens: int | None = Field(default=None, ge=1)
    images: bool | None = None
    context_window: int | None = Field(default=None, ge=0)
    max_output_tokens: int | None = Field(default=None, ge=0)
    safety_margin_tokens: int | None = Field(default=None, ge=0)
    reasoning_effort: str | None = None
    reasoning_in_output: bool | None = None
    temperature: float | None = None


class ModelProfilePatch(BaseModel):
    """修改模型档案：只改显式出现的字段；`api_key` 留空/None = 不改密钥。"""

    name: str | None = Field(default=None, min_length=1, max_length=80)
    provider: str | None = Field(default=None, min_length=1, max_length=64)
    base_url: str | None = Field(default=None, min_length=1)
    model: str | None = Field(default=None, min_length=1)
    api_key: str | None = None
    session_header: str | None = None
    usage_schema: Literal["openai", "anthropic"] | None = None
    timeout: float | None = Field(default=None, gt=0)
    max_tokens: int | None = Field(default=None, ge=1)
    images: bool | None = None
    context_window: int | None = Field(default=None, ge=0)
    max_output_tokens: int | None = Field(default=None, ge=0)
    safety_margin_tokens: int | None = Field(default=None, ge=0)
    reasoning_effort: str | None = None
    reasoning_in_output: bool | None = None
    temperature: float | None = None


class ModelPreferences(BaseModel):
    """默认模型与辅助任务模型选择。省略 = 不改；`aux_id=null` = 辅助任务跟随默认。"""

    default_id: str | None = None
    aux_id: str | None = None


class SessionModelPatch(BaseModel):
    """会话级模型切换：`model_id=null` 回到跟随默认模型。"""

    model_id: str | None = None


class SessionAgentPatch(BaseModel):
    """会话级外部智能体绑定（Agent Hub M1）：`agent_id=null` 回到内置阿墨。"""

    agent_id: str | None = Field(default=None, max_length=120)


class GroupDispatchRequest(BaseModel):
    """群聊派发：把一句话按路由发给一个或多个参与者（默认只读）。"""

    prompt: str = Field(min_length=1, max_length=20_000)
    targets: list[str] = Field(default_factory=list, max_length=16)
    mode: Literal["readonly", "write"] | None = None
    routing: Literal["mention", "host", "parallel"] | None = None


class GroupPauseRequest(BaseModel):
    """全体暂停/恢复群聊：暂停后不再发起新调用，在途调用被中断。"""

    paused: bool = True


class GroupTaskClaimRequest(BaseModel):
    """领取写任务：分配独立 Git worktree 与写令牌。"""

    participant: str = Field(min_length=1, max_length=120)
    title: str = Field(default="", max_length=200)


class GroupTaskSubmitRequest(BaseModel):
    """提交写任务：冻结 worktree 改动并生成待审 diff。"""

    summary: str = Field(default="", max_length=2_000)


class GroupTaskDecisionRequest(BaseModel):
    """合并/拒绝写任务时的用户备注；合并冲突策略 abort=拒绝（默认）/ overwrite=覆盖。"""

    note: str | None = Field(default=None, max_length=500)
    conflict_policy: Literal["abort", "overwrite"] | None = None


class GroupTaskCleanupRequest(BaseModel):
    """清扫已终结写任务 worktree 的范围（缺省清扫本会话全部已终结任务）。"""

    task_id: str | None = Field(default=None, max_length=48)


class OrchestrationTaskCreateRequest(BaseModel):
    """新建编排任务（P0 任务层）：工作说明 + 可选依赖/标题/显式 id + 自动派发归属。"""

    spec: str = Field(min_length=1, max_length=8_000)
    title: str | None = Field(default=None, max_length=200)
    task_id: str | None = Field(default=None, max_length=48)
    deps: list[str] = Field(default_factory=list, max_length=32)
    parent_id: str | None = Field(default=None, max_length=48)
    assignee: str | None = Field(default=None, max_length=120)


class OrchestrationTaskDispatchRequest(BaseModel):
    """把 ready 任务派发给指定参与者（只读回合；默认用任务 worktree/spec）。"""

    participant: str = Field(min_length=1, max_length=120)
    prompt: str | None = Field(default=None, max_length=20_000)


class OrchestrationTaskGateRequest(BaseModel):
    """给 pending/ready 任务加决策门禁：任务转 blocked，等第一次决议。"""

    question: str = Field(min_length=1, max_length=2_000)
    options: list[str] = Field(default_factory=list, max_length=16)


class OrchestrationGateResolveRequest(BaseModel):
    """决议门禁：第一次决议生效，重复同答案幂等，不同答案冲突。"""

    resolution: str = Field(min_length=1, max_length=2_000)


class OrchestrationMessageSendRequest(BaseModel):
    """写一条编排邮件（收件箱事实）：落库 + 地址解析；回复提问时联动答复唤醒。"""

    subject: str = Field(min_length=1, max_length=200)
    body: str = Field(default="", max_length=4_000)
    to: str = Field(default="", max_length=120)
    type: Literal[
        "status",
        "dispatch",
        "worker_done",
        "escalation",
        "question",
        "decision_gate",
        "heartbeat",
    ] = "status"
    sender: str = Field(default="user", max_length=60)
    reply_to: str | None = Field(default=None, max_length=48)


class OrchestrationMessageAckRequest(BaseModel):
    """把一条编排邮件标为某读者已读并确认（默认协调者）。"""

    reader: str = Field(default="user", min_length=1, max_length=60)
    ack: bool = True


class OrchestrationWorkerMessageRequest(BaseModel):
    """worker 经本机 HTTP 通道给协调者/群聊发消息（按派发身份发言）。"""

    subject: str = Field(min_length=1, max_length=200)
    body: str = Field(default="", max_length=4_000)
    to: str = Field(default="", max_length=120)
    type: Literal["status", "escalation", "question"] = "status"
    reply_to: str | None = Field(default=None, max_length=48)


class OrchestrationWorkerAckRequest(BaseModel):
    """worker 确认收到某条邮件（按派发身份）。"""

    dispatch_id: str = Field(min_length=1, max_length=48)


class OrchestrationReportRequest(BaseModel):
    """worker 经本机 HTTP 通道上报的收尾块（与答复末尾的收尾块语义等价）。"""

    outcome: str = Field(min_length=1, max_length=32)
    summary: str = Field(default="", max_length=4_000)
    files: list[str] = Field(default_factory=list, max_length=64)


class OrchestrationWorkerAskRequest(BaseModel):
    """worker 经本机 HTTP 通道中途提问（与答复末尾的提问块语义等价）。"""

    question: str = Field(min_length=1, max_length=2_000)
    options: list[str] = Field(default_factory=list, max_length=16)
    asked_by: str | None = Field(default=None, max_length=60)


class OrchestrationQuestionAnswerRequest(BaseModel):
    """答复 worker 中途提问：第一次答复生效，重复同答案幂等，不同答案 409。"""

    answer: str = Field(min_length=1, max_length=4_000)
    answered_by: str | None = Field(default=None, max_length=60)


class HeartbeatTaskCreate(BaseModel):
    """创建长期关注任务（用户控制面）。"""

    title: str = Field(min_length=1, max_length=120)
    objective: str = Field(min_length=1, max_length=2_000)
    exploration_directions: list[str] = Field(default_factory=list)
    authorization_ref: str | None = None
    scope: str | None = None
    schedule_mode: str | None = None
    interval_seconds: float | None = None
    next_check_at: str | None = None
    resource_policy: str | None = None
    priority: str = "normal"
    budget: dict[str, Any] | None = None
    notification: dict[str, Any] | None = None


class HeartbeatTaskPatch(BaseModel):
    """修改任务配置/调度时间：仅显式出现的字段生效（`model_fields_set`）。"""

    title: str | None = None
    objective: str | None = None
    exploration_directions: list[str] | None = None
    authorization_ref: str | None = None
    schedule_mode: str | None = None
    interval_seconds: float | None = None
    next_check_at: str | None = None
    resource_policy: str | None = None
    priority: str | None = None
    budget: dict[str, Any] | None = None
    notification: dict[str, Any] | None = None
    agent_schedule_allowed: bool | None = None
    schedule_owner: str | None = None
    reason: str | None = None


class HeartbeatAction(BaseModel):
    reason: str | None = None


class HeartbeatAutonomy(BaseModel):
    enabled: bool
    reason: str | None = None


class QuestionAnswerRequest(BaseModel):
    """`ask_user` 待答问题的回答（按问题顺序每题一个答案；长度与题数一致）。"""

    answers: list[str] = Field(default_factory=list)


class HeartbeatModeParseError(ValueError):
    """调度模式/策略/归属字面量非法。"""


class LocalPluginSource(BaseModel):
    path: str = Field(min_length=1, max_length=4096)


class LocalPluginInstall(LocalPluginSource):
    trusted: bool = False


class LocalPluginCall(BaseModel):
    tool: str = Field(min_length=1, max_length=100)
    arguments: dict[str, Any] = Field(default_factory=dict)
