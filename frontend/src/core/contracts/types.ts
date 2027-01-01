/**
 * 后端契约的 TypeScript 镜像。
 *
 * 手写而不是从 OpenAPI 生成：后端只有 12 个端点，模型也不复杂；生成器会引入
 * 一条"改后端 → 重新生成"的构建链，而这条链一旦忘记跑，类型就是假的。真出现
 * 漂移，让浏览器在字段缺失处炸掉比拿到一堆 `any` 更容易定位。
 */

export type JsonValue =
  | string
  | number
  | boolean
  | null
  | JsonValue[]
  | { [key: string]: JsonValue }

export interface LoginDevice {
  id: string
  name: string
  issued_at: string
  expires_at: string
  revoked_at: string | null
}

export interface OwnerSession {
  owner_id: string
  device: LoginDevice
  /** 逐请求由服务端派生；缺键时不展示本机设备管理。 */
  capabilities?: { device_management?: boolean }
}

export interface Usage {
  input_tokens: number
  output_tokens: number
  cache_read_tokens: number
  cache_write_tokens: number
}

export interface TextBlock {
  type: 'text'
  text: string
}

export interface ReasoningBlock {
  type: 'reasoning'
  text: string
}

export interface ToolCallBlock {
  type: 'tool_call'
  id: string
  name: string
  arguments: Record<string, JsonValue>
  arguments_error?: string | null
}

export interface ImageBlock {
  type: 'image'
  media_type: string
  data_base64?: string | null
  url?: string | null
}

/** 只给 UI 的内联图表：markup 由服务端生成并校验，前端仍需二次净化。 */
export interface WidgetBlock {
  type: 'widget'
  format: 'svg' | 'html'
  title: string
  markup: string
}

export type ContentBlock = TextBlock | ReasoningBlock | ToolCallBlock | ImageBlock | WidgetBlock

export interface Message {
  role: string
  content: ContentBlock[]
  /** 只有 tool 结果消息带：它属于哪一次调用。 */
  tool_call_id?: string
  is_error?: boolean
  /** A01：user 消息才有的程序说明（随附件自动生成），独立于 content；聊天渲染不读它。 */
  program_note?: string
}

export interface SessionMeta {
  session_id: string
  title: string | null
  created: string
  cwd: string | null
  parent_session: string | null
  /** 群聊参与者的只读输出子会话：不能续聊，也不该出现在普通会话列表里。 */
  readonly?: boolean
  personal?: boolean
  format_version: number
  /** 会话绑定的模型档案 id（models.json）；null/缺省 = 跟随默认模型。 */
  model_id?: string | null
  /** 会话绑定的外部智能体 id（Agent Hub）；null/缺省 = 内置阿墨。 */
  agent_id?: string | null
  /** 会话类型：chat = 普通会话（含外部单聊）；group = 多智能体群聊（M2）。 */
  kind?: 'chat' | 'group' | string
  /** 群聊参与者（kind=group 时有）。 */
  participants?: GroupParticipant[]
  /** 群聊路由方式（kind=group 时有）。 */
  routing?: GroupRouting | string
  /** 群聊轮次预算（kind=group 时有）。 */
  turn_budget?: number | null
}

/** 落盘事件的信封：seq 连续、type 是闭集、data 是载荷。 */
export interface SessionEvent {
  seq: number
  ts: string
  type: string
  data: Record<string, JsonValue>
}

export interface Metrics {
  turns_started: number
  turns_completed: number
  turns_aborted: number
  turns_failed: number
  steps: number
  assistant_messages: number
  tool_calls: number
  tool_errors: number
  approvals_asked: number
  approvals_denied: number
  retries: number
  usage: Usage
}

/**
 * 后端 `assess_task` 给出的任务相位投影（`GET /sessions/{id}` 的 `task` 字段）。
 *
 * 注意：`complete` 只代表「核验通过」；仅有完成声明是 `unverified`。
 * 前端只做展示映射，绝不自己推断任务是否完成。
 */
export type BackendTaskStatus =
  | 'no_goal'
  | 'active'
  | 'paused'
  | 'blocked'
  | 'complete'
  | 'unverified'
  | 'exhausted'
  | 'needs_repair'

/** 后端给出的可执行操作提示（与 `/tasks` 列表项、`/tasks/{id}` 的 actions 同名同义）。 */
export interface TaskActions {
  pause: boolean
  resume: boolean
  extend_rounds?: boolean
  clear: boolean
  cancel_turn: boolean
  cancel_driver: boolean
  confirm: boolean
  reverify: boolean
  /** 按 task_id 操作的统一任务动作（旧后端/legacy 投影可能缺字段）。 */
  cancel?: boolean
  archive?: boolean
  amend?: boolean
  verify?: boolean
}

export interface TaskProjection {
  status: BackendTaskStatus
  drivable: boolean
  reason: string | null
  completion_verified: boolean | null
  /** FE-04 产品接口层追加字段（旧后端没有，读取时一律可选）。 */
  goal_id?: string | null
  phase?: GoalPhase | null
  revision?: number | null
  round_no?: number | null
  max_rounds?: number | null
  verification_state?: VerificationState | null
  verification_source?: string | null
  verification_reason?: string | null
  evidence?: string[]
  blocker?: string | null
  actions?: TaskActions
}

export interface SessionDetail {
  meta: SessionMeta
  events: SessionEvent[]
  metrics: Metrics
  /** 当前计划（最后一条 `todo/update` 的快照）。旧会话没有该字段时为 undefined。 */
  todos?: Todo[]
  /** 当前目标（最后一条 `goal/change` 的快照）。没有目标时为 null。 */
  goal?: Goal | null
  /** 任务相位投影：区分 complete（核验通过）与 unverified（仅有完成声明）。 */
  task?: TaskProjection
  /** FE-04：任务恢复诊断（中断原因、未定论工具调用、可恢复动作）。 */
  recovery?: RecoveryView | null
  /**
   * FE-04：待审批请求。旧声明/旧 mock 是计数（number）；当前后端直接给出完整条目
   * 数组（群聊会话会聚合各参与者输出子会话的请求，条目带 `output_session`）。
   */
  pending_approvals?: number | ApprovalRequest[]
  /** 群聊状态投影（仅 kind=group 的会话有）。 */
  group?: GroupState | null
  /** P1-B：`ask_user` 当前待答的结构化问题（与 `pending_approvals` 分表）。 */
  pending_questions?: PendingQuestion[]
}

/** `GET /sessions/{id}/status`：这个会话现在在忙吗，inbox 里压着几条。 */
export interface SessionStatus {
  resident: boolean
  status: 'idle' | 'running' | string
  pending_next_turn: number
  pending_next_step: number
}

export interface InboxReceipt {
  id: string
  kind: string
  pending_next_step: number
}

export interface ConfirmCompletionResult {
  goal: Goal | null
  confirmed: boolean
  audit: {
    goal_id: string
    confirmed_revision: number
    result_revision: number
    confirmation_source: string
    confirmed_at: string
    note: string
  }
}

/**
 * 目标的四种相位。
 *
 * 和 todo 的三种状态不重复：todo 说"这一步做完了吗"，phase 说"整件事还成不成立"。
 * `blocked` 是外部条件卡住（等授权、等数据），不是失败，所以不能并进 paused。
 */
export type GoalPhase = 'active' | 'paused' | 'blocked' | 'complete'

export type VerificationState = 'declared' | 'verified' | 'unverified'

export interface GoalVerification {
  state: VerificationState
  reason: string
  checked_at: string
  evidence: string[]
  /** program = 程序自动核验；manual = 用户人工确认（可审计）。 */
  source: 'program' | 'manual' | string
  confirmed_goal_id?: string | null
  confirmed_revision?: number | null
}

export interface AcceptanceCondition {
  kind: 'file_exists' | 'file_equals' | 'file_contains' | 'command_exit_zero'
  path: string
  value?: string | null
  /** 仅 command_exit_zero：要执行的命令（退出码必须为 0；只能由用户入口设定）。 */
  command?: string | null
  /** 仅 command_exit_zero：超时秒数（1–600，空/缺省按 120 秒）。 */
  timeout_s?: number | null
}

export interface GoalAcceptance {
  conditions: AcceptanceCondition[]
  source: string
  version: number
  note?: string | null
  created_at?: string
  updated_at?: string
}

export interface Goal {
  id: string
  objective: string
  phase: GoalPhase
  /** CAS 修订号：后端改目标要带它，前端只读，但出问题时它是唯一的定位线索。 */
  revision: number
  rounds_started: number
  max_rounds: number
  blocker: string | null
  /** 完成声明的核验结论；旧会话没有该字段 → 按未核验处理。 */
  verification?: GoalVerification | null
  /** 权威验收条件（用户/可信入口提供）。 */
  acceptance?: GoalAcceptance | null
  created_by?: 'user' | 'model' | string
  created_at: string
  updated_at: string
}

export type TodoStatus = 'pending' | 'in_progress' | 'completed'

export interface Todo {
  content: string
  status: TodoStatus
}

export interface ToolInfo {
  name: string
  danger: string
  description: string
  source: string
}

/**
 * 一组可以整体开关的工具（手机 / 家居 / 某个 MCP server）。
 *
 * `tool_count` 是这组**有多少个**，不是"关掉能省多少 token"——那需要看 schema
 * 大小，服务端没有算，前端也就不假装知道。
 */
export interface WorldInfo {
  name: string
  label: string
  detail: string
  enabled: boolean
  /** false = 缺配置装不起来，开关置灰。`detail` 里写着原因。 */
  available: boolean
  tool_count: number
}

export interface SkillInfo {
  name: string
  description: string
  when: string[]
  tools: string[]
  path: string | null
  /** 启停状态由后端扩展视图给出；缺失时按启用处理（兼容旧 fixture）。 */
  enabled?: boolean
}

/** `GET /skills/errors`：加载失败被跳过的技能文件（不致命，但必须让人看见）。 */
export interface SkillError {
  path: string
  message: string
}

/** `GET /extensions`：技能与 MCP 的统一扩展状态（六态语义，启停彼此独立）。 */
export interface ExtensionEntry {
  name: string
  kind: string
  enabled?: boolean
  state?: string
  state_label?: string
  description?: string
  version?: string | null
  when?: string[]
  tools?: string[]
  world?: string
  detail?: string
  config_error?: string | null
  last_error?: string | null
  missing_dependencies?: string[]
}

export interface ExtensionsStatus {
  external_tools_enabled?: boolean
  admin_gate?: boolean
  state_labels?: Record<string, string>
  skills?: ExtensionEntry[]
  mcp_servers?: ExtensionEntry[]
}

export interface TreeEntry {
  name: string
  path: string
  isDir: boolean
  size: number | null
}

export interface TreeResponse {
  path: string
  entries: TreeEntry[]
}

export type FilePreview =
  | { kind: 'text'; content: string; size: number; truncated: boolean; lines: number; mime: string | null }
  | { kind: 'image'; mime: string; dataUrl: string; size: number }
  | { kind: 'binary'; size: number; mime: string | null }
  | { kind: 'too-large'; size: number; mime: string | null }

/** delete_path 审批卡的单条影响面（可选字段，旧审批请求没有这些键）。 */
export interface DeleteImpactEntry {
  relPath: string
  impact: {
    isDir: boolean
    entries: number
    truncated: boolean
    size: number
  }
  outOfWorkspace?: boolean
  riskyPath?: boolean
  dirty?: boolean
  verdict?: string
  reasons?: string[]
}

/** delete_path 审批卡的影响面汇总。 */
export interface DeleteImpactSummary {
  entriesCount: number
  totalEntries: number
  totalSize: number
  anyTruncated: boolean
  risky?: boolean
  permanent?: boolean
  reasons?: string[]
}

export interface ApprovalRequest {
  tool_call_id: string
  tool: string
  danger: string
  reason: string
  arguments: Record<string, JsonValue>
  /** FE-04 审批元信息：后端 `GET /sessions/{id}/approvals` 现在直接返回完整字段。 */
  approval_id?: string
  session_id?: string
  /**
   * 必须逐次人工确认（重放守卫 / always_confirm / 后台执行守卫）。
   *
   * FE-04 起后端直接返回；字段缺失/未知时前端按保守策略处理：
   * 不自动批准、不扩大授权（不显示「本会话全部允许」）、仅本次明确审批。
   */
  must_confirm?: boolean
  /** 只有后端明确允许记忆授权时才为 true；未知视为不允许。 */
  rememberable?: boolean
  rememberable_known?: boolean
  requested_at?: string | null
  timeout_at?: string | null
  /** 删除审批卡可选字段：逐条清单 + 影响面汇总 + permanent 标记（无「记住」）。 */
  delete_entries?: DeleteImpactEntry[]
  delete_impact?: DeleteImpactSummary
  delete_permanent?: boolean
  delete_risky?: boolean
  /** 与执行通道同源的卡面措辞 / 通道标记（可选，旧后端缺失时前端自行推导）。 */
  delete_channel?: string
  delete_wording?: string | null
  /** 命中 shell 删除命令时的守则提示：改用 delete_path。 */
  delete_hint?: string | null
  /** 后端授权管理与审计字段（`GET /sessions/{id}/approvals` 附带）。 */
  id?: string
  risk?: string | null
  task_id?: string | null
  /** 群聊聚合审批：这条待审批出自哪位参与者的输出子会话（统一审批卡据此标注来源）。 */
  output_session?: string | null
  /** 现代记录按 id + version 决定。仅普通记录保留 approval_id 旧工具调用号别名。 */
  version?: number
  status?: ApprovalStatus
  server_now?: string
  resolved_at?: string | null
  source_member?: string | null
  schedule_trigger_id?: string | null
  execution_root?: string | null
  /** 由接收端以请求发起时间和服务端剩余时间换算，非服务端权限依据。 */
  localDeadline?: number
}

export type ApprovalStatus = 'pending' | 'approved' | 'rejected' | 'expired' | 'cancelled' | 'consumed'

export interface ApprovalRecordView extends ApprovalRequest {
  id: string
  version: number
  status: ApprovalStatus
  session_id: string
  server_now: string
}

/** `ask_user` 问题的一个可选项（label 必填；description 为补充说明）。 */
export interface PendingQuestionOption {
  label: string
  description?: string
}

/** `ask_user` 的一个问题：有 options 时点选（可多选），无 options 时自由文本。 */
export interface PendingQuestionItem {
  question: string
  header?: string
  options?: PendingQuestionOption[]
  multi_select?: boolean
}

/** `GET /sessions/{id}/questions` 的待答问题（进程内等待表；不持久化）。 */
export interface PendingQuestion {
  session_id: string
  question_id: string
  tool_call_id?: string
  questions: PendingQuestionItem[]
  created_at?: string
  timeout_at?: string
}

/** 工具附图引用（`ToolOutcome.images` 单项）：后端只存路径，前端按需拉 data URL。 */
export interface ToolImagePayload {
  path: string
  media_type: string
  caption?: string | null
}

export interface ToolOutcome {
  content: string
  is_error: boolean
  code: string | null
  value: JsonValue
  images?: ToolImagePayload[]
  widgets?: WidgetBlock[]
}

// —— 流式 chunk（与 llm/types.py 的 7 种一一对应） ——

export type StreamChunk =
  | { type: 'block-start'; index: number; kind: 'text' | 'reasoning' | 'tool_call' }
  | { type: 'text-delta'; text: string }
  | { type: 'reasoning-delta'; text: string }
  | { type: 'tool-call-delta'; index: number; id?: string; name?: string; arguments_delta?: string }
  | { type: 'block-end'; index: number }
  | { type: 'usage'; usage: Usage }
  | { type: 'finish'; reason: string; error?: { code: string; message: string } | null }

/** SSE 帧：`{ type: "agent/chunk", data: {...} }`；`id` 来自 `id:` 行（事件 seq，用于断线续传）。 */
export interface StreamFrame<T = unknown> {
  id?: string
  type: string
  data: T
}

/** 模型请求追踪：列表只给摘要，完整快照按 request_id 单独取。 */
export interface LlmTraceStatus {
  enabled: boolean
  path: string
  records: number
  max_records: number
  max_bytes: number
  retention_days: number
  last_request_at: string | null
  categories: Array<{ key: string; label: string }>
}

export interface LlmTraceSummary {
  request_id: string
  session_id: string | null
  turn_id: number | null
  step_id: number | null
  task_id: string | null
  agent_role: string
  parent_session_id: string | null
  model: string
  provider: string
  status: string
  attempt: number
  retry_group: string | null
  duration_ms: number | null
  first_token_ms: number | null
  estimated_input_tokens: number
  input_tokens: number
  output_tokens: number
  cache_read_tokens: number
  tool_calls: number
  tool_names: string[]
  error: { code: string; message: string } | null
  started_at: string
}

export interface LlmTraceContextRow {
  category: string
  label: string
  chars: number
  tokens_estimate: number
  sources: string[]
  estimated: boolean
}

export interface LlmTraceSystemSection {
  key: string
  title?: string
  offset: number
  chars: number
}

export interface LlmTraceDetail extends LlmTraceSummary {
  source: string
  request_config: Record<string, unknown>
  request: Record<string, unknown>
  /** system 提示词的来源分节（key / 标题 / 在 system 正文里的偏移与字数）。 */
  system_sections?: LlmTraceSystemSection[]
  context: LlmTraceContextRow[]
  response: {
    text: string
    reasoning: string
    tool_calls: Array<Record<string, unknown>>
    finish_reason: string | null
  }
  tokens: {
    estimated_input: number
    estimated: boolean
    provider: Record<string, number>
  }
  notes: string[]
}

// F02：请求 × 会话日志的上下文事件（压缩 / 裁剪 / 单条结果治理），只读 join。
export interface LlmContextEvent {
  seq: number
  ts: string
  kind: 'compaction' | 'context_trimmed' | 'result_governance'
  before_request: boolean
  summary: Record<string, unknown>
}

export interface LlmContextEvents {
  request_id: string
  session_id: string | null
  turn_id: number | null
  step_id: number | null
  image_bytes_total: number
  image_count: number
  session_log_error: string | null
  events: LlmContextEvent[]
}

export interface LlmTraceDiff {
  before: LlmTraceSummary
  after: LlmTraceSummary
  categories: Array<{
    category: string
    label: string
    chars_before: number
    chars_after: number
    tokens_before: number
    tokens_after: number
  }>
  messages: { before: number; after: number }
  tools_added: string[]
  tools_removed: string[]
  note: string
}

/**
 * 权限档位。界面上只给三档——四档里 `deny` 是无人值守的兜底默认，
 * 一个人坐在屏幕前不需要"什么都不许做"这个按钮。
 */
export type PermissionMode = 'readonly' | 'ask' | 'allow'

export interface TurnStartedPayload {
  turn: number
  permission?: PermissionMode
}

export interface StepStartedPayload {
  turn: number
  step: number
}

export interface ChunkPayload {
  turn: number
  step: number
  chunk: StreamChunk
}

export interface ToolStartedPayload {
  turn: number
  step: number
  tool_call_id: string
  name: string
  arguments: Record<string, JsonValue>
}

/** 权限判定。后端发的是完整对象（kind/reason/rule/remember），不是字符串。 */
export interface ToolDecision {
  kind: string
  reason: string
  rule?: string | null
  remember?: boolean
}

export interface ToolFinishedPayload {
  turn: number
  step: number
  tool_call_id: string
  name: string
  outcome: ToolOutcome
  decision: ToolDecision
  duration_ms: number
}

/** 压缩完成的广播。事实存在 `compaction` 事件里，这里只够显示一行注记。 */
export interface CompactedPayload {
  turn: number
  units: number
  before_chars: number
  after_chars: number
}

/**
 * 运行时检测到的漂移。
 *
 * `code` 是 `repeat_failure` 或 `todo_stall`——同一段文案以后要改样式或加链接时，
 * 靠匹配中文是在自找麻烦。
 */
export interface DriftPayload {
  turn: number
  step: number
  code: 'repeat_failure' | 'todo_stall' | string
  text: string
}

/** 命令（或别的非对话来源）产出的一句话。只用于展示，不进对话历史。 */
export interface NoticePayload {
  text: string
  source?: string
  task_id?: string | null
  /** 发起该提醒的会话 id（工具创建时有）；仅用于关联展示，前端不据此调度。 */
  session_id?: string | null
  /** 提醒类通知（ReminderNotice）的附加字段：只给展示用，前端不据此调度。 */
  reminder_id?: string
  fire_count?: number
  scheduled_for?: string | null
  fired_at?: string | null
  next_due_at?: string | null
}

export interface TurnFinishedPayload {
  turn: number
  reason: string
  steps: number
  text: string
  usage: Usage
  error: Record<string, JsonValue> | null
  cancel_cause: string | null
  interrupted: boolean
  /** 非 completed 结束时 text 为半成品，不应被当作完整答案。 */
  partial?: boolean
}


export interface WorkspaceOption {
  path: string
  name: string
  current: boolean
  exists: boolean
}

export interface WorkspacesView {
  current: string
  options: WorkspaceOption[]
  /** 已从候选列表隐藏的目录，供「恢复已隐藏 N 项」入口使用。 */
  hidden: WorkspaceOption[]
}

/** 会话级 Git Worktree 摘要（GET /worktrees）。 */
export interface WorktreeInfo {
  session_id: string
  snapshot_id: string
  label: string
  path: string
  source_workspace: string
  status: string
  created_at: string
  current: boolean
  mode?: string
  branch?: string
  base_commit?: string
}

/** 桌面版自动更新状态（GitHub Releases 的 latest.json）。 */
export interface UpdateStatusView {
  current: string
  latest: string | null
  available: boolean
  notes: string
  size: number | null
  checked_at: number
  error: string | null
  source: string
}

/**
 * token 保护的全局判定 + 最近一个顶层 Agent 的观测快照（后端 `token_guard_view`）。
 *
 * 前端只展示，不计算：`enabled=false` 时 reason 说明为什么没有启用
 * （例如 `context window unknown`），budget 相关字段为 null。
 */
export interface TokenGuardView {
  enabled: boolean
  reason: string
  context_window: number | null
  source: string
  effective_input_budget: number | null
  output_reserve: number | null
  last_estimated_input: number | null
  last_prompt_tokens: number | null
  context_pressure: number | null
}

export interface SettingsView {
  base_url: string
  api_key_masked: string
  api_key_set: boolean
  api_key_len: number
  model: string
  provider: string
  session_header: string
  usage_schema: string
  timeout: number
  max_tokens: number
  images: boolean
  /** read_image / read_video 的上限与默认抽帧数（设置页展示与修改）。 */
  media_max_image_bytes: number
  media_max_video_bytes: number
  media_max_video_frames: number
  config_path: string
  token_guard?: TokenGuardView | null
  /** FE-04 SETTINGS-BUDGET-RAW-01：后端原始 LLM 预算视图。 */
  llm_budget?: LlmBudget | null
}

export interface SettingsPatch {
  base_url?: string
  api_key?: string
  model?: string
  provider?: string
  session_header?: string
  usage_schema?: string
  timeout?: number
  max_tokens?: number
  images?: boolean
  /** 模型上下文窗口（0 = 未声明，跳过发前估算）。 */
  context_window?: number
  /** 输出预留（0 = 沿用 max_tokens）。 */
  max_output_tokens?: number
  /** 安全余量（0 = 自动 5%）。 */
  safety_margin_tokens?: number
  /** 媒体读取上限（字节 / 帧数）；缺省 = 不改。 */
  media_max_image_bytes?: number
  media_max_video_bytes?: number
  media_max_video_frames?: number
}

/** 一条模型档案（`GET /models` 的单项投影；密钥只回掩码，不回完整 key）。 */
export interface ModelProfileView {
  id: string
  name: string
  provider: string
  base_url: string
  model: string
  api_key_masked: string
  api_key_set: boolean
  api_key_len: number
  session_header: string
  usage_schema: string
  timeout: number
  max_tokens: number
  images: boolean
  context_window: number
  max_output_tokens: number
  safety_margin_tokens: number
  reasoning_effort: string
  reasoning_in_output: boolean | null
  temperature: number | null
  is_default: boolean
  is_aux: boolean
}

/** `GET /models`：全部模型档案 + 默认模型 / 辅助任务模型选择 + 存储路径。 */
export interface ModelsView {
  version: number
  default_id: string | null
  aux_id: string | null
  models: ModelProfileView[]
  path?: string
}

/** 新增 / 修改模型档案的提交体；编辑时 `api_key` 留空 = 不改密钥。 */
export interface ModelProfileInput {
  name: string
  provider?: string
  base_url: string
  model: string
  api_key?: string
  session_header?: string
  usage_schema?: 'openai' | 'anthropic'
  timeout?: number
  max_tokens?: number
  images?: boolean
  context_window?: number
  max_output_tokens?: number
  safety_margin_tokens?: number
  reasoning_effort?: string
  reasoning_in_output?: boolean | null
  temperature?: number | null
}

export type ModelProfilePatch = Partial<ModelProfileInput>

/** 测试连接结果（后端最小补全探测；失败信息已抹掉密钥）。 */
export interface ModelTestResult {
  ok: boolean
  latency_ms: number
  model: string
  reply?: string
  error?: string
}

/**
 * 用户侧创建目标（`POST /sessions/{id}/goal`，仅本机回环）。
 *
 * 验收条件是**权威**的：模型不能改原文、不能改条件，只有这里（用户入口）能写。
 */
export interface GoalCreateInput {
  objective: string
  max_rounds?: number | null
  conditions?: AcceptanceCondition[]
  note?: string | null
}

/** 修订目标（CAS）：必须带后端当前 goal_id + revision，冲突返回 409。 */
export interface GoalAmendInput {
  goal_id: string
  revision: number
  objective?: string
  max_rounds?: number
  conditions?: AcceptanceCondition[]
  note?: string | null
}

export interface GoalMutationResult {
  goal: Goal
}

export interface QuotaWindow {
  name: string
  status: string
  used_percent: number
  resets_at: string | null
}

export interface UsageView {
  remote: {
    available: boolean
    reason: string
    windows: QuotaWindow[]
    stale?: boolean
    error?: string
    read_at?: string
  }
  local: {
    input_tokens: number
    output_tokens: number
    cache_read_tokens: number
    cache_write_tokens: number
    total_tokens: number
    sessions: number
    turns: number
  }
  read_at: string
}

// ————————————————— FE-04 产品接口层契约 —————————————————

/** 后端原始 LLM 预算视图（SETTINGS-BUDGET-RAW-01）。 */
export interface LlmBudget {
  context_window: number | null
  max_output_tokens: number | null
  safety_margin_tokens: number | null
  source: string
  enabled: boolean | null
  reason: string | null
  effective_input_budget: number | null
  output_reserve: number | null
}

export interface RecoveryNote {
  code: string
  tool: string
  arguments: JsonValue
}

/** 任务恢复诊断（`GET /sessions/{id}/recovery` 与 `GET /sessions/{id}` 的 recovery）。 */
export interface RecoveryView {
  pending_turn: number | null
  needs_repair: boolean
  notes: RecoveryNote[]
  tool_outcome_unknown: number
  tool_not_started: number
  can_resume: boolean
  can_reverify: boolean
  message: string
}

/** `GET /tasks` 聚合列表项 / `GET /tasks/{session_id}`。 */
export interface TaskAggregateItem {
  session_id: string
  title: string | null
  cwd: string | null
  parent_session: string | null
  created_at: string
  updated_at: string
  goal_id: string | null
  objective: string | null
  phase: GoalPhase | null
  /** 正式任务未对应旧 Goal 相位时，聚合接口历来允许 unknown，不是新增 Goal 状态。 */
  task_status: BackendTaskStatus | 'unknown'
  drivable: boolean
  reason: string | null
  round_no: number | null
  max_rounds: number | null
  rounds_started: number
  revision: number | null
  blocker: string | null
  completion_verified: boolean | null
  verification_state: VerificationState | null
  verification_source: string | null
  verification_reason: string | null
  pending_approvals: number
  running: boolean
  driver_inflight: boolean
  open_turn: number | null
  actions: TaskActions
  recovery?: RecoveryView
  // 子代理扩展字段（`GET /sessions/{id}/subagents`）
  summary?: string
  tool_calls?: number
  started_at?: string | null
  ended_at?: string | null
  status?: string
  role?: string
  readonly?: boolean
}

/** `/tasks/{id}/history` 的展示字段。原始 detail 与 reason 可能包含工具参数。 */
export interface TaskHistoryEntry {
  at: string
  action: string
  actor: string
}

/** /settings/effective 的脱敏任务子集。缺项目断言能力的旧服务不可提交。 */
export interface TaskPolicy {
  available: boolean
  project_task_binding?: boolean
  project_round_budget?: boolean
  project_operation_modes?: boolean
  effective_permission_mode?: PermissionMode | 'deny'
  background_execution_policy?: 'disabled' | 'confirm-required' | 'unattended-allowed'
  full_auto_no_ask?: boolean
  background_max_steps?: number
}

export type TaskOperationMode = 'read_only' | 'limited_edit' | 'controlled_execution'

export interface TaskRoundBudget {
  limit: number
  used: number
}

/** POST /tasks 项目表单的最小载荷；不接受授权标识或自主执行配置。 */
export interface ProjectTaskInput {
  task_id: string
  session_id: string
  workspace_root: string
  round_limit: number
  operation_mode: TaskOperationMode
  name: string
  objective: string
  conditions: AcceptanceCondition[]
  deliverables: string[]
}

export interface ProjectTaskReceipt {
  id: string
  name: string
  source: string
  links: { primary_session_id: string | null; workspace: string }
  round_budget: TaskRoundBudget
  operation_mode: TaskOperationMode
  brief: NonNullable<TaskViewRecord['brief']>
}

/** 主会话中的只读执行记录；序号是日志位置，不代表任务步骤或完成进度。 */
export interface TaskTraceCall {
  step: number
  call_seq: number
  result_seq: number | null
  tool: 'write_file' | 'edit_file' | 'propose_patch' | 'apply_change' | 'revert_change'
    | 'read_file' | 'list_dir' | 'glob' | 'grep' | 'shell' | 'other'
  outcome: 'success' | 'failed' | 'not_executed' | 'partial' | 'unknown' | 'unmatched'
  change_id: string | null
}

export interface TaskTraceTurn {
  turn: number
  end_reason: 'completed' | 'blocked' | 'error' | 'aborted' | 'max_tokens' | 'interrupted' | 'forked' | null
  tools: TaskTraceCall[]
}

export interface TaskExecutionTrace {
  task_id: string
  session_id: string
  truncated: boolean
  turns: TaskTraceTurn[]
}

/**
 * `/task-views` 的任务中心记录：task_id 是唯一业务身份，四态来自 UnifiedTask。
 * `session_id` 等旧字段保留作兼容投影，不参与任务裁决。
 */
export interface TaskViewRecord extends TaskAggregateItem {
  /** 与会话轮次、旧 Goal.max_rounds 和自主配置无关。 */
  round_budget?: TaskRoundBudget
  operation_mode?: TaskOperationMode
  /** 仅按正式任务 ID 单读且主会话日志可读时提供。 */
  execution_trace?: TaskExecutionTrace
  task_id: string
  source: 'unified' | 'legacy_goal'
  primary_session_id: string | null
  session_ids: string[]
  /** 业务态（UnifiedTaskStatus）；缺字段为 unknown。 */
  status: string
  /** 核验态（verified / unverified / unknown）。 */
  verification: string
  /** 运行态（TaskRunState）；缺字段为 unknown。 */
  run_state: string
  /** 通知态（TaskNotifyState）；缺字段为 unknown。 */
  notify_state: string
  requirements_version: number | null
  name?: string
  description?: string
  /** FIX-05：原任务书摘要（原要求/约束/交付物/验收条件），供变更确认卡片对照。 */
  brief?: {
    objective: string
    requirements: string[]
    constraints: string[]
    deliverables: string[]
    acceptance: AcceptanceCondition[]
  }
  /** FIX-05：待确认的任务要求变更提案（后端已脱敏，不含 confirm_token/hash）。 */
  brief_change_proposal?: {
    /** CLOSE-03：提案校验指纹——确认/拒绝时回传，后端不一致即 409。 */
    proposal_hash: string
    base_version: number | null
    patch: Record<string, unknown>
    reason: string
    source_event_seq: number | null
    needs_confirm: boolean
    at: string
  } | null
}

export interface TasksPage {
  items: TaskViewRecord[]
  total: number
  scanned: number
  truncated: boolean
  errors: number
  next_cursor: string | null
}

export interface SubagentsView {
  parent_session_id: string
  count: number
  items: TaskAggregateItem[]
}

export interface GoalControlResult {
  goal: Goal | null
  task: TaskProjection
  cleared?: boolean
  previous_goal_id?: string | null
}

export interface ReverifyResult {
  goal: Goal | null
  task: TaskProjection
  verified: boolean
  reason: string
  evidence: string[]
}

export interface CancelResult {
  cancelled: boolean
  scope?: 'turn' | 'driver' | 'all'
  driver_inflight?: boolean
  driver_stopped?: boolean
  goal_paused?: boolean
  task_paused?: boolean
  goal?: Goal | null
  approvals_rejected?: number
}

/** 变更审阅（GAP-P0-B）：ChangeJournal 里一条写入/补丁记录的状态闭集。 */
export type ChangeStatus = 'pending' | 'applied' | 'discarded' | 'reverted'

/** `GET /sessions/{id}/changes` 列表项（服务端是状态的唯一真相）。 */
export interface ChangeRecord {
  id: string
  path: string
  tool: string
  status: ChangeStatus
  existed: boolean
  backup: boolean
  created_at: string
  bytes_before: number
  bytes_after: number
  sha_before: string | null
  sha_after: string | null
}

export interface ChangeListResponse {
  changes: ChangeRecord[]
}

/** `POST .../changes/{change_id}/apply` 的结果。 */
export interface ChangeApplyResult {
  change_id: string
  path: string
  applied: boolean
  status: ChangeStatus
  sha_after?: string
  diff?: string
  diff_truncated?: boolean
}

/** `POST .../changes/{change_id}/revert` 的结果：pending 丢弃（discarded）或 applied 回滚。 */
export interface ChangeRevertResult {
  change_id: string
  path: string
  reverted: boolean
  removed: boolean
  discarded?: boolean
  status: ChangeStatus
  action?: string
}

export interface ChangeFailure {
  change_id: string
  code: string
  message: string
}

/** `POST .../changes/revert-all` 的结果：遇首败即停，remaining 是未撤销的剩余条数。 */
export interface ChangeRevertAllResult {
  reverted: ChangeRevertResult[]
  failed: ChangeFailure | null
  remaining: number
}

export interface ReplayEvent {
  seq: number
  ts: string | null
  type: string
  data: Record<string, JsonValue>
}

export interface ReplayEventsView {
  session_id: string
  latest_seq: number
  after_seq: number
  has_more: boolean
  events: ReplayEvent[]
}

/** 已上传附件的引用。发送时把 attachment_id + 元数据带回后端，字节留在磁盘上。 */
export interface AttachmentRef {
  attachment_id: string
  name: string
  mime: string
  category: 'text' | 'document' | 'image'
  text_path: string | null
  workspace_path: string
}

export interface AttachmentUploadResult extends AttachmentRef {
  session_id: string
  size: number
  sha256: string
  extracted: boolean
  preview: string | null
  url: string
  multimodal_send: boolean
  note?: string
}

/** 统一通知服务的站内记录；已读与送达、审批结果相互独立。 */
export interface InboxNotification {
  id: string
  source: string
  type: string
  title: string
  body: string
  created_at: string
  session_id?: string | null
  task_id?: string | null
  approval_id?: string | null
  feedback: { read: boolean; read_at?: string | null }
}

// —— 通知历史（进程内有界缓冲，`persistent: false`） ——

export interface NoticeHistoryItem {
  id: number
  type: string
  text: string
  source: string
  at: string | number
  session_id?: string | null
  data?: Record<string, JsonValue> | null
}

export interface NoticeHistoryView {
  items: NoticeHistoryItem[]
  last_id: number
  ack_id: number
  unread: number
  persistent: boolean
  note?: string
}

export interface NoticeAckResult {
  acked: number
  last_id: number
  unread: number
}

// —— 后台作业（本进程 shell 句柄） ——

export interface JobHandleView {
  id: string
  command: string
  cwd: string | null
  pid: number | null
  status: string
  running: boolean
  exit_code: number | null
  elapsed_s: number
  duration_ms: number
  stdout_size: number
  stderr_size: number
}

export interface JobsView {
  items: JobHandleView[]
  count: number
  available: boolean
  persistent: boolean
  managed_jobs_available: boolean
  note?: string
}

// —— 运行时能力画像 ——

export interface RuntimeFeatures {
  tasks: boolean
  approvals: boolean
  notices_push: boolean
  notices_history: boolean
  reminders: boolean
  memories: boolean
  jobs: boolean
  managed_jobs: boolean
  attachments: boolean
  multimodal_send: boolean
  subagents: boolean
  task_recovery: boolean
  event_replay: boolean
  heartbeat: boolean
  scheduler: boolean
  event_rules: boolean
  proactive: boolean
  task_memory: boolean
  context_2_0: boolean
  runtime_lifecycle: boolean
}

export interface RuntimeInfo {
  backend: 'ua-2' | 'main' | string
  features: RuntimeFeatures
  llm_budget: LlmBudget | null
  workspace: string
  notice_bus: boolean
  generated_at: string
}

// —— 提醒（复用 ReminderStore） ——

export interface ReminderView {
  id: string
  text: string
  kind: string
  due_at: string
  created_at: string
  interval_seconds?: number | null
  done: boolean
  last_fired_at?: string | null
  fire_count: number
}

export interface ReminderList {
  items: ReminderView[]
  count: number
  now: string
  persistent: boolean
}

// —— 记忆与经历（复用 MemoryStore，前端只读/受限写入） ——

export type MemoryKind = 'fact' | 'rule' | 'preference'

export type ExperienceType = 'solution' | 'procedure' | 'pitfall'

export type ExperienceStatus = 'candidate' | 'confirmed' | 'rejected'

export interface AppliesToView {
  tools: string[]
  worlds: string[]
  os: string[]
  paths: string[]
}

export interface ExperienceOrigin {
  session_id: string
  seqs: number[]
  turn?: number | null
}

export interface ExperienceMetaView {
  type: ExperienceType | null
  status: ExperienceStatus
  conditions: string[]
  applies_to: AppliesToView
  origin: ExperienceOrigin[]
  evidence: { successes: number; failures: number }
  observed: string
  inference: string
  updated_at?: string | null
}

export interface MemoryRecordView {
  id: string
  text: string
  tags: string[]
  created: string
  updated_at?: string
  kind: MemoryKind | 'experience' | string
  scope: string
  source: string
  supersedes?: string | null
  experience?: ExperienceMetaView | null
  active: boolean
}

export interface MemoryListPage {
  items: MemoryRecordView[]
  total: number
  limit: number
  next_cursor: string | null
  scopes: string[]
  persistent: boolean
  storage?: string
  include_inactive_applies?: boolean
}

export interface MemoryCreateInput {
  text: string
  tags?: string[]
  kind?: MemoryKind
  scope?: string
  supersedes?: string
}

export interface MemoryPatchInput {
  text?: string
  tags?: string[]
  kind?: MemoryKind
}

export interface MemoryDeleteResult {
  deleted: boolean
  memory_id: string
  tombstone: boolean
}

export interface ExperienceTraceEntry {
  session_id: string
  seq: number
  turn: number | null
  exists: boolean
  type: string | null
  ts: string | null
}

export interface ExperienceRecordView extends MemoryRecordView {
  experience: ExperienceMetaView | null
}

export interface ExperienceDetailView extends ExperienceRecordView {
  trace?: ExperienceTraceEntry[]
  origin_sessions?: string[]
}

export interface ExperienceListPage {
  items: ExperienceRecordView[]
  total: number
  limit: number
  next_cursor: string | null
  scopes: string[]
}

export interface ExperienceCreateInput {
  text: string
  type?: 'solution' | 'procedure' | 'pitfall'
  conditions?: string[]
  applies_to?: Partial<AppliesToView>
  observed?: string
  inference?: string
  tags?: string[]
  scope?: string
}

export interface ExperiencePatchInput {
  text?: string
  type?: 'solution' | 'procedure' | 'pitfall'
  conditions?: string[]
  applies_to?: Partial<AppliesToView>
}

// —— UA-2 候选后端：心跳 / 调度 / 事件规则 / 主动决策（缺失时后端 503 FEATURE_UNAVAILABLE） ——

export interface HeartbeatTaskView {
  task_id: string
  title: string
  objective: string
  status: string
  schedule_mode?: string
  next_check_at?: string | null
  last_check_at?: string | null
  last_outcome?: string | null
  last_result_summary?: string | null
  [key: string]: unknown
}

export interface HeartbeatTaskDetail {
  task: HeartbeatTaskView
  status: string
  objective: string
  authorization?: Record<string, unknown>
  schedule?: Record<string, unknown>
  effective_policy?: string
  usage?: Record<string, unknown>
  history?: Array<Record<string, unknown>>
  changes?: Array<Record<string, unknown>>
  config_version?: number
}

export interface HeartbeatStatusView {
  enabled: boolean
  scope?: string
  tasks?: { active: number; paused: number; cancelled: number }
  inflight_checks?: number
  config?: Record<string, unknown>
}

export interface ScheduleView {
  id: string
  kind?: string
  status?: string
  scope?: string
  timezone?: string
  next_fire_at?: string | null
  last_fired_at?: string | null
  last_skipped_at?: string | null
  missed_policy?: string
  missed_grace_seconds?: number
  catch_up_limit?: number
  last_trigger?: TriggerView | null
  execution_bound?: boolean
  history_unavailable?: boolean
  fire_count?: number
  version?: number
  timing?: Record<string, unknown>
  payload?: Record<string, unknown>
  created_at?: string
  updated_at?: string
  [key: string]: unknown
}

export interface TriggerView {
  id: string
  origin?: string
  schedule_id?: string | null
  schedule_kind?: string | null
  schedule_version?: number | null
  delivery?: string | null
  delivery_session_id?: string | null
  claimed_at?: string | null
  processed_at?: string | null
  missed_count?: number
  missed_count_lower_bound?: boolean
  rule_id?: string | null
  event_type?: string | null
  subject?: string | null
  trigger_reason?: string
  scheduled_for?: string
  fired_at?: string
  fire_count?: number
  status?: string
  detail?: string | null
  [key: string]: unknown
}

export interface EventRuleView {
  id: string
  event_types?: string[]
  sources?: string[] | null
  subjects?: string[] | null
  scope?: string
  status?: string
  intent?: string
  version?: number
  cooldown_seconds?: number
  created_at?: string
  updated_at?: string
  [key: string]: unknown
}

export interface ProactiveDecisionView {
  decision_id: string
  trigger_id?: string
  trigger_origin?: string
  decision?: string
  priority?: string
  reason?: string
  suggestion?: string | null
  proposed_action?: Record<string, unknown> | null
  scope?: string
  requires_approval?: boolean
  status?: string
  created_at?: string
  expires_at?: string | null
  decision_source?: string
  suppressed_by?: string | null
  policy_notes?: string[]
  [key: string]: unknown
}

export interface ProactiveStatusView {
  enabled: boolean
  decisions_total: number
  by_kind: Record<string, number>
  by_status: Record<string, number>
  state?: Record<string, unknown> | null
  generated_at: string
}

// —— 会话任务记忆 / 上下文运行信息（只读投影） ——

export interface TaskMemoryRow {
  seq: number
  type?: string
  ts?: string
  data?: Record<string, JsonValue>
  [key: string]: unknown
}

export interface TaskMemoryView {
  session_id: string
  context_2_0: boolean
  current_task_id: string | null
  active: Array<Record<string, unknown>>
  records: TaskMemoryRow[]
  lifecycle: TaskMemoryRow[]
}

export interface SessionContextView {
  session_id: string
  context_2_0: boolean
  context_dynamic: boolean
  context_recall: boolean
  budgets: {
    task_state_core_chars?: number | null
    task_state_dynamic_chars?: number | null
    lightweight_task_ttl_turns?: number | null
    conservative_window_tokens?: number | null
  }
  token_guard: Record<string, unknown>
  compactions: Array<Record<string, unknown>>
  trims: Array<Record<string, unknown>>
  diagnostics: Array<Record<string, unknown>>
  note?: string
}

// —— 多智能体群聊（Agent Hub M2/M3） ——

/** 群聊路由：@点名（默认）/ 主持人 / 并行全体。 */
export type GroupRouting = 'mention' | 'host' | 'parallel'

/** 群聊参与者（`builtin:amo` 内置阿墨，或 `cli:<卡片id>` 外部智能体）。 */
export interface GroupParticipant {
  model?: string | null
  agent_id: string
  name?: string | null
  role?: 'host' | 'member' | string
  /** 写令牌：readonly 默认；只有领取了写任务（独立 worktree）才是 write。 */
  mode?: 'readonly' | 'write' | string
  worktree?: string | null
  ext_ref?: string | null
  /** 完整过程落盘的输出子会话（群聊日志只留最终答复）。 */
  output_session?: string | null
  /** 当前有在途调用（来自 GET /sessions/{id} 的 group.active）。 */
  active?: boolean
}

/** 群聊写任务（M3）：领取 → 写 → 提交 → 审阅 diff → 合并/拒绝。 */
export interface GroupTask {
  task_id: string
  participant: string
  participant_name?: string
  title: string
  status: 'claimed' | 'submitted' | 'merged' | 'rejected' | string
  worktree: string
  branch?: string
  base_commit?: string
  source_workspace?: string
  claimed_at?: string
  summary?: string
  files?: string[]
  diff?: string
  diff_truncated?: boolean
  change_ids?: string[]
  note?: string | null
  submitted_at?: string
  merged_at?: string
  rejected_at?: string
}

/** `GET /sessions/{id}` 的 group 投影。 */
export interface GroupState {
  paused: boolean
  budget: number
  used: number
  remaining: number
  routing: GroupRouting | string
  participants: GroupParticipant[]
  active?: Record<string, boolean>
  tasks: GroupTask[]
}

export interface GroupDispatchResult {
  dispatch_id: string
  routing: string
  targets: string[]
  results: Array<{
    participant: string
    sender_name: string
    mode: string
    status: 'completed' | 'error' | 'aborted' | 'blocked' | string
    text: string
    output_session?: string | null
    error?: string | null
  }>
  skipped: Array<{ participant: string; reason: string; message?: string }>
  group?: GroupState
}

export interface GroupTaskMutationResult {
  ok: boolean
  task: GroupTask
  group: GroupState
  changes?: Array<{ change_id: string; path: string; action: string; status: string }>
}

// —— 智能体发现（Agent Hub M0） ——

export interface AgentCard {
  id: string
  name: string
  vendor: string
  description: string
  kind: 'builtin' | 'custom'
  capabilities: string[]
  protocol: string
  available: boolean
  configured: boolean
  enabled: boolean
  version: string | null
  executable: string | null
  /** 自定义智能体为登记的启动命令；内置智能体为用户的启动命令覆盖（未覆盖为 null）。 */
  command?: string | null
  /** 是否已适配会话内单聊（M1：Claude Code / Codex）。 */
  chat_supported?: boolean
}

export interface AgentHubView {
  items: AgentCard[]
  scanned_at: string | null
  counts: {
    total: number
    available: number
    enabled: number
  }
}

export interface CustomAgentInput {
  name: string
  command: string
  description?: string
  protocol?: 'pty' | 'stream-json' | 'json'
}


/** Local packages run in separate environments; implementations are not bundled with the host. */
export interface LocalPlugin {
  id: string
  name: string
  version?: string
  description?: string
  source?: string
  data_dir?: string
  server_name: string
  panel?: string | null
  panel_tools?: string[]
  error?: string
  runtime?: {
    enabled: boolean
    state_label?: string
    last_error?: string | null
    reason?: string
    ok?: boolean
  } | null
}

export interface LocalPluginPreview {
  id: string
  name: string
  version: string
  description: string
  source: string
  warning: string
}
