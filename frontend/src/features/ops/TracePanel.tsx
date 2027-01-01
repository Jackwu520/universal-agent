import { useCallback, useEffect, useRef, useState } from 'react'

import { api, errorText, toApiError } from '../../core/api/client'
import type {
  LlmContextEvent,
  LlmContextEvents,
  LlmTraceDetail,
  LlmTraceDiff,
  LlmTraceStatus,
  LlmTraceSummary,
} from '../../core/contracts/types'
import { LLM_TRACE_EVENT } from '../../shared/bus'
import { formatBytes } from '../../shared/format'
import { partText } from '../../shared/messageText'
import { copyText } from '../../shared/useCopy'
import { useLoader } from '../../shared/useLoader'

type DetailTab = 'context' | 'raw' | 'response' | 'diff'

const ROLE_OPTIONS = [
  { value: '', label: '全部身份' },
  { value: 'primary', label: '主代理' },
  { value: 'subagent', label: '子代理' },
]

function shortId(value: string): string {
  return value.length > 18 ? `${value.slice(0, 12)}…${value.slice(-6)}` : value
}

function formatMs(value: number | null | undefined): string {
  if (value === null || value === undefined) return '—'
  return value >= 1000 ? `${(value / 1000).toFixed(2)}s` : `${value}ms`
}

function statusClass(status: string): string {
  return status === 'ok' ? 'is-ok' : status === 'error' ? 'is-error' : 'is-warn'
}

function ctxEventKindLabel(kind: LlmContextEvent['kind']): string {
  return kind === 'compaction'
    ? '历史压缩'
    : kind === 'context_trimmed'
      ? '历史裁剪'
      : '单条结果治理'
}

function ctxEventDetail(event: LlmContextEvent): string {
  const s = event.summary
  const num = (value: unknown): string => (typeof value === 'number' ? String(value) : '—')
  const text = (value: unknown): string => (value == null ? '—' : String(value))
  if (event.kind === 'compaction') {
    const parts = [`覆盖 seq ${num(s.start_seq)}–${num(s.end_seq)}`, `字符 ${num(s.before_chars)}→${num(s.after_chars)}`]
    if (s.model != null) parts.push(`模型 ${text(s.model)}`)
    if (s.degraded === true) parts.push('降级摘要')
    return parts.join(' · ')
  }
  if (event.kind === 'context_trimmed') {
    const parts = [`省略 ${num(s.units)} 组（约 ${num(s.before_chars)} 字）`]
    if (s.reason != null) parts.push(`原因 ${text(s.reason)}`)
    return parts.join(' · ')
  }
  return `策略 ${text(s.strategy)} · 原文 ${num(s.original_chars)} 字 → 显示 ${num(s.shown_chars)} 字（省略 ${num(s.omitted_chars)}）`
}

/** 会话日志写下的压缩摘要消息固定以这个前缀开头（user 角色），
 *  与后端 llm_trace.classify_context / session log 的识别口径逐字一致。 */
const SUMMARY_MARK = '【上下文已压缩】'

/** 压缩摘要原文只取 text 部件，避免图片/未知部件的占位混入摘要展示。 */
function summaryText(content: unknown): string {
  if (typeof content === 'string') return content
  if (Array.isArray(content)) {
    return content
      .filter(
        (part) =>
          part && typeof part === 'object' && (part as Record<string, unknown>).type === 'text',
      )
      .map(partText)
      .filter((text) => text.length > 0)
      .join('\n')
  }
  return ''
}

/** 追踪快照的 request.messages 存的是发往 Provider 的完整脱敏消息，
 *  从这里抽出压缩摘要原文，供「上下文分类」面板直接查看。 */
function extractSummaries(request: Record<string, unknown>): string[] {
  const messages = request.messages
  if (!Array.isArray(messages)) return []
  const found: string[] = []
  for (const item of messages) {
    if (!item || typeof item !== 'object') continue
    const message = item as { role?: unknown; content?: unknown }
    if (message.role !== 'user') continue
    const text = summaryText(message.content)
    if (text.startsWith(SUMMARY_MARK)) found.push(text)
  }
  return found
}

/**
 * 模型请求追踪：直接读取最终发往 Provider 的请求快照。
 * 列表与详情分开取，大上下文按选择加载；实时只订阅现有 SSE 转发出来的 window 事件。
 */
export function TracePanel({ currentId }: { currentId: string | null }) {
  const [role, setRole] = useState('')
  const [turn, setTurn] = useState('')
  const [step, setStep] = useState('')
  const [offset, setOffset] = useState(0)
  const [selected, setSelected] = useState<LlmTraceDetail | null>(null)
  const [tab, setTab] = useState<DetailTab>('context')
  const [diff, setDiff] = useState<LlmTraceDiff | null>(null)
  const [showSummary, setShowSummary] = useState(false)
  const [ctxEvents, setCtxEvents] = useState<LlmContextEvents | null>(null)
  const [error, setError] = useState('')
  const [tick, setTick] = useState(0)
  const loadedOnce = useRef(false)

  const limit = 20

  const {
    data,
    loading,
    error: loadError,
    reload: load,
  } = useLoader(async () => {
    const [nextStatus, page] = await Promise.all([
      api.llmTraceStatus(),
      api.llmTraceRequests({
        session_id: currentId ?? undefined,
        role: role || undefined,
        turn_id: turn ? Number(turn) : undefined,
        step_id: step ? Number(step) : undefined,
        limit,
        offset,
      }),
    ])
    return { status: nextStatus, rows: page.items, total: page.total }
  })
  const status: LlmTraceStatus | null = data?.status ?? null
  const rows: LlmTraceSummary[] = data?.rows ?? []
  const total = data?.total ?? 0

  // useLoader 已在挂载时取过一次，这里只在筛选、翻页或 SSE 触发时重载。
  useEffect(() => {
    if (!loadedOnce.current) {
      loadedOnce.current = true
      return
    }
    void load()
  }, [currentId, role, turn, step, offset, tick, load])

  const shownError = error || (loadError ? errorText(loadError) : '')

  useEffect(() => {
    const refresh = () => setTick((value) => value + 1)
    window.addEventListener(LLM_TRACE_EVENT, refresh)
    return () => window.removeEventListener(LLM_TRACE_EVENT, refresh)
  }, [])

  const openDetail = useCallback(async (requestId: string) => {
    setError('')
    try {
      const detail = await api.llmTraceDetail(requestId)
      // 上下文事件缺失（旧后端/端点不可用）不阻塞详情展示，事件区显示「未知」。
      const events = await api.llmTraceContextEvents(requestId).catch(() => null)
      setSelected(detail)
      setCtxEvents(events)
      setTab('context')
      setDiff(null)
      setShowSummary(false)
    } catch (err) {
      setError(errorText(err))
    }
  }, [])

  const loadDiff = useCallback(async () => {
    if (!selected || rows.length < 2) return
    const index = rows.findIndex((row) => row.request_id === selected.request_id)
    const before = rows[index + 1]
    if (!before) {
      setError('没有更早的相邻请求可对比')
      return
    }
    try {
      setDiff(await api.llmTraceCompare(before.request_id, selected.request_id))
      setTab('diff')
    } catch (err) {
      setError(errorText(err))
    }
  }, [selected, rows])

  const exportTrace = useCallback(async () => {
    setError('')
    try {
      const query = currentId ? `?session_id=${encodeURIComponent(currentId)}` : ''
      const response = await fetch(`/llm-trace/export${query}`)
      if (!response.ok) throw await toApiError(response)
      const blob = await response.blob()
      const url = URL.createObjectURL(blob)
      const link = document.createElement('a')
      link.href = url
      link.download = 'llm-trace.json'
      link.click()
      URL.revokeObjectURL(url)
    } catch (err) {
      setError(errorText(err))
    }
  }, [currentId])

  const copyRaw = useCallback(async () => {
    if (!selected) return
    try {
      const response = await fetch(
        `/llm-trace/requests/${encodeURIComponent(selected.request_id)}/raw`,
      )
      if (!response.ok) throw await toApiError(response)
      const text = await response.text()
      const ok = await copyText(text)
      if (!ok) setError('写入剪贴板失败')
    } catch (err) {
      setError(errorText(err))
    }
  }, [selected])

  const summaries = selected ? extractSummaries(selected.request) : []

  return (
    <div className="trace">
      <header className="ops__hint">
        {status?.enabled ? (
          <>
            追踪已开启 · 记录 {status.records}/{status.max_records} · 保留 {status.retention_days} 天 ·
            <code>{status.path}</code>
          </>
        ) : status ? (
          <>追踪未开启：设置 <code>UA_LLM_TRACE=1</code> 后重启后端。当前 Agent 执行不受影响。</>
        ) : shownError ? (
          <>
            管理面未连通（{shownError}）——追踪数据可能仍在记录，只是这个窗口没有有效管理会话。
            关闭本窗口后重新运行 start.bat，新窗口会自动换发管理凭据。
          </>
        ) : (
          <>正在读取追踪状态…</>
        )}
      </header>
      <div className="ops__tools">
        <select value={role} onChange={(event) => { setRole(event.target.value); setOffset(0) }}>
          {ROLE_OPTIONS.map((item) => (
            <option key={item.value} value={item.value}>{item.label}</option>
          ))}
        </select>
        <input
          aria-label="轮次"
          placeholder="轮次"
          value={turn}
          onChange={(event) => { setTurn(event.target.value); setOffset(0) }}
        />
        <input
          aria-label="步骤"
          placeholder="步骤"
          value={step}
          onChange={(event) => { setStep(event.target.value); setOffset(0) }}
        />
        <button type="button" onClick={() => void load()} disabled={loading}>刷新</button>
        <button type="button" onClick={() => void exportTrace()}>导出脱敏 JSON</button>
      </div>
      {shownError && <p className="ops__error">{shownError}</p>}

      <div className="trace__layout">
        <section className="trace__list" aria-label="请求列表">
          {rows.map((row) => (
            <button
              key={row.request_id}
              type="button"
              className={`trace__row${selected?.request_id === row.request_id ? ' is-on' : ''}`}
              onClick={() => void openDetail(row.request_id)}
            >
              <span className="trace__rowTop">
                <b>{shortId(row.request_id)}</b>
                <span className={statusClass(row.status)}>{row.status}</span>
              </span>
              <span className="trace__rowMeta">
                {row.agent_role} · 轮{row.turn_id ?? '—'} 步{row.step_id ?? '—'} · {row.model}
              </span>
              <span className="trace__rowMeta">
                {formatMs(row.duration_ms)} · 估算(文本) {row.estimated_input_tokens} tok · 实际{' '}
                {row.input_tokens}+{row.output_tokens} tok
                {row.cache_read_tokens > 0 && ` · 缓存读 ${row.cache_read_tokens} tok`} · 工具{' '}
                {row.tool_calls}
                {row.tool_names && row.tool_names.length > 0 && `：${row.tool_names.join('、')}`}
              </span>
            </button>
          ))}
          {!loading && rows.length === 0 && <p className="ops__hint">当前会话还没有请求记录。</p>}
          <div className="trace__pager">
            <button type="button" disabled={offset === 0} onClick={() => setOffset(Math.max(0, offset - limit))}>
              上一页
            </button>
            <span>{offset + 1}–{Math.min(offset + limit, total)} / {total}</span>
            <button
              type="button"
              disabled={offset + limit >= total}
              onClick={() => setOffset(offset + limit)}
            >
              下一页
            </button>
          </div>
        </section>

        <section className="trace__detail" aria-label="请求详情">
          {!selected && <p className="ops__hint">选择左侧请求查看完整上下文。</p>}
          {selected && (
            <>
              <div className="ops__tools">
                <button type="button" className={tab === 'context' ? 'is-on' : ''} onClick={() => setTab('context')}>上下文分类</button>
                <button type="button" className={tab === 'raw' ? 'is-on' : ''} onClick={() => setTab('raw')}>原始请求</button>
                <button type="button" className={tab === 'response' ? 'is-on' : ''} onClick={() => setTab('response')}>响应</button>
                <button type="button" onClick={() => void loadDiff()}>与上一请求对比</button>
                <button type="button" onClick={() => void copyRaw()}>复制脱敏 JSON</button>
              </div>
              <dl className="ops__grid">
                <dt>request_id</dt><dd className="ops__mono">{selected.request_id}</dd>
                <dt>父子会话</dt><dd>{selected.parent_session_id ?? '主会话'}</dd>
                <dt>任务</dt><dd>{selected.task_id ?? '—'}</dd>
                <dt>重试</dt><dd>第 {selected.attempt} 次 · 组 {selected.retry_group ?? '—'}</dd>
                <dt>首 Token</dt><dd>{formatMs(selected.first_token_ms)}</dd>
                <dt>错误</dt><dd>{selected.error ? `${selected.error.code}: ${selected.error.message}` : '无'}</dd>
              </dl>

              {tab === 'context' && (
                <>
                  <table className="trace__table">
                    <thead>
                      <tr><th>来源</th><th>字符</th><th>Token 估算</th><th>来源明细</th></tr>
                    </thead>
                    <tbody>
                      {selected.context.map((row) => (
                        <tr key={row.category}>
                          <td>{row.label}</td>
                          <td>{row.chars}</td>
                          <td>{row.tokens_estimate}（估算）</td>
                          <td className="ops__mono">{row.sources.join('、') || '—'}</td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                  {summaries.length > 0 && (
                    <div className="trace__summary">
                      <p className="ops__hint">
                        本请求含 {summaries.length} 份压缩摘要：更早的对话原文被折叠为以下内容（原始消息仍留存在会话日志里）。
                      </p>
                      <button
                        type="button"
                        className={showSummary ? 'is-on' : ''}
                        onClick={() => setShowSummary((value) => !value)}
                      >
                        {showSummary ? '收起摘要原文' : '查看摘要原文'}
                      </button>
                      {showSummary &&
                        summaries.map((text, index) => (
                          <pre key={index} className="trace__pre">{text}</pre>
                        ))}
                    </div>
                  )}
                  <div className="trace__ctxevents">
                    <p className="ops__hint">
                      {ctxEvents
                        ? `图片开销：${ctxEvents.image_count > 0 ? `${formatBytes(ctxEvents.image_bytes_total)}（${ctxEvents.image_count} 张，未计入左侧估算）` : '本请求无图片附件'}`
                        : '上下文事件：未知（后端未返回，可能是旧版服务）'}
                    </p>
                    {ctxEvents && ctxEvents.session_log_error && (
                      <p className="ops__hint">会话日志读取失败（{ctxEvents.session_log_error}）——事件列表不可用，不猜测。</p>
                    )}
                    {ctxEvents && !ctxEvents.session_log_error && ctxEvents.events.length === 0 && (
                      <p className="ops__hint">本会话没有压缩、裁剪或单条治理事件——两次请求之间历史消息原样保留。</p>
                    )}
                    {ctxEvents && ctxEvents.events.length > 0 && (
                      <table className="trace__table">
                        <thead>
                          <tr><th>#seq</th><th>事件</th><th>详情</th><th>时点</th></tr>
                        </thead>
                        <tbody>
                          {ctxEvents.events.map((event) => (
                            <tr key={`${event.kind}-${event.seq}`}>
                              <td className="ops__mono">{event.seq}</td>
                              <td>{ctxEventKindLabel(event.kind)}</td>
                              <td>{ctxEventDetail(event)}</td>
                              <td>{event.before_request ? '本请求前' : '本请求后'}</td>
                            </tr>
                          ))}
                        </tbody>
                      </table>
                    )}
                  </div>
                </>
              )}
              {tab === 'raw' && (
                <pre className="trace__pre">{JSON.stringify(selected.request, null, 2)}</pre>
              )}
              {tab === 'response' && (
                <>
                  <h4>思考过程</h4>
                  <pre className="trace__pre">{selected.response.reasoning || '（无）'}</pre>
                  <h4>返回文本</h4>
                  <pre className="trace__pre">{selected.response.text || '（空）'}</pre>
                  <h4>工具调用</h4>
                  <pre className="trace__pre">{JSON.stringify(selected.response.tool_calls, null, 2)}</pre>
                  <p className="ops__hint">
                    结束原因：{selected.response.finish_reason ?? '—'} · Provider 实际用量：
                    {JSON.stringify(selected.tokens.provider)}
                  </p>
                </>
              )}
              {tab === 'diff' && diff && (
                <>
                  <p className="ops__hint">{diff.note}</p>
                  <table className="trace__table">
                    <thead><tr><th>来源</th><th>字符变化</th><th>Token 变化（估算）</th></tr></thead>
                    <tbody>
                      {diff.categories.map((row) => (
                        <tr key={row.category}>
                          <td>{row.label}</td>
                          <td>{row.chars_before} → {row.chars_after}</td>
                          <td>{row.tokens_before} → {row.tokens_after}</td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                  <p className="ops__hint">
                    消息 {diff.messages.before} → {diff.messages.after} · 新增工具：
                    {diff.tools_added.join('、') || '无'} · 移除工具：{diff.tools_removed.join('、') || '无'}
                  </p>
                </>
              )}
            </>
          )}
        </section>
      </div>
    </div>
  )
}
