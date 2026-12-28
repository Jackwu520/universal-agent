/**
 * 对话视图模型：把「落盘事件」与「流式帧」折叠成同一条渲染列表。
 *
 * 两种输入形状不同（历史是 `user/message` + `data.message`，流是 `agent/chunk` +
 * `data.chunk`），但必须产出同一种 item —— 否则刷新页面和正在流式时，看到的界面会不一样。
 *
 * 从「过程折叠」起，每个非用户 item 都带 `turn` 编号，`turns` 单独记这一轮的
 * 状态（运行中 / 完成 / 出错 / 停止 / 拦截 / 未记录结束）、步数与起止时间。
 * 渲染时 `timelineOf` 把同一轮的条目收成一个 `turn` 段，交给 ProcessBlock：
 * 运行中展开，结束后收成一行摘要。
 */

import type {
  ChunkPayload,
  CompactedPayload,
  ContentBlock,
  DriftPayload,
  JsonValue,
  Message,
  NoticePayload,
  SessionEvent,
  StepStartedPayload,
  StreamFrame,
  ToolFinishedPayload,
  ToolImagePayload,
  ToolStartedPayload,
  TurnFinishedPayload,
  TurnStartedPayload,
  Usage,
  WidgetBlock,
} from '../contracts/types'
import { LLM_TRACE_EVENT } from '../../shared/bus'
import { asNumber, asString } from '../../shared/guards'
import { clip } from '../../shared/summary'
import { promptTokens } from '../../shared/usage'

export interface UserItem {
  key: string
  kind: 'user'
  text: string
  /** 群聊（M2）：消息在群里的发送者（user = 用户本人）。 */
  sender?: string | null
  senderName?: string | null
}

export interface AssistantItem {
  key: string
  kind: 'assistant'
  text: string
  reasoning: string
  streaming: boolean
  turn: number
  /** 群聊（M2）：这条答复由哪位参与者给出（子会话里的名字/标识）。 */
  sender?: string | null
  senderName?: string | null
}

/** 工具附图（read_image / read_video 抽帧）：只存引用，展示时才按需拉 data URL。 */
export interface ToolImage {
  /** 后端 `/media/file` 能解析的引用：file:// URI 或绝对路径。 */
  path: string
  mediaType: string
  caption: string
}

export interface ToolItem {
  key: string
  kind: 'tool'
  callId: string
  name: string
  args: Record<string, JsonValue>
  status: 'running' | 'ok' | 'error'
  content: string
  images: ToolImage[]
  widgets: WidgetBlock[]
  value: JsonValue
  durationMs: number
  decision: string
  turn: number
}

/**
 * 一条系统注记（上下文已压缩 / 漂移提醒 / 命令结果）。
 *
 * 不是 tool 卡也不是 assistant 消息：它不是模型说的话，也不该被当成一轮对话。
 * 单独一种 item，渲染时才能做成不占视觉重心的分隔条。
 * `turn <= 0` 的注记不参与过程折叠，直接以分隔条的形式留在时间线里。
 */
export interface NoteItem {
  key: string
  kind: 'note'
  text: string
  /** 悬浮说明。文案与"下面为什么还留着全部记录"有关，见 `compactionText`。 */
  hint?: string
  turn: number
}

export type ProcessItem = AssistantItem | ToolItem | NoteItem
export type ChatItem = UserItem | ProcessItem

export type TurnStatus = 'running' | 'done' | 'error' | 'stopped' | 'blocked' | 'incomplete'

export interface TurnMeta {
  id: number
  status: TurnStatus
  /** 后端给的原始结束原因（completed / aborted / blocked / error…）。 */
  reason: string
  /** 已压成一句话的失败说明；正常结束为空串。 */
  error: string
  /** 毫秒时间戳。历史来自事件 `ts`，流式来自收到帧的本机时间。 */
  startedAt: number | null
  endedAt: number | null
  steps: number
  /** 本轮累计用量（各步相加）：缓存命中量 = `usage.cache_read_tokens`。 */
  usage: Usage
  /** 最近一次请求实际发出去的 prompt token（input + cache_read），用于上下文占比。 */
  contextTokens: number
}

export interface ChatState {
  items: ChatItem[]
  turns: Record<number, TurnMeta>
  /** 本轮流式是否已结束（用于禁用输入框、显示"已完成"）。 */
  finished: boolean
}

export const emptyChat: ChatState = { items: [], turns: {}, finished: true }

export type ChatAction =
  | { type: 'reset' }
  | { type: 'hydrate'; events: SessionEvent[]; running?: boolean }
  /** 后端 `/sessions/{id}/status` 探测到这一会话仍在跑：把未收尾的一轮标回进行中。 */
  | { type: 'remote-running'; running: boolean }
  | { type: 'local-user'; text: string }
  | { type: 'frame'; frame: StreamFrame }
  | {
      type: 'finish'
      /** 流关掉时这一轮还没等到 `agent/turn-end` 的兜底结局。 */
      status?: 'done' | 'error' | 'stopped'
      error?: string
    }

const uuid = (): string =>
  typeof crypto !== 'undefined' && 'randomUUID' in crypto
    ? crypto.randomUUID()
    : `k${Math.random().toString(36).slice(2)}`

/**
 * 注记归属的轮次：不属于任何一轮（`turn <= 0`）时记为 -1，
 * 让它作为独立分隔条留在时间线里，不参与过程折叠。
 */
function noteTurn(turn: number): number {
  return turn > 0 ? turn : -1
}

export function emptyUsage(): Usage {
  return { input_tokens: 0, output_tokens: 0, cache_read_tokens: 0, cache_write_tokens: 0 }
}

/** 从事件 / SSE 帧的 usage 字段里解析用量；形状不对当没有，不抛。 */
export function parseUsage(raw: unknown): Usage | null {
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return null
  const record = raw as Record<string, unknown>
  const num = (key: string): number => {
    const value = record[key]
    return typeof value === 'number' && Number.isFinite(value) && value > 0 ? Math.round(value) : 0
  }
  const hasAny = ['input_tokens', 'output_tokens', 'cache_read_tokens', 'cache_write_tokens'].some(
    (key) => key in record,
  )
  if (!hasAny) return null
  return {
    input_tokens: num('input_tokens'),
    output_tokens: num('output_tokens'),
    cache_read_tokens: num('cache_read_tokens'),
    cache_write_tokens: num('cache_write_tokens'),
  }
}

export function addUsage(left: Usage, right: Usage): Usage {
  return {
    input_tokens: left.input_tokens + right.input_tokens,
    output_tokens: left.output_tokens + right.output_tokens,
    cache_read_tokens: left.cache_read_tokens + right.cache_read_tokens,
    cache_write_tokens: left.cache_write_tokens + right.cache_write_tokens,
  }
}

function makeTurn(id: number, status: TurnStatus, startedAt: number | null): TurnMeta {
  return {
    id,
    status,
    reason: '',
    error: '',
    startedAt,
    endedAt: null,
    steps: 0,
    usage: emptyUsage(),
    contextTokens: 0,
  }
}

/** 把一步的 usage 记到这一轮上：累计用量 + 刷新最近一次的 prompt 规模。 */
function addStepUsage(
  turns: Record<number, TurnMeta>,
  id: number,
  usage: Usage,
  at: number | null,
): Record<number, TurnMeta> {
  const prev = turns[id] ?? makeTurn(id, 'incomplete', at)
  return {
    ...turns,
    [id]: {
      ...prev,
      usage: addUsage(prev.usage, usage),
      contextTokens: promptTokens(usage),
    },
  }
}

/**
 * 一轮结束时的状态归并骨架：历史 `turn/end` 与流式 `agent/turn-end` 共用。
 * 差异（partialNote、reason 兜底、endedAt、步数来源、不处理流式 partial）由调用方传入。
 */
function finalizeTurn(
  prev: TurnMeta,
  opts: {
    reason: string
    errorRaw: JsonValue | undefined | null
    errorNote?: string
    endedAt: number | null
    steps: number
    rawUsage: unknown
  },
): TurnMeta {
  const status = statusOfReason(opts.reason)
  const finalUsage = parseUsage(opts.rawUsage)
  return {
    ...prev,
    status,
    reason: opts.reason,
    error:
      status === 'done' || status === 'stopped'
        ? ''
        : (opts.errorNote ?? '') +
          describeTurnError(opts.errorRaw, errorFallback(opts.reason)),
    endedAt: opts.endedAt,
    steps: Math.max(prev.steps, opts.steps),
    usage: finalUsage ?? prev.usage,
  }
}

/** 工具项的统一构造：11 个字段的默认值只在此处维护，status 来源由调用方决定。 */
function toolItem(opts: {
  callId: string
  name: string
  args?: Record<string, JsonValue>
  status: ToolItem['status']
  content?: string
  images?: ToolImage[]
  widgets?: WidgetBlock[]
  value?: JsonValue
  durationMs?: number
  decision?: string
  turn: number
}): ToolItem {
  return {
    key: uuid(),
    kind: 'tool',
    callId: opts.callId,
    name: opts.name,
    args: opts.args ?? {},
    status: opts.status,
    content: opts.content ?? '',
    images: opts.images ?? [],
    widgets: opts.widgets ?? [],
    value: opts.value ?? null,
    durationMs: opts.durationMs ?? 0,
    decision: opts.decision ?? '',
    turn: opts.turn,
  }
}

export function chatReducer(state: ChatState, action: ChatAction): ChatState {
  switch (action.type) {
    case 'reset':
      return emptyChat
    case 'hydrate': {
      const { items, turns } = rebuild(action.events)
      // 刷新/重开页面时这一轮可能还在后端跑：没有 turn/end 不等于"未完成"，
      // 由调用方按 `/status` 的 running 把它标回进行中。
      return { items, turns: action.running ? markActiveTurnRunning(turns) : turns, finished: true }
    }
    case 'remote-running': {
      if (!action.running) return state
      const turns = markActiveTurnRunning(state.turns)
      return turns === state.turns ? state : { ...state, turns }
    }
    case 'local-user':
      return {
        ...state,
        items: [...state.items, { key: uuid(), kind: 'user', text: action.text }],
        finished: false,
      }
    case 'finish': {
      const turns = settleOpenTurns(state.turns, action.status ?? 'done', action.error)
      return { items: closeStreaming(state.items), turns, finished: true }
    }
    case 'frame':
      return applyFrame(state, action.frame)
  }
}

/** 历史重放：事件 → 渲染项 + 每轮状态。 */
export function rebuild(events: SessionEvent[]): {
  items: ChatItem[]
  turns: Record<number, TurnMeta>
} {
  const items: ChatItem[] = []
  const calls = new Map<string, { name: string; args: Record<string, JsonValue> }>()
  const bySeq = new Map<number, ChatItem>()
  const compactions: SessionEvent[] = []
  // 审批事件的配对：asked 先落一条注记，decided 到位后把同一条改写成结果。
  const approvalNotes = new Map<string, string>()
  let turns: Record<number, TurnMeta> = {}
  let currentTurn = 0
  let currentStep = 0

  /** 记录 seq → 渲染项。压缩注记要插到"被它取代的那段历史"的位置，而不是日志末尾。 */
  const push = (seq: number, item: ChatItem) => {
    bySeq.set(seq, item)
    items.push(item)
  }

  for (const event of events) {
    switch (event.type) {
      case 'user/message': {
        const text = messageText(asMessage(event.data.message))
        if (text) {
          const sender = asString(event.data.sender)
          const senderName = asString(event.data.sender_name)
          push(event.seq, {
            key: uuid(),
            kind: 'user',
            text,
            ...(sender ? { sender } : {}),
            ...(senderName ? { senderName } : {}),
          })
        }
        break
      }
      case 'turn/start': {
        const id = asNumber(event.data.turn)
        if (id === null) break
        currentTurn = id
        currentStep = 0
        turns = { ...turns, [id]: makeTurn(id, 'incomplete', parseTs(event.ts)) }
        // trigger 是后端从可信身份推导出来的（user / driver / external）。非 user 的轮次
        // 不是用户发的消息——不标出来，回看历史时这一轮会像"凭空自己跑起来的"。
        const trigger = asString(event.data.trigger)
        if (trigger && trigger !== 'user') {
          push(event.seq, {
            key: uuid(),
            kind: 'note',
            text: trigger === 'driver' ? '后台任务自动续跑' : `外部触发轮次（${trigger}）`,
            hint: '这一轮由运行时发起，不是你发出的消息；可在任务中心查看该会话的目标与轮次。',
            turn: id,
          })
        }
        break
      }
      case 'step/start': {
        const id = asNumber(event.data.turn) ?? currentTurn
        const step = asNumber(event.data.step) ?? 0
        currentTurn = id
        currentStep = step
        const prev = turns[id] ?? makeTurn(id, 'incomplete', parseTs(event.ts))
        turns = { ...turns, [id]: { ...prev, steps: Math.max(prev.steps, step) } }
        break
      }
      case 'assistant/message': {
        const message = asMessage(event.data.message)
        const text = messageText(message)
        const reasoning = messageReasoning(message)
        if (text || reasoning) {
          const sender = asString(event.data.sender)
          const senderName = asString(event.data.sender_name)
          push(event.seq, {
            key: uuid(),
            kind: 'assistant',
            text,
            reasoning,
            streaming: false,
            turn: currentTurn,
            ...(sender ? { sender } : {}),
            ...(senderName ? { senderName } : {}),
          })
        }
        // 历史重放也要有每轮用量：落盘时 usage 挂在每条 assistant/message 上。
        const stepUsage = parseUsage(event.data.usage)
        if (stepUsage && currentTurn > 0) {
          turns = addStepUsage(turns, currentTurn, stepUsage, parseTs(event.ts))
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
        push(
          event.seq,
          toolItem({
            callId,
            name: meta?.name ?? 'tool',
            args: meta?.args,
            status: code ? 'error' : 'ok',
            content: messageText(message),
            images: messageImages(message, event.data.value),
            widgets: messageWidgets(message),
            value: (event.data.value ?? null) as JsonValue,
            durationMs: asNumber(event.data.duration_ms) ?? 0,
            turn: currentTurn,
          }),
        )
        break
      }
      case 'compaction': {
        // 先收集，循环结束后再插入：插入会改变下标，边遍历边插会错位。
        compactions.push(event)
        break
      }
      case 'context/trimmed': {
        // 预算裁剪（Context 2.0 / token 保护）：与 compaction 同为"模型那一份变小了"，
        // 但聊天记录一条没少。作为分隔条留在时间线里。
        const before = asNumber(event.data.before_chars) ?? 0
        const after = asNumber(event.data.after_chars) ?? 0
        const units = asNumber(event.data.units)
        push(event.seq, {
          key: uuid(),
          kind: 'note',
          text: `模型上下文已按预算裁剪（约 ${formatChars(before)} → ${formatChars(after)} 字符${
            units !== null ? `，${units} 项` : ''
          }）`,
          hint: '更早或超预算的内容不再发给模型；这里的聊天记录仍然完整保留。',
          turn: noteTurn(currentTurn),
        })
        break
      }
      case 'llm/retry': {
        // 模型请求失败后的自动重试：不直接报错，但必须让人看见"它重试过"。
        const attempt = asNumber(event.data.attempt) ?? 0
        const code = asString(event.data.code)
        const delay = asNumber(event.data.delay)
        push(event.seq, {
          key: uuid(),
          kind: 'note',
          text: `模型请求重试（第 ${attempt} 次${code ? ` · ${code}` : ''}）`,
          hint:
            delay !== null
              ? `等待 ${Math.round(delay * 100) / 100}s 后重试；这是运行时自动重试，不需要你操作。`
              : '运行时自动重试。',
          turn: noteTurn(currentTurn),
        })
        break
      }
      case 'approval/asked': {
        const callId = asString(event.data.tool_call_id)
        const tool = asString(event.data.tool) || '工具'
        const danger = asString(event.data.danger)
        const reason = asString(event.data.reason)
        const note: NoteItem = {
          key: uuid(),
          kind: 'note',
          text: `等待审批：${tool}${reason ? `（${reason}）` : danger ? `（${danger}）` : ''}`,
          hint: '审批由后端权限裁决产生；在审批弹窗里处理后这条会更新为结果。',
          turn: noteTurn(currentTurn),
        }
        if (callId) approvalNotes.set(callId, note.key)
        push(event.seq, note)
        break
      }
      case 'approval/decided': {
        const callId = asString(event.data.tool_call_id)
        const approved = event.data.approved === true
        const noteText = asString(event.data.note)
        const key = callId ? approvalNotes.get(callId) : undefined
        const target = key ? items.find((item) => item.key === key) : undefined
        if (target && target.kind === 'note') {
          target.text = `审批结果：${approved ? '已允许' : '已拒绝'}${noteText ? `（${noteText}）` : ''}`
          target.hint = '这是后端落盘的审批决定，与 `GET /sessions/{id}/approvals` 的待处理项一致。'
        } else {
          push(event.seq, {
            key: uuid(),
            kind: 'note',
            text: `审批结果：${approved ? '已允许' : '已拒绝'}${noteText ? `（${noteText}）` : ''}`,
            turn: noteTurn(currentTurn),
          })
        }
        break
      }
      case 'developer/message': {
        // 后台任务驱动器的续跑指令（source=driver）。它是内部指令，但回看历史时必须
        // 能解释"这一轮为什么自己开始了"，所以折成有正文提示的注记而不是普通用户消息。
        const text = messageText(asMessage(event.data.message))
        if (text) {
          if (asString(event.data.source) === 'reminder') {
            // 提醒到点后写回发起会话的触发注记（source=reminder）：既让用户回看时
            // 看到「提醒确实触发过」，也随消息序列进入下一轮模型上下文。
            push(event.seq, {
              key: uuid(),
              kind: 'note',
              text,
              hint: '提醒到点后自动写入本会话的触发记录（计划/实际触发时间）',
              turn: -1,
            })
            break
          }
          const firstLine = text.split('\n')[0].trim()
          const short = firstLine.length > 48 ? clip(firstLine, 47) : firstLine
          push(event.seq, {
            key: uuid(),
            kind: 'note',
            text: `后台任务续跑指令：${short}`,
            hint: text,
            turn: noteTurn(currentTurn),
          })
        }
        break
      }
      case 'turn/end': {
        const id = asNumber(event.data.turn) ?? currentTurn
        const reason = asString(event.data.reason) || 'completed'
        const status = statusOfReason(reason)
        const partial = event.data.partial === true
        const prev = turns[id] ?? makeTurn(id, 'incomplete', null)
        // 非 completed 且有半截文本时，明确标注"回答未完成"——避免把半成品当成品答案。
        const partialNote = partial && status !== 'done' ? '（回答未完成时中断，上方内容可能不完整）' : ''
        // 落盘的 turn/end 往往只带 reason（不带 usage）：有就以它为准，没有保留逐步累计。
        turns = {
          ...turns,
          [id]: finalizeTurn(prev, {
            reason,
            errorRaw: event.data.error,
            errorNote: partialNote,
            endedAt: parseTs(event.ts),
            steps: currentStep,
            rawUsage: event.data.usage,
          }),
        }
        break
      }
      default:
        break
    }
  }

  for (const event of compactions) {
    const note = compactionNote(
      asNumber(event.data.before_chars) ?? 0,
      asNumber(event.data.after_chars) ?? 0,
      -1,
    )
    const start = asNumber(event.data.start_seq)
    const anchor = start === null ? undefined : bySeq.get(start)
    const at = anchor ? items.indexOf(anchor) : -1
    // 注记落在哪一轮：跟着被它盖住的第一条过程记录走；锚点是人说的话（不属于任何一轮）
    // 或找不到锚点时，就让它独立成一条分隔条，别把一轮过程从中间劈成两段。
    if (anchor && anchor.kind !== 'user' && anchor.turn > 0) note.turn = anchor.turn
    // 找不到锚点（区间起点不是消息事件，或日志来自更早的版本）就放到末尾：
    // 位置不完美，但比"这条注记彻底消失"好。
    if (at >= 0) items.splice(at, 0, note)
    else items.push(note)
  }

  return { items, turns }
}

/** 通知帧的补充说明（悬浮可见）：提醒类通知携带的调度信息。 */
export function noticeHint(payload: NoticePayload): string | undefined {
  const parts: string[] = []
  if (payload.source) parts.push(`来源：${payload.source}`)
  if (payload.scheduled_for) parts.push(`计划 ${payload.scheduled_for}`)
  if (typeof payload.fire_count === 'number') parts.push(`第 ${payload.fire_count} 次触发`)
  if (payload.next_due_at) parts.push(`下次 ${payload.next_due_at}`)
  return parts.length > 0 ? parts.join(' · ') : undefined
}

function compactionNote(before: number, after: number, turn: number): NoteItem {
  return {
    key: uuid(),
    kind: 'note',
    turn,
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
    case 'agent/turn-start': {
      const payload = frame.data as TurnStartedPayload
      const id = payload.turn
      return {
        ...state,
        turns: { ...state.turns, [id]: makeTurn(id, 'running', Date.now()) },
        finished: false,
      }
    }
    case 'agent/step-start': {
      const payload = frame.data as StepStartedPayload
      return { ...state, turns: bumpTurn(state.turns, payload.turn, payload.step), finished: false }
    }
    case 'agent/assistant': {
      // 正文与思考已经由 `agent/chunk` 的 delta 拼好；这条只补步数与 usage，不重复落文本。
      const payload = frame.data as { turn?: number; step?: number; usage?: Usage }
      if (typeof payload.turn !== 'number') return { ...state, finished: false }
      const stepUsage = parseUsage(payload.usage)
      return {
        ...state,
        turns: stepUsage
          ? addStepUsage(
              bumpTurn(state.turns, payload.turn, payload.step ?? 0),
              payload.turn,
              stepUsage,
              Date.now(),
            )
          : bumpTurn(state.turns, payload.turn, payload.step ?? 0),
        finished: false,
      }
    }
    case 'agent/chunk': {
      const payload = frame.data as ChunkPayload
      const chunk = payload.chunk
      const turn = payload.turn
      if (chunk.type === 'text-delta' && chunk.text) {
        return {
          ...state,
          items: appendDelta(state.items, turn, 'text', chunk.text),
          turns: bumpTurn(state.turns, turn, payload.step ?? 0),
          finished: false,
        }
      }
      if (chunk.type === 'reasoning-delta' && chunk.text) {
        return {
          ...state,
          items: appendDelta(state.items, turn, 'reasoning', chunk.text),
          turns: bumpTurn(state.turns, turn, payload.step ?? 0),
          finished: false,
        }
      }
      return { ...state, finished: false }
    }
    case 'agent/tool-start': {
      const payload = frame.data as ToolStartedPayload
      // 模型开始调工具：当前这段文本已经写完了，先把"正在输出"关掉。
      return {
        items: [
          ...closeStreaming(state.items),
          toolItem({
            callId: payload.tool_call_id,
            name: payload.name,
            args: payload.arguments,
            status: 'running',
            turn: payload.turn,
          }),
        ],
        turns: bumpTurn(state.turns, payload.turn, payload.step ?? 0),
        finished: false,
      }
    }
    case 'agent/tool-finish': {
      const payload = frame.data as ToolFinishedPayload
      return {
        ...state,
        items: settleTool(state.items, payload),
        turns: bumpTurn(state.turns, payload.turn, payload.step ?? 0),
        finished: false,
      }
    }
    case 'agent/compacted': {
      const payload = frame.data as CompactedPayload
      // 必须先关掉正在流式的 assistant：否则后续 delta 会追加到这条注记后面。
      return {
        items: [
          ...closeStreaming(state.items),
          compactionNote(payload.before_chars, payload.after_chars, noteTurn(payload.turn)),
        ],
        turns: state.turns,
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
            turn: noteTurn(payload.turn),
          },
        ],
        turns: state.turns,
        finished: false,
      }
    }
    case 'agent/notice': {
      const payload = frame.data as NoticePayload
      // 命令的结果也是一条注记：它不是模型说的话，但用户必须看到它执行了。
      // 它不归任何一轮，独立留在时间线里，不然会被收进过程折叠里看不见。
      return {
        items: [
          ...closeStreaming(state.items),
          { key: uuid(), kind: 'note', text: payload.text, hint: noticeHint(payload), turn: -1 },
        ],
        turns: state.turns,
        finished: false,
      }
    }
    case 'agent/turn-end': {
      const payload = frame.data as TurnFinishedPayload
      const prev = state.turns[payload.turn] ?? makeTurn(payload.turn, 'incomplete', null)
      const meta = finalizeTurn(prev, {
        reason: payload.reason || '',
        errorRaw: payload.error,
        endedAt: Date.now(),
        steps: typeof payload.steps === 'number' ? payload.steps : 0,
        rawUsage: payload.usage,
      })
      return {
        items: closeStreaming(state.items),
        turns: { ...state.turns, [payload.turn]: meta },
        finished: true,
      }
    }
    case 'agent/llm-trace': {
      // 追踪面板通过 window 事件刷新；不进入聊天状态，也不进入模型上下文。
      if (typeof window !== 'undefined') {
        window.dispatchEvent(new CustomEvent(LLM_TRACE_EVENT, { detail: frame.data }))
      }
      return state
    }
    default:
      return state
  }
}

/**
 * 重放/刷新时没有 `turn/end` 的那一轮默认是 `incomplete`（看起来像"未完成"），
 * 只要后端确认会话仍在运行，就把它标回 `running`，让界面继续转圈、走计时。
 * 只认最后一轮尚未收尾的：历史里更早的残缺轮次保持原样。
 */
function markActiveTurnRunning(turns: Record<number, TurnMeta>): Record<number, TurnMeta> {
  let active: TurnMeta | null = null
  for (const key of Object.keys(turns)) {
    const meta = turns[Number(key)]
    if (!meta || meta.endedAt !== null) continue
    if (!active || meta.id > active.id) active = meta
  }
  if (!active || active.status !== 'incomplete') return turns
  return { ...turns, [active.id]: { ...active, status: 'running', error: '', reason: '' } }
}

function bumpTurn(
  turns: Record<number, TurnMeta>,
  id: number,
  step: number,
): Record<number, TurnMeta> {
  const prev = turns[id]
  if (!prev) return { ...turns, [id]: { ...makeTurn(id, 'running', Date.now()), steps: step } }
  const next: TurnMeta = {
    ...prev,
    status: prev.status === 'incomplete' ? 'running' : prev.status,
    steps: Math.max(prev.steps, step),
  }
  return { ...turns, [id]: next }
}

function settleOpenTurns(
  turns: Record<number, TurnMeta>,
  status: 'done' | 'error' | 'stopped',
  error?: string,
): Record<number, TurnMeta> {
  let changed = false
  const next: Record<number, TurnMeta> = { ...turns }
  for (const key of Object.keys(turns)) {
    const meta = turns[Number(key)]
    if (!meta || meta.status !== 'running') continue
    changed = true
    next[meta.id] = {
      ...meta,
      status,
      error: error ?? meta.error,
      endedAt: meta.endedAt ?? Date.now(),
      reason: meta.reason || status,
    }
  }
  return changed ? next : turns
}

function appendDelta(
  items: ChatItem[],
  turn: number,
  field: 'text' | 'reasoning',
  delta: string,
): ChatItem[] {
  const last = items[items.length - 1]
  if (last && last.kind === 'assistant' && last.streaming) {
    const next: AssistantItem =
      field === 'text'
        ? { ...last, text: last.text + delta }
        : { ...last, reasoning: last.reasoning + delta }
    return [...items.slice(0, -1), next]
  }
  return [
    ...items,
    {
      key: uuid(),
      kind: 'assistant',
      text: field === 'text' ? delta : '',
      reasoning: field === 'reasoning' ? delta : '',
      streaming: true,
      turn,
    },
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
          images: outcome.images ? toolImages(outcome.images) : item.images,
          widgets: outcome.widgets ?? item.widgets,
          value: outcome.value,
          durationMs: payload.duration_ms,
          decision: payload.decision?.kind ?? '',
        }
      : item,
  )
}

function toolImages(images: ToolImagePayload[]): ToolImage[] {
  return images
    .map((image) => ({
      path: typeof image.path === 'string' ? image.path : '',
      mediaType: image.media_type || 'image/png',
      caption: image.caption || '',
    }))
    .filter((image) => image.path.length > 0)
}

/** 把一遍性的条目按 `turn` 收成段：用户消息 / 独立的注记 / 一轮过程，供渲染顺序消费。 */
export type TimelineSegment =
  | { kind: 'user'; key: string; item: UserItem }
  | { kind: 'plain'; key: string; item: ProcessItem }
  | {
      kind: 'turn'
      key: string
      turn: number
      meta: TurnMeta
      items: ProcessItem[]
    }

export function timelineOf(state: ChatState): TimelineSegment[] {
  const segments: TimelineSegment[] = []
  const turnSegments = new Map<number, number>()
  let open: Extract<TimelineSegment, { kind: 'turn' }> | null = null
  for (const item of state.items) {
    if (item.kind === 'user') {
      open = null
      segments.push({ kind: 'user', key: item.key, item })
      continue
    }
    if (item.turn <= 0) {
      open = null
      segments.push({ kind: 'plain', key: item.key, item })
      continue
    }
    if (!open || open.turn !== item.turn) {
      const meta = state.turns[item.turn] ?? makeTurn(item.turn, 'incomplete', null)
      const position = turnSegments.get(item.turn) ?? 0
      turnSegments.set(item.turn, position + 1)
      open = {
        kind: 'turn',
        key: `turn-${item.turn}-${position}`,
        turn: item.turn,
        meta,
        items: [],
      }
      segments.push(open)
    }
    open.items.push(item)
  }
  return segments
}

export function statusOfReason(reason: string): TurnStatus {
  if (reason === 'completed') return 'done'
  if (reason === 'aborted') return 'stopped'
  if (reason === 'blocked') return 'blocked'
  if (reason === 'incomplete') return 'incomplete'
  return 'error'
}

/** 把后端各种形状的失败原因压成一句话，摘要行里放得下。 */
function errorFallback(reason: string): string {
  if (reason === 'blocked') return '被运行时拦下'
  if (reason === 'error') return '运行失败'
  return reason || '未完成'
}

export function describeTurnError(raw: JsonValue | undefined | null, fallback = ''): string {
  let text = ''
  if (typeof raw === 'string') {
    text = raw
  } else if (raw && typeof raw === 'object' && !Array.isArray(raw)) {
    const candidate = raw.message ?? raw.detail ?? raw.code
    if (typeof candidate === 'string') text = candidate
    else text = JSON.stringify(raw)
  } else if (typeof raw === 'number' || typeof raw === 'boolean') {
    text = String(raw)
  }
  text = text.trim() || fallback
  if (!text) return ''
  return text.length > 72 ? clip(text, 71) : text
}

/** 耗时口语化：不到一分钟给一位小数的秒，超过给「Xm Ys」。 */
export function formatDuration(ms: number): string {
  if (!Number.isFinite(ms) || ms < 0) return ''
  const tenths = Math.round(ms / 100)
  if (tenths < 600) return `${(tenths / 10).toFixed(1)}s`
  const minutes = Math.floor(tenths / 600)
  const seconds = Math.round((tenths - minutes * 600) / 10)
  return seconds === 60 ? `${minutes + 1}m` : `${minutes}m ${seconds}s`
}

function parseTs(ts: string): number | null {
  const value = Date.parse(ts)
  return Number.isNaN(value) ? null : value
}

// —— 从事件里抠文本：消息模型是 content 块数组，不是字符串 ——

function asMessage(raw: JsonValue | undefined): Message | null {
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return null
  const candidate = raw as unknown as Message
  return Array.isArray(candidate.content) ? candidate : null
}

type BlockOf<T extends ContentBlock['type']> = Extract<ContentBlock, { type: T }>

function blocksOf<T extends ContentBlock['type']>(
  message: Message | null,
  type: T,
): BlockOf<T>[] {
  if (!message) return []
  return message.content.filter((block): block is BlockOf<T> => block.type === type)
}

function messageText(message: Message | null): string {
  return blocksOf(message, 'text')
    .map((block) => block.text)
    .join('')
}

/**
 * 历史 `tool/result` 里的附图：`message.content` 的 `image` 块只带 `file://` URL，
 * 帧顺序与 `value.frames` 一一对应（抽帧工具按顺序 append），据此把时间戳补回 caption。
 */
function messageImages(message: Message | null, rawValue: JsonValue | undefined): ToolImage[] {
  const value = asRecord(rawValue)
  const frames = Array.isArray(value.frames) ? value.frames : []
  return blocksOf(message, 'image')
    .map((block, index) => {
      const path =
        typeof block.url === 'string' && block.url.length > 0
          ? block.url
          : block.data_base64
            ? `data:${block.media_type || 'image/png'};base64,${block.data_base64}`
            : ''
      const frame = asRecord(frames[index] as JsonValue | undefined)
      const timestamp = asNumber(frame.timestamp_s)
      const caption =
        timestamp !== null && frames.length > 0
          ? `第 ${index + 1}/${frames.length} 帧 · ${timestamp.toFixed(2)}s`
          : ''
      return { path, mediaType: block.media_type || 'image/png', caption }
    })
    .filter((image) => image.path.length > 0)
}

function messageWidgets(message: Message | null): WidgetBlock[] {
  return blocksOf(message, 'widget')
    .map((block) => ({
      type: 'widget' as const,
      format: block.format === 'html' ? ('html' as const) : ('svg' as const),
      title: typeof block.title === 'string' ? block.title : '',
      markup: typeof block.markup === 'string' ? block.markup : '',
    }))
    .filter((block) => block.markup.length > 0)
}

function messageReasoning(message: Message | null): string {
  return blocksOf(message, 'reasoning')
    .map((block) => block.text)
    .join('')
}

function asRecord(raw: JsonValue | undefined): Record<string, JsonValue> {
  return raw && typeof raw === 'object' && !Array.isArray(raw)
    ? (raw as Record<string, JsonValue>)
    : {}
}
