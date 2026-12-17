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
}

export interface SessionMeta {
  session_id: string
  title: string | null
  created: string
  cwd: string | null
  parent_session: string | null
  format_version: number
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

export interface TaskProjection {
  status: BackendTaskStatus
  drivable: boolean
  reason: string | null
  completion_verified: boolean | null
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
  kind: 'file_exists' | 'file_equals' | 'file_contains'
  path: string
  value?: string | null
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
}

/** `GET /skills/errors`：加载失败被跳过的技能文件（不致命，但必须让人看见）。 */
export interface SkillError {
  path: string
  message: string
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

export interface ApprovalRequest {
  tool_call_id: string
  tool: string
  danger: string
  reason: string
  arguments: Record<string, JsonValue>
  /**
   * 必须逐次人工确认（重放守卫 / always_confirm / 后台执行守卫）。
   *
   * 后端 `GET /sessions/{id}/approvals` 目前**不返回**该字段（APPROVAL-META-01），
   * 但会话事件 `approval/asked` 里有；前端在轮询到待审批项时用事件补齐，
   * 补齐不到时保守按 false 处理（不臆造）。
   */
  must_confirm?: boolean
}

export interface ToolOutcome {
  content: string
  is_error: boolean
  code: string | null
  value: JsonValue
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

/** SSE 帧：`{ type: "agent/chunk", data: {...} }`。 */
export interface StreamFrame<T = unknown> {
  type: string
  data: T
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
  config_path: string
  token_guard?: TokenGuardView | null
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
