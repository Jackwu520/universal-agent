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

export type ContentBlock = TextBlock | ReasoningBlock | ToolCallBlock | ImageBlock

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

export interface SessionDetail {
  meta: SessionMeta
  events: SessionEvent[]
  metrics: Metrics
  /** 当前计划（最后一条 `todo/update` 的快照）。旧会话没有该字段时为 undefined。 */
  todos?: Todo[]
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

export interface SkillInfo {
  name: string
  description: string
  when: string[]
  tools: string[]
  path: string | null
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
}

export interface ToolOutcome {
  content: string
  is_error: boolean
  code: string | null
  value: JsonValue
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

export interface ToolFinishedPayload {
  turn: number
  step: number
  tool_call_id: string
  name: string
  outcome: ToolOutcome
  decision: string
  duration_ms: number
}

/** 压缩完成的广播。事实存在 `compaction` 事件里，这里只够显示一行注记。 */
export interface CompactedPayload {
  turn: number
  units: number
  before_chars: number
  after_chars: number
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
