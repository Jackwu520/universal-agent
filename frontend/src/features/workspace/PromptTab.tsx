import { useEffect, useMemo, useState } from 'react'

import { api } from '../../core/api/client'
import type { LlmTraceDetail } from '../../core/contracts/types'
import { Icon } from '../../shared/Icon'
import { formatTokenCount } from '../../shared/usage'

export interface PromptTabProps {
  /** 面板已打开且停在本页签时才拉取，收起或切走不占请求。 */
  active: boolean
  /** 轮次 / 流状态变化时触发重拉（每轮结束自动更新）。 */
  refreshKey: string
  sessionId: string | null
  streaming: boolean
  onOpenMemoryCenter?: () => void
}

type LoadState =
  | { kind: 'loading' }
  | { kind: 'ready'; detail: LlmTraceDetail | null }
  | { kind: 'unavailable' }

const ROLE_LABEL: Record<string, string> = {
  system: '系统',
  developer: '系统',
  user: '用户',
  assistant: '模型',
  tool: '工具结果',
}

/** system 分节 key → 醒目显示的中文来源名（后端 PromptPart.key 与之一一对应）。 */
const SOURCE_LABEL: Record<string, string> = {
  identity: '身份',
  rules: '工作规则',
  extra_rules: '附加约束',
  env: '运行环境',
  goal: '目标提示',
  task_state: '任务状态',
  plan: '当前计划',
  task_dynamic: '本步相关任务信息',
  drift: '运行时提醒',
  steps: '本步附加要求',
  skills: '技能目录',
  memory: '长期记忆',
  agents_md: '项目约定',
  experience: '经验提示',
  profile: '产品定位',
  task: '当前任务状态',
  tool_catalog: '工具能力目录',
}

/** 单条内容超过这个字数默认折叠，避免一次塞进几十条几千字的工具结果。 */
const LONG_TEXT = 4000
/** 折叠时保留的开头字数。 */
const CLAMP_CHARS = 600

function formatBytes(value: number): string {
  return value >= 1024 ? `${(value / 1024).toFixed(1)} KB` : `${value} B`
}

/** 文本部件原样取出；图片/未知部件只给占位说明，不猜测内容。 */
function partText(part: unknown): string {
  if (!part || typeof part !== 'object') return ''
  const row = part as Record<string, unknown>
  if (row.type === 'text') return typeof row.text === 'string' ? row.text : ''
  if (row.type === 'image_url') {
    const url = row.image_url
    const bytes =
      url && typeof url === 'object' && typeof (url as Record<string, unknown>).bytes === 'number'
        ? `，${formatBytes((url as Record<string, unknown>).bytes as number)}`
        : ''
    return `[图片${bytes}，二进制内容不在此展示]`
  }
  return `[${typeof row.type === 'string' ? row.type : '未知内容'}]`
}

function messageText(content: unknown): string {
  if (typeof content === 'string') return content
  if (Array.isArray(content)) {
    return content
      .map(partText)
      .filter((text) => text.length > 0)
      .join('\n')
  }
  return ''
}

export interface ToolCallView {
  name: string
  args: string
}

export interface PromptSectionView {
  key: string
  label: string
  text: string
  chars: number
}

export interface MessageView {
  key: string
  role: string
  roleLabel: string
  toolName: string | null
  text: string
  /** 仅 system 消息：按来源切开的各节（追踪记录里带 system_sections 时才有）。 */
  sections: PromptSectionView[]
  calls: ToolCallView[]
  chars: number
}

export interface ToolDefView {
  name: string
  description: string
  schema: string
}

export interface PromptView {
  model: string
  messages: MessageView[]
  tools: ToolDefView[]
}

/** 工具参数可能是 JSON 字符串，也可能是对象：统一成可读的缩进文本。 */
function formatArgs(raw: unknown): string {
  if (typeof raw === 'string') {
    try {
      return JSON.stringify(JSON.parse(raw), null, 2)
    } catch {
      return raw
    }
  }
  if (raw === undefined || raw === null) return '{}'
  try {
    const text = JSON.stringify(raw, null, 2)
    return text ?? String(raw)
  } catch {
    return String(raw)
  }
}

/** system 正文按追踪记录里的偏移切成「来源」分节；旧记录没有该字段时返回空数组。 */
function buildSections(text: string, raw: unknown): PromptSectionView[] {
  if (!Array.isArray(raw) || raw.length === 0) return []
  const sections: PromptSectionView[] = []
  for (const item of raw) {
    if (!item || typeof item !== 'object') continue
    const row = item as Record<string, unknown>
    const key = typeof row.key === 'string' ? row.key : ''
    const title = typeof row.title === 'string' ? row.title.trim() : ''
    const offset = typeof row.offset === 'number' ? row.offset : -1
    const chars = typeof row.chars === 'number' ? row.chars : 0
    if (!key || offset < 0 || chars <= 0 || offset >= text.length) continue
    let slice = text.slice(offset, offset + chars)
    const shortTitle = title.length > 0 && title.length <= 24
    // 短标题直接作为醒目加粗标题，正文里不再重复同一行标题；
    // 长标题（如工具能力目录带用法说明）留在正文里，避免丢掉指引。
    let label = SOURCE_LABEL[key] ?? (title || key)
    if (shortTitle) {
      label = title
      const prefix = `${title}：\n`
      if (slice.startsWith(prefix)) slice = slice.slice(prefix.length)
    } else if (!title) {
      const prefix = `${label}：\n`
      if (slice.startsWith(prefix)) slice = slice.slice(prefix.length)
    }
    if (!slice) continue
    sections.push({ key, label, text: slice, chars })
  }
  return sections
}

/** 把追踪快照里的 request.messages / request.tools 读成按发送顺序排的可渲染视图。 */
function readPrompt(detail: LlmTraceDetail): PromptView {
  const request = detail.request ?? {}
  const rawMessages: unknown[] = Array.isArray(request.messages) ? request.messages : []
  const firstSystemIndex = rawMessages.findIndex(
    (raw) =>
      raw &&
      typeof raw === 'object' &&
      (raw as Record<string, unknown>).role === 'system',
  )

  // 先建立 tool_call_id → 工具名：tool 角色的结果行本身不带工具名。
  const callNames = new Map<string, string>()
  for (const raw of rawMessages) {
    if (!raw || typeof raw !== 'object') continue
    const calls = (raw as Record<string, unknown>).tool_calls
    if (!Array.isArray(calls)) continue
    for (const call of calls) {
      if (!call || typeof call !== 'object') continue
      const row = call as Record<string, unknown>
      const fn = row.function
      if (
        typeof row.id === 'string' &&
        fn &&
        typeof fn === 'object' &&
        typeof (fn as Record<string, unknown>).name === 'string'
      ) {
        callNames.set(row.id, (fn as Record<string, unknown>).name as string)
      }
    }
  }

  const messages: MessageView[] = rawMessages.map((raw, index) => {
    const row = raw && typeof raw === 'object' ? (raw as Record<string, unknown>) : {}
    const role = typeof row.role === 'string' ? row.role : 'unknown'
    const text = messageText(row.content)
    const calls: ToolCallView[] = []
    if (Array.isArray(row.tool_calls)) {
      for (const call of row.tool_calls) {
        if (!call || typeof call !== 'object') continue
        const callRow = call as Record<string, unknown>
        const fn = callRow.function
        const fnRow = fn && typeof fn === 'object' ? (fn as Record<string, unknown>) : {}
        const name = typeof fnRow.name === 'string' ? fnRow.name : '未命名工具'
        calls.push({ name, args: formatArgs(fnRow.arguments) })
      }
    }
    let toolName: string | null = null
    if (role === 'tool') {
      const fallback = typeof row.name === 'string' && row.name ? row.name : null
      toolName =
        (typeof row.tool_call_id === 'string' ? callNames.get(row.tool_call_id) : undefined) ??
        fallback
    }
    return {
      key: `m${index}`,
      role,
      roleLabel: ROLE_LABEL[role] ?? role,
      toolName,
      text,
      sections:
        index === firstSystemIndex ? buildSections(text, detail.system_sections) : [],
      calls,
      chars: text.length,
    }
  })

  const rawTools: unknown[] = Array.isArray(request.tools) ? request.tools : []
  const tools: ToolDefView[] = rawTools.map((raw, index) => {
    const row = raw && typeof raw === 'object' ? (raw as Record<string, unknown>) : {}
    const fn =
      row.function && typeof row.function === 'object'
        ? (row.function as Record<string, unknown>)
        : row
    const name = typeof fn.name === 'string' && fn.name ? fn.name : `tool_${index + 1}`
    return {
      name,
      description: typeof fn.description === 'string' ? fn.description : '',
      schema: formatArgs(fn.parameters ?? {}),
    }
  })

  const model = typeof request.model === 'string' ? request.model : detail.model
  return { model, messages, tools }
}

/** 复制用纯文本：按消息顺序排角色、正文与工具调用，末尾附工具定义。 */
function buildPromptText(messages: MessageView[], tools: ToolDefView[]): string {
  const lines: string[] = []
  messages.forEach((message, index) => {
    const callLabel =
      message.calls.length > 0
        ? ` · 调用 ${message.calls.map((call) => call.name).join('、')}`
        : ''
    const nameLabel = message.toolName ? ` · ${message.toolName}` : ''
    lines.push(`[${index + 1}/${messages.length}] ${message.roleLabel}${nameLabel}${callLabel}`)
    if (message.text) lines.push(message.text)
    for (const call of message.calls) {
      lines.push(`—— 调用工具 ${call.name} ——`, call.args)
    }
    lines.push('')
  })
  if (tools.length > 0) {
    lines.push(`===== 工具定义（${tools.length} 个）=====`)
    for (const tool of tools) {
      lines.push(`—— ${tool.name} ——`)
      if (tool.description) lines.push(tool.description)
      lines.push(tool.schema, '')
    }
  }
  return lines.join('\n')
}

function clockLabel(date: Date): string {
  const pad = (value: number) => String(value).padStart(2, '0')
  return `${pad(date.getHours())}:${pad(date.getMinutes())}`
}

/**
 * 检视面板「模型输入」页签：只读展示本轮最后一次发给大模型的完整消息
 * （system、历史、用户输入、工具调用/结果），工具定义单独可折叠。
 * 数据来自模型请求追踪的最终请求快照，不做摘要、不拼假数据。
 */
export function PromptTab({
  active,
  refreshKey,
  sessionId,
  streaming,
  onOpenMemoryCenter,
}: PromptTabProps) {
  const [state, setState] = useState<LoadState>({ kind: 'loading' })
  const [updatedAt, setUpdatedAt] = useState<Date | null>(null)
  const [refreshing, setRefreshing] = useState(false)
  const [openLong, setOpenLong] = useState<Set<string>>(() => new Set())
  const [toolsOpen, setToolsOpen] = useState(false)
  const [copied, setCopied] = useState(false)

  useEffect(() => {
    if (!active || !sessionId) return
    let cancelled = false
    void (async () => {
      setRefreshing(true)
      setCopied(false)
      try {
        const list = await api.llmTraceRequests({ session_id: sessionId, limit: 1 })
        const latest = list?.items?.[0]
        const detail = latest ? await api.llmTraceDetail(latest.request_id) : null
        if (cancelled) return
        setState({ kind: 'ready', detail })
        setUpdatedAt(new Date())
      } catch {
        if (cancelled) return
        // 已有内容时保留旧快照，刷新失败不把整页变成报错；首次加载失败才降级。
        setState((prev) => (prev.kind === 'ready' ? prev : { kind: 'unavailable' }))
      } finally {
        if (!cancelled) setRefreshing(false)
      }
    })()
    return () => {
      cancelled = true
    }
  }, [active, sessionId, refreshKey])

  const detail = state.kind === 'ready' ? state.detail : null
  const prompt = useMemo(() => (detail ? readPrompt(detail) : null), [detail])
  const messages = prompt?.messages ?? []
  const tools = prompt?.tools ?? []
  const longKeys = messages
    .filter((message) => message.chars > LONG_TEXT)
    .map((message) => message.key)
  const allLongOpen = longKeys.length > 0 && longKeys.every((key) => openLong.has(key))
  const anyCollapsed = messages.some(
    (message) => message.chars > LONG_TEXT && !openLong.has(message.key),
  )

  const toggleLong = (key: string) => {
    setOpenLong((prev) => {
      const next = new Set(prev)
      if (next.has(key)) next.delete(key)
      else next.add(key)
      return next
    })
  }

  const handleCopy = async () => {
    if (!prompt) return
    const text = buildPromptText(prompt.messages, prompt.tools)
    try {
      await navigator.clipboard.writeText(text)
      setCopied(true)
    } catch {
      setCopied(false)
    }
  }

  const updatedLabel = updatedAt ? clockLabel(updatedAt) : null

  return (
    <div className="pv-pane" aria-busy={refreshing}>
      {!sessionId && (
        <p className="pv-empty">
          还没有当前会话。发出第一条消息后，这里会显示发给大模型的全文。
        </p>
      )}
      {/* 没有会话时 effect 不会发请求，不能一直停在骨架屏；骨架只在真正请求中展示。 */}
      {sessionId && active && state.kind === 'loading' && (
        <div className="pv-skel" aria-hidden="true">
          <i />
          <i />
          <i />
        </div>
      )}
      {state.kind === 'unavailable' && (
        <p className="pv-empty">
          全文暂不可用：请求追踪没有开启（需要 UA_LLM_TRACE=1），或者当前会话没有管理权限。
        </p>
      )}
      {state.kind === 'ready' && !detail && (
        <p className="pv-empty">
          这条会话还没发出过模型请求。发出第一条消息后，这里会显示发给大模型的全文。
        </p>
      )}
      {state.kind === 'ready' && detail && prompt && (
        <>
          <header className="pv-head">
            <div className="pv-head__row">
              <h3 className="pv-title">发给大模型的全文</h3>
              <button type="button" className="pv-copy" onClick={() => void handleCopy()}>
                <Icon name={copied ? 'check' : 'copy'} size={12} />
                {copied ? '已复制' : '复制全文'}
              </button>
            </div>
            <p className="pv-meta">
              第 {detail.turn_id ?? '—'} 轮 · 第 {detail.step_id ?? '—'} 步 · {messages.length}{' '}
              条消息
              {detail.estimated_input_tokens > 0 &&
                ` · 估算输入 ${formatTokenCount(detail.estimated_input_tokens)} tok`}
            </p>
            {(anyCollapsed || allLongOpen) && (
              <button
                type="button"
                className="pv-linkbtn"
                aria-expanded={allLongOpen}
                onClick={() => setOpenLong(allLongOpen ? new Set() : new Set(longKeys))}
              >
                {allLongOpen ? '收起长内容' : `展开全部长内容（${longKeys.length} 条）`}
              </button>
            )}
          </header>
          <ol className="pv-msgs" aria-label="发给模型的消息">
            {messages.map((message, index) => {
              const long = message.chars > LONG_TEXT
              const open = !long || openLong.has(message.key)
              return (
                <li key={message.key} className={`pv-msg pv-msg--${message.role}`}>
                  <div className="pv-msg__head">
                    <span className={`pv-role pv-role--${message.role}`}>{message.roleLabel}</span>
                    {message.toolName && (
                      <span className="pv-msg__tool mono">{message.toolName}</span>
                    )}
                    <span className="pv-msg__idx mono">#{index + 1}</span>
                    {message.sections.length > 0 && (
                      <span className="pv-msg__len mono">{message.sections.length} 个来源</span>
                    )}
                    {message.chars > 0 && (
                      <span className="pv-msg__len mono">{message.chars} 字</span>
                    )}
                  </div>
                  {message.text &&
                    (open ? (
                      message.sections.length > 0 ? (
                        <div className="pv-secs">
                          {message.sections.map((section, sectionIndex) => (
                            <section
                              key={`${section.key}-${sectionIndex}`}
                              className="pv-sec"
                              data-source={section.key}
                              aria-label={`来源：${section.label}`}
                            >
                              <div className="pv-sec__head">
                                <span className="pv-sec__dot" aria-hidden="true" />
                                <span className="pv-sec__label">{section.label}</span>
                                <span className="pv-sec__meta">
                                  <span className="pv-sec__key mono">{section.key}</span>
                                  <span className="pv-sec__len mono">{section.chars} 字</span>
                                </span>
                              </div>
                              <pre className="pv-text">{section.text}</pre>
                            </section>
                          ))}
                        </div>
                      ) : (
                        <pre className="pv-text">{message.text}</pre>
                      )
                    ) : (
                      <>
                        <pre className="pv-text pv-text--clamped">
                          {message.text.slice(0, CLAMP_CHARS)}…
                        </pre>
                        <button
                          type="button"
                          className="pv-linkbtn"
                          aria-expanded={false}
                          onClick={() => toggleLong(message.key)}
                        >
                          展开全文（{message.chars} 字）
                        </button>
                      </>
                    ))}
                  {message.calls.map((call, callIndex) => (
                    <div key={callIndex} className="pv-call">
                      <div className="pv-call__head">
                        调用工具 <b>{call.name}</b>
                      </div>
                      <pre className="pv-text pv-text--code">{call.args}</pre>
                    </div>
                  ))}
                  {open && long && (
                    <button
                      type="button"
                      className="pv-linkbtn"
                      aria-expanded
                      onClick={() => toggleLong(message.key)}
                    >
                      收起
                    </button>
                  )}
                </li>
              )
            })}
          </ol>
          {tools.length > 0 && (
            <section className="pv-tools" aria-label="工具定义">
              <button
                type="button"
                className="pv-linkbtn pv-tools__toggle"
                aria-expanded={toolsOpen}
                onClick={() => setToolsOpen((prev) => !prev)}
              >
                <Icon name="chevronDown" size={12} />
                工具定义（{tools.length} 个）
              </button>
              {toolsOpen && (
                <div className="pv-tools__body">
                  {tools.map((tool) => (
                    <div key={tool.name} className="pv-tool">
                      <div className="pv-tool__name mono">{tool.name}</div>
                      {tool.description && <p className="pv-tool__desc">{tool.description}</p>}
                      <pre className="pv-text pv-text--code">{tool.schema}</pre>
                    </div>
                  ))}
                </div>
              )}
            </section>
          )}
          <footer className="pv-foot">
            <span>只读视图 · 每轮结束自动更新</span>
            <span className="mono">
              {refreshing || !updatedLabel ? '更新中…' : `更新于 ${updatedLabel}`}
            </span>
          </footer>
          {onOpenMemoryCenter && (
            <button type="button" className="pv-linkbtn" onClick={onOpenMemoryCenter}>
              记忆管理在系统设置
              <Icon name="chevronRight" size={12} />
            </button>
          )}
          {streaming && (
            <span className="pv-sr" aria-live="polite">
              对话进行中，本轮结束后会自动刷新
            </span>
          )}
        </>
      )}
    </div>
  )
}
