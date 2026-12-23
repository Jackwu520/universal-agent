import { useCallback, useEffect, useRef, useState } from 'react'

import { api } from '../../core/api/client'
import type { LlmTraceDetail, Usage } from '../../core/contracts/types'
import { Icon } from '../../shared/Icon'
import { cacheHitRate, formatTokenCount } from '../../shared/usage'

interface ContextUsageProps {
  sessionId: string
  turn: number | null
  usage: Usage
  /** 最近一次请求的 prompt token（未命中输入 + 缓存命中）。 */
  contextTokens: number
  /** 会话正在运行：按钮上带一点呼吸，表示数值还会涨。 */
  running: boolean
  /** 当前会话实际生效的上下文窗口（外层按会话绑定的模型算好）；undefined = 自己读默认设置。 */
  windowTokens?: number | null
}

interface Group {
  key: string
  label: string
  color: string
  categories: string[]
  tokens: number
}

/** 把 trace 的细分分类并成截图那样的一眼能读的几组。 */
const GROUPS: Array<Omit<Group, 'tokens'>> = [
  {
    key: 'system',
    label: '系统提示词',
    color: 'var(--moss)',
    categories: ['system_rules', 'strategy_hint', 'agents_md', 'current_task'],
  },
  {
    key: 'tools',
    label: '工具及子智能体',
    color: 'var(--ok)',
    categories: ['tool_definitions'],
  },
  {
    key: 'messages',
    label: '对话消息',
    color: 'var(--amber)',
    categories: [
      'history_summary',
      'long_term_memory',
      'experience',
      'user_input',
      'attachments',
      'tool_results',
      'tool_arguments',
    ],
  },
  { key: 'skills', label: '技能', color: 'var(--seal)', categories: ['skill'] },
]

const KNOWN = new Set(GROUPS.flatMap((group) => group.categories))

function groupContext(detail: LlmTraceDetail | null): Group[] {
  if (!detail) return []
  const byCategory = new Map<string, number>()
  for (const row of detail.context ?? []) {
    byCategory.set(row.category, (byCategory.get(row.category) ?? 0) + (row.tokens_estimate ?? 0))
  }
  const groups = GROUPS.map((group) => ({
    ...group,
    tokens: group.categories.reduce((sum, category) => sum + (byCategory.get(category) ?? 0), 0),
  }))
  const other = [...byCategory.entries()]
    .filter(([category]) => !KNOWN.has(category))
    .reduce((sum, [, tokens]) => sum + tokens, 0)
  if (other > 0) {
    groups.push({ key: 'other', label: '其他', color: 'var(--ink-3)', categories: [], tokens: other })
  }
  return groups.filter((group) => group.tokens > 0)
}

/**
 * 页眉里的「上下文」入口：点开就是上下文用量卡（占比、分段条、分类明细），
 * 并把**本轮**的缓存命中量单列出来。数据来源都是现成的只读接口：
 * `/settings` 拿上下文窗口，`/llm-trace` 拿最近一次请求的分类估算，
 * 每轮用量来自会话事件里的 assistant/message usage（前端已累计在 TurnMeta 上）。
 */
export function ContextUsage({
  sessionId,
  turn,
  usage,
  contextTokens,
  running,
  windowTokens: windowTokensProp,
}: ContextUsageProps) {
  const [open, setOpen] = useState(false)
  const [fallbackWindow, setFallbackWindow] = useState<number | null>(null)
  const windowTokens = windowTokensProp !== undefined ? windowTokensProp : fallbackWindow
  const [detail, setDetail] = useState<LlmTraceDetail | null>(null)
  const [loadingBreakdown, setLoadingBreakdown] = useState(false)
  const rootRef = useRef<HTMLDivElement | null>(null)

  // 窗口由外层按会话绑定的模型给出时不自己读；缺失时才回退到 /settings 的默认模型口径。
  useEffect(() => {
    if (windowTokensProp !== undefined) return
    let cancelled = false
    api
      .settings()
      .then((settings) => {
        if (cancelled) return
        const window =
          settings.llm_budget?.context_window ?? settings.token_guard?.context_window ?? null
        setFallbackWindow(typeof window === 'number' && window > 0 ? window : null)
      })
      .catch(() => undefined)
    return () => {
      cancelled = true
    }
  }, [windowTokensProp])

  // 只有打开卡片才拉 trace 分类明细；轮次变了（或还开着）就重取最近一次请求。
  useEffect(() => {
    if (!open) return
    let cancelled = false
    setLoadingBreakdown(true)
    const load = async () => {
      try {
        const list = await api.llmTraceRequests(
          turn && turn > 0
            ? { session_id: sessionId, turn_id: turn, limit: 1 }
            : { session_id: sessionId, limit: 1 },
        )
        const latest = list.items[0]
        if (!latest) {
          if (!cancelled) setDetail(null)
          return
        }
        const full = await api.llmTraceDetail(latest.request_id)
        if (!cancelled) setDetail(full)
      } catch {
        if (!cancelled) setDetail(null)
      } finally {
        if (!cancelled) setLoadingBreakdown(false)
      }
    }
    void load()
    return () => {
      cancelled = true
    }
  }, [open, sessionId, turn, contextTokens])

  // 点外面或按 Esc 收起浮层。
  useEffect(() => {
    if (!open) return
    const onDown = (event: MouseEvent) => {
      if (rootRef.current && !rootRef.current.contains(event.target as Node)) setOpen(false)
    }
    const onKey = (event: KeyboardEvent) => {
      if (event.key === 'Escape') setOpen(false)
    }
    document.addEventListener('mousedown', onDown)
    document.addEventListener('keydown', onKey)
    return () => {
      document.removeEventListener('mousedown', onDown)
      document.removeEventListener('keydown', onKey)
    }
  }, [open])

  const toggle = useCallback(() => setOpen((prev) => !prev), [])

  const used = Math.max(0, contextTokens)
  const percent = windowTokens && windowTokens > 0 ? Math.min(100, (used / windowTokens) * 100) : null
  const groups = groupContext(detail)
  const breakdownTotal = groups.reduce((sum, group) => sum + group.tokens, 0)
  const barTotal = windowTokens && windowTokens > 0 ? windowTokens : Math.max(used, breakdownTotal, 1)
  const prompt = usage.input_tokens + usage.cache_read_tokens
  const hitRate = cacheHitRate(usage)

  return (
    <div className="ctxusage" ref={rootRef}>
      <button
        type="button"
        className={`ctxusage__btn${open ? ' is-on' : ''}${running ? ' is-running' : ''}`}
        onClick={toggle}
        aria-expanded={open}
        aria-haspopup="dialog"
        title="查看上下文用量与每轮缓存命中"
      >
        <Icon name="panel" size={12} />
        <span>上下文</span>
        {percent !== null && <b>{percent < 10 ? percent.toFixed(1) : Math.round(percent)}%</b>}
      </button>

      {open && (
        <div className="ctxpop" role="dialog" aria-label="上下文用量">
          <div className="ctxpop__head">
            <span>上下文用量</span>
            <button type="button" className="ctxpop__close" onClick={() => setOpen(false)} aria-label="关闭">
              <Icon name="x" size={13} />
            </button>
          </div>

          <div className="ctxpop__hero">
            <b>{percent !== null ? `${percent.toFixed(1)}%` : '—'}</b>
            <span>
              已使用 {formatTokenCount(used)}
              {windowTokens ? ` / ${formatTokenCount(windowTokens)}` : ''}
              {used > 0 ? ' tok' : ''}
            </span>
          </div>

          <div className="ctxpop__bar" aria-hidden="true">
            {groups.length > 0
              ? groups.map((group) => (
                  <span
                    key={group.key}
                    style={{
                      width: `${Math.min(100, (group.tokens / barTotal) * 100)}%`,
                      background: group.color,
                    }}
                  />
                ))
              : used > 0 && (
                  <span style={{ width: `${Math.min(100, (used / barTotal) * 100)}%`, background: 'var(--moss)' }} />
                )}
          </div>

          {groups.length > 0 ? (
            <ul className="ctxpop__rows">
              {groups.map((group) => (
                <li key={group.key} title={`${formatTokenCount(group.tokens)} tok（估算）`}>
                  <span className="ctxpop__dot" style={{ background: group.color }} />
                  <span className="ctxpop__label">{group.label}</span>
                  <span className="ctxpop__pct">
                    {windowTokens
                      ? `${((group.tokens / windowTokens) * 100).toFixed(1)}%`
                      : `${formatTokenCount(group.tokens)} tok`}
                  </span>
                </li>
              ))}
            </ul>
          ) : (
            <p className="ctxpop__hint">
              {loadingBreakdown ? '正在读取上下文分类…' : '分类明细暂不可用（只显示总量与缓存命中）。'}
            </p>
          )}

          <div className="ctxpop__cache">
            <div className="ctxpop__cachehead">
              <span>本轮缓存命中</span>
              {turn ? <em>第 {turn} 轮</em> : null}
            </div>
            <div className="ctxpop__cachehero">
              <b>{formatTokenCount(usage.cache_read_tokens)}</b>
              <span>tok{hitRate !== null ? ` · 命中率 ${hitRate.toFixed(1)}%` : ''}</span>
            </div>
            <dl className="ctxpop__grid">
              <dt>未命中输入</dt>
              <dd>{formatTokenCount(usage.input_tokens)} tok</dd>
              <dt>缓存写入</dt>
              <dd>{formatTokenCount(usage.cache_write_tokens)} tok</dd>
              <dt>输出</dt>
              <dd>{formatTokenCount(usage.output_tokens)} tok</dd>
              <dt>本轮 prompt</dt>
              <dd>{formatTokenCount(prompt)} tok</dd>
            </dl>
          </div>

          <p className="ctxpop__foot">
            占比按最近一次请求的 prompt token 与上下文窗口计算；分类为估算值。
          </p>
        </div>
      )}
    </div>
  )
}
