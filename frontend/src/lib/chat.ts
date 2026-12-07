/**
 * 对话视图模型：把「落盘事件」与「流式帧」折叠成同一条渲染列表。
 *
 * 两种输入形状不同（历史是 `user/message` + `data.message`，流是 `agent/chunk` +
 * `data.chunk`），但必须产出同一种 item —— 否则刷新页面和正在流式时，看到的界面会不一样。
 */

import type {
  ChunkPayload,
  CompactedPayload,
  DriftPayload,
  JsonValue,
  Message,
  NoticePayload,
  SessionEvent,
  StreamFrame,
  ToolFinishedPayload,
  ToolStartedPayload,
  TurnFinishedPayload,
  WidgetBlock,
} from './types'

export interface UserItem {
  key: string
  kind: 'user'
  text: string
}

export interface AssistantItem {
  key: string
  kind: 'assistant'
  text: string
  reasoning: string
  streaming: boolean
}

export interface ToolItem {
  key: string
  kind: 'tool'
  callId: string
  name: string
  args: Record<string, JsonValue>
  status: 'running' | 'ok' | 'error'
  content: string
  widgets: WidgetBlock[]
  value: JsonValue
  durationMs: number
  decision: string
}

/**
 * 一条系统注记（目前只有"上下文已压缩"）。
 *
 * 不是 tool 卡也不是 assistant 消息：它不是模型说的话，也不该被当成一轮对话。
 * 单独一种 item，渲染时才能做成不占视觉重心的分隔条。
 */
export interface NoteItem {
  key: string
  kind: 'note'
  text: string
  /** 悬浮说明。文案与"下面为什么还留着全部记录"有关，见 `compactionText`。 */
  hint?: string
}

export type ChatItem = UserItem | AssistantItem | ToolItem | NoteItem

export interface ChatState {
  items: ChatItem[]
  /** 本轮流式是否已结束（用于禁用输入框、显示"已完成"）。 */
  finished: boolean
}

export const emptyChat: ChatState = { items: [], finished: true }

export type ChatAction =
  | { type: 'reset' }
  | { type: 'hydrate'; events: SessionEvent[] }
  | { type: 'local-user'; text: string }
  | { type: 'frame'; frame: StreamFrame }
  | { type: 'finish' }

const uuid = (): string =>
  typeof crypto !== 'undefined' && 'randomUUID' in crypto
    ? crypto.randomUUID()
    : `k${Math.random().toString(36).slice(2)}`

export function chatReducer(state: ChatState, action: ChatAction): ChatState {
  switch (action.type) {
    case 'reset':
      return emptyChat
    case 'hydrate':
      return { items: rebuild(action.events), finished: true }
    case 'local-user':
      return {
        items: [...state.items, { key: uuid(), kind: 'user', text: action.text }],
        finished: false,
      }
    case 'finish':
      return { items: closeStreaming(state.items), finished: true }
    case 'frame':
      return applyFrame(state, action.frame)
  }
}

/** 历史重放：事件 → 渲染项。 */
export function rebuild(events: SessionEvent[]): ChatItem[] {
  const items: ChatItem[] = []
  const calls = new Map<string, { name: string; args: Record<string, JsonValue> }>()
  const bySeq = new Map<number, ChatItem>()
  const compactions: SessionEvent[] = []

  /** 记录 seq → 渲染项。压缩注记要插到"被它取代的那段历史"的位置，而不是日志末尾。 */
  const push = (seq: number, item: ChatItem) => {
    bySeq.set(seq, item)
    items.push(item)
  }

  for (const event of events) {
    switch (event.type) {
      case 'user/message': {
        const text = messageText(event)
        if (text) push(event.seq, { key: uuid(), kind: 'user', text })
        break
      }
      case 'assistant/message': {
        const text = messageText(event)
        const reasoning = messageReasoning(event)
        if (text || reasoning) {
          push(event.seq, { key: uuid(), kind: 'assistant', text, reasoning, streaming: false })
        }
        break
      }
      case 'tool/call': {
        const callId = asString(event.data.tool_call_id)
        const name = asString(event.data.name)
        if (callId && name) {
          calls.set(callId, { name, args: asRecord(event.data.arguments) })
        }
        break
      }
      case 'tool/result': {
        const raw = event.data.message
        const message = asMessage(raw)
        const callId = message?.tool_call_id ?? ''
        const meta = calls.get(callId)
        const code = asString(event.data.code)
        push(event.seq, {
          key: uuid(),
          kind: 'tool',
          callId,
          name: meta?.name ?? 'tool',
          args: meta?.args ?? {},
          status: code ? 'error' : 'ok',
          content: messageText(event),
          widgets: messageWidgets(event),
          value: (event.data.value ?? null) as JsonValue,
          durationMs: asNumber(event.data.duration_ms) ?? 0,
          decision: '',
        })
        break
      }
      case 'compaction': {
        // 先收集，循环结束后再插入：插入会改变下标，边遍历边插会错位。
        compactions.push(event)
        break
      }
      default:
        break
    }
  }

  for (const event of compactions) {
    const note: NoteItem = {
      key: uuid(),
      kind: 'note',
      ...compactionText(
        asNumber(event.data.before_chars) ?? 0,
        asNumber(event.data.after_chars) ?? 0,
      ),
    }
    const start = asNumber(event.data.start_seq)
    const anchor = start === null ? undefined : bySeq.get(start)
    const at = anchor ? items.indexOf(anchor) : -1
    // 找不到锚点（区间起点不是消息事件，或日志来自更早的版本）就放到末尾：
    // 位置不完美，但比"这条注记彻底消失"好。
    if (at >= 0) items.splice(at, 0, note)
    else items.push(note)
  }

  return items
}

function compactionText(before: number, after: number): { text: string; hint: string } {
  return {
    // 说"模型上下文"而不是"上下文"：下面那堆消息一条没少，写"原始消息已省略"
    // 会和眼睛看到的东西打架。压缩只影响发给模型的那一份。
    text: `模型上下文已压缩（约 ${formatChars(before)} → ${formatChars(after)} 字符）`,
    hint: '更早的消息已折叠成摘要发给模型；这里的聊天记录仍然完整保留，可以继续回看与导出。',
  }
}

function formatChars(count: number): string {
  if (count < 1000) return String(count)
  return `${(count / 1000).toFixed(1)}k`
}

function applyFrame(state: ChatState, frame: StreamFrame): ChatState {
  switch (frame.type) {
    case 'agent/chunk': {
      const payload = frame.data as ChunkPayload
      const chunk = payload.chunk
      if (chunk.type === 'text-delta' && chunk.text) {
        return { ...state, items: appendText(state.items, chunk.text), finished: false }
      }
      if (chunk.type === 'reasoning-delta' && chunk.text) {
        return { ...state, items: appendReasoning(state.items, chunk.text), finished: false }
      }
      return { ...state, finished: false }
    }
    case 'agent/tool-start': {
      const payload = frame.data as ToolStartedPayload
      // 模型开始调工具：当前这段文本已经写完了，先把"正在输出"关掉。
      return {
        items: [
          ...closeStreaming(state.items),
          {
            key: uuid(),
            kind: 'tool',
            callId: payload.tool_call_id,
            name: payload.name,
            args: payload.arguments ?? {},
            status: 'running',
            content: '',
            widgets: [],
            value: null,
            durationMs: 0,
            decision: '',
          },
        ],
        finished: false,
      }
    }
    case 'agent/tool-finish': {
      const payload = frame.data as ToolFinishedPayload
      return { ...state, items: settleTool(state.items, payload), finished: false }
    }
    case 'agent/compacted': {
      const payload = frame.data as CompactedPayload
      // 必须先关掉正在流式的 assistant：否则后续 delta 会追加到这条注记后面。
      return {
        items: [
          ...closeStreaming(state.items),
          {
            key: uuid(),
            kind: 'note',
            ...compactionText(payload.before_chars, payload.after_chars),
          },
        ],
        finished: false,
      }
    }
    case 'agent/drift': {
      const payload = frame.data as DriftPayload
      // 和压缩注记同一个理由：漂移提醒插在 assistant 流中间会让后续 delta
      // 追到注记后面，所以先把当前这条流关掉。
      return {
        items: [
          ...closeStreaming(state.items),
          {
            key: uuid(),
            kind: 'note',
            text: payload.text,
            hint: '这是运行时检测到的「原地打转」，已经同时提醒模型调整做法；不影响下面的记录。',
          },
        ],
        finished: false,
      }
    }
    case 'agent/notice': {
      const payload = frame.data as NoticePayload
      // 命令的结果也是一条注记：它不是模型说的话，但用户必须看到它执行了。
      return {
        items: [
          ...closeStreaming(state.items),
          { key: uuid(), kind: 'note', text: payload.text },
        ],
        finished: false,
      }
    }
    case 'agent/turn-end': {
      const payload = frame.data as TurnFinishedPayload
      if (payload.reason !== 'completed' && payload.reason !== 'aborted') {
        // 失败原因挂到最后一条助手消息上，用户才知道"为什么停了"。
        const note = payload.error ? `\n\n> 运行失败：${JSON.stringify(payload.error)}` : ''
        if (note) {
          return { items: closeStreaming(appendText(state.items, note)), finished: true }
        }
      }
      return { items: closeStreaming(state.items), finished: true }
    }
    default:
      return state
  }
}

function appendText(items: ChatItem[], delta: string): ChatItem[] {
  const last = items[items.length - 1]
  if (last && last.kind === 'assistant' && last.streaming) {
    return [...items.slice(0, -1), { ...last, text: last.text + delta }]
  }
  return [
    ...items,
    { key: uuid(), kind: 'assistant', text: delta, reasoning: '', streaming: true },
  ]
}

function appendReasoning(items: ChatItem[], delta: string): ChatItem[] {
  const last = items[items.length - 1]
  if (last && last.kind === 'assistant' && last.streaming) {
    return [...items.slice(0, -1), { ...last, reasoning: last.reasoning + delta }]
  }
  return [
    ...items,
    { key: uuid(), kind: 'assistant', text: '', reasoning: delta, streaming: true },
  ]
}

function closeStreaming(items: ChatItem[]): ChatItem[] {
  return items.map((item) =>
    item.kind === 'assistant' && item.streaming ? { ...item, streaming: false } : item,
  )
}

function settleTool(items: ChatItem[], payload: ToolFinishedPayload): ChatItem[] {
  const outcome = payload.outcome
  return items.map((item) =>
    item.kind === 'tool' && item.callId === payload.tool_call_id
      ? {
          ...item,
          status: outcome.is_error ? 'error' : 'ok',
          content: outcome.content,
          widgets: outcome.widgets ?? item.widgets,
          value: outcome.value,
          durationMs: payload.duration_ms,
          decision: payload.decision?.kind ?? '',
        }
      : item,
  )
}

// —— 从事件里抠文本：消息模型是 content 块数组，不是字符串 ——

function asMessage(raw: JsonValue | undefined): Message | null {
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return null
  const candidate = raw as unknown as Message
  return Array.isArray(candidate.content) ? candidate : null
}

function messageText(event: SessionEvent): string {
  const message = asMessage(event.data.message)
  if (!message) return ''
  return message.content
    .filter((block): block is { type: 'text'; text: string } => block.type === 'text')
    .map((block) => block.text)
    .join('')
}

function messageWidgets(event: SessionEvent): WidgetBlock[] {
  const message = asMessage(event.data.message)
  if (!message) return []
  return message.content
    .filter((block): block is WidgetBlock => block.type === 'widget')
    .map((block) => ({
      type: 'widget' as const,
      format: block.format === 'html' ? ('html' as const) : ('svg' as const),
      title: typeof block.title === 'string' ? block.title : '',
      markup: typeof block.markup === 'string' ? block.markup : '',
    }))
    .filter((block) => block.markup.length > 0)
}

function messageReasoning(event: SessionEvent): string {
  const message = asMessage(event.data.message)
  if (!message) return ''
  return message.content
    .filter((block): block is { type: 'reasoning'; text: string } => block.type === 'reasoning')
    .map((block) => block.text)
    .join('')
}

function asString(raw: JsonValue | undefined): string {
  return typeof raw === 'string' ? raw : ''
}

function asNumber(raw: JsonValue | undefined): number | null {
  return typeof raw === 'number' ? raw : null
}

function asRecord(raw: JsonValue | undefined): Record<string, JsonValue> {
  return raw && typeof raw === 'object' && !Array.isArray(raw)
    ? (raw as Record<string, JsonValue>)
    : {}
}
