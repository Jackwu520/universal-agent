import { useEffect, useRef, useState } from 'react'

import { api, errorText } from '../../core/api/client'
import type { RuntimeInfo, SessionContextView, SessionMeta } from '../../core/contracts/types'
import { Icon } from '../../shared/Icon'
import { useLoader } from '../../shared/useLoader'
import { OpsEmpty, OpsError } from './OpsState'

const FEATURE_LABEL: Record<string, string> = {
  tasks: '任务聚合',
  approvals: '审批元信息',
  notices_push: '通知推送',
  notices_history: '通知历史',
  reminders: '提醒',
  memories: '记忆',
  jobs: '后台作业句柄',
  managed_jobs: '托管作业队列',
  attachments: '附件',
  multimodal_send: '多模态发送',
  subagents: '子代理',
  task_recovery: '任务恢复',
  event_replay: '事件回放',
  heartbeat: '心跳任务',
  scheduler: '统一调度',
  event_rules: '事件规则',
  proactive: '主动服务',
  task_memory: '任务记忆',
  context_2_0: 'Context 2.0',
  runtime_lifecycle: '运行时生命周期',
}

function num(value: unknown): number | null {
  return typeof value === 'number' && Number.isFinite(value) ? value : null
}

function fmtTokens(value: number | null): string {
  if (value === null) return '—'
  if (Math.abs(value) >= 1000) {
    const k = value / 1000
    return `${Math.abs(k - Math.round(k)) < 0.05 ? k.toFixed(0) : k.toFixed(1)}k`
  }
  return String(value)
}

function preview(value: unknown, max = 180): string {
  let text: string
  try {
    text = JSON.stringify(value)
  } catch {
    text = String(value)
  }
  if (!text) return '—'
  return text.length > max ? `${text.slice(0, max)}…` : text
}

interface BudgetSegment {
  key: string
  tone: 'is-used' | 'is-free' | 'is-reserve'
  label: string
  percent: number
}

interface BudgetView {
  segments: BudgetSegment[]
  detail: string[]
  measured: string | null
}

/**
 * 上下文预算条：分母是窗口。
 * 有最近一次请求的实测（token_guard.last_prompt_tokens）就画「已用 / 可用」；
 * 没有就老实画「有效输入预算 / 输出预留」，并说明还没有实测值，不编造占用。
 */
function budgetView(info: RuntimeInfo | null, context: SessionContextView | null): BudgetView {
  const budget = info?.llm_budget ?? null
  const guard = context?.token_guard ?? null
  const windowTokens = num(budget?.context_window) ?? num(guard?.context_window)
  const effective = num(budget?.effective_input_budget) ?? num(guard?.effective_input_budget)
  const reserve = num(budget?.output_reserve) ?? num(guard?.output_reserve)
  const lastUsed = num(guard?.last_prompt_tokens)
  const estimated = num(guard?.last_estimated_input)
  const pressure = guard?.context_pressure

  const segments: BudgetSegment[] = []
  if (windowTokens !== null && windowTokens > 0 && effective !== null) {
    const used = lastUsed !== null ? Math.min(Math.max(lastUsed, 0), effective) : null
    if (used !== null && used > 0) {
      segments.push({
        key: 'used',
        tone: 'is-used',
        label: `已用 ≈ ${fmtTokens(used)}`,
        percent: (used / windowTokens) * 100,
      })
    }
    const free = effective - (used ?? 0)
    if (free > 0) {
      segments.push({
        key: 'free',
        tone: 'is-free',
        label: used !== null ? `可用 ≈ ${fmtTokens(free)}` : `有效输入 ${fmtTokens(effective)}`,
        percent: (free / windowTokens) * 100,
      })
    }
    if (reserve !== null && reserve > 0) {
      segments.push({
        key: 'reserve',
        tone: 'is-reserve',
        label: `输出预留 ${fmtTokens(reserve)}`,
        percent: (reserve / windowTokens) * 100,
      })
    }
  }

  const detail: string[] = []
  if (budget) {
    detail.push(`窗口 ${budget.context_window ?? '—'}`)
    detail.push(`有效输入预算 ${budget.effective_input_budget ?? '—'}`)
    detail.push(`输出预留 ${budget.output_reserve ?? '—'}`)
    detail.push(`最大输出 ${budget.max_output_tokens ?? '—'}`)
    detail.push(`安全余量 ${budget.safety_margin_tokens ?? '—'}`)
    detail.push(`来源 ${budget.source || '—'}`)
    if (budget.enabled === false) detail.push(`未启用：${budget.reason || '原因未给出'}`)
  } else if (windowTokens !== null) {
    detail.push(`窗口 ${windowTokens}`)
    if (effective !== null) detail.push(`有效输入预算 ${effective}`)
    if (reserve !== null) detail.push(`输出预留 ${reserve}`)
  }

  const bits: string[] = []
  if (lastUsed !== null) bits.push(`实测 ${lastUsed} tokens`)
  if (estimated !== null) bits.push(`估算 ${estimated} tokens`)
  if (typeof pressure === 'number' || typeof pressure === 'string') bits.push(`压力 ${String(pressure)}`)
  const measured =
    bits.length > 0
      ? `最近一次请求（最近一个顶层 Agent 的快照）：${bits.join(' · ')}`
      : '还没有实测数据：发起一轮对话后，这里显示最近一次请求的 token（快照来自最近一个顶层 Agent）。'

  return { segments, detail, measured }
}

/**
 * 运行观测 › 运行与上下文：只留两张卡。
 * 运行状态（后端 / 工作区 / 通知总线 / 能力计数与缺项）与当前会话上下文（预算条 + 压缩裁剪计数）。
 * 工具态六栏、LLM 预算原始字段、会话与任务记忆明细搬到「系统设置 › 诊断」。
 */
export function RuntimePanel({
  sessions,
  currentId,
  onOpenDiagnostics,
}: {
  sessions: SessionMeta[]
  currentId: string | null
  onOpenDiagnostics?: () => void
}) {
  const [sessionId, setSessionId] = useState(currentId ?? sessions[0]?.session_id ?? '')
  const [dismissed, setDismissed] = useState(false)

  const infoLoader = useLoader(async () => api.runtimeInfo())
  const info = infoLoader.data ?? null

  const sessionLoader = useLoader(async () => (sessionId ? api.sessionContext(sessionId) : null))
  const context = sessionLoader.data ?? null
  const loading = sessionLoader.loading

  useEffect(() => {
    if (currentId && !sessionId) setSessionId(currentId)
  }, [currentId, sessionId])

  // useLoader 挂载时已按初始 sessionId 取过一次，这里只在切换会话时重载。
  const lastSessionId = useRef(sessionId)
  useEffect(() => {
    if (lastSessionId.current === sessionId) return
    lastSessionId.current = sessionId
    if (sessionId) void sessionLoader.reload()
  }, [sessionId, sessionLoader.reload])

  const error = infoLoader.error ?? sessionLoader.error
  useEffect(() => setDismissed(false), [error])

  const refreshAll = async () => {
    await infoLoader.reload()
    if (sessionId) await sessionLoader.reload()
  }

  const features = info ? Object.entries(info.features) : []
  const missing = features.filter(([, enabled]) => !enabled)
  const enabledCount = features.length - missing.length
  const view = budgetView(info, context)

  return (
    <div className="ops__pane">
      <OpsError
        error={!dismissed && error ? errorText(error) : null}
        onDismiss={() => setDismissed(false)}
      />
      <div className="runtime-cards">
        <section className="ops__section" aria-label="运行状态">
          <div className="runtime-card__head">
            <h3 className="ops__h3">
              <Icon name="panel" size={14} /> 运行状态
            </h3>
            <span className="ops__spacer" />
            {onOpenDiagnostics && (
              <button
                type="button"
                className="btn btn--ghost btn--tiny"
                onClick={onOpenDiagnostics}
              >
                诊断明细
                <Icon name="chevronRight" size={12} />
              </button>
            )}
            <button
              type="button"
              className="btn btn--ghost btn--tiny"
              onClick={() => void refreshAll()}
            >
              <Icon name="refresh" size={12} />
              刷新
            </button>
          </div>
          <div className="ops__toolbar">
            <span className="taskpill taskpill--info">
              后端 {info?.backend === 'ua-2' ? 'UA-2 候选' : info ? 'main' : '读取中'}
            </span>
            <span className="ops__meta">工作区 {info?.workspace || '—'}</span>
            <span className="ops__meta">
              通知总线 {info?.notice_bus ? '已装配' : info ? '未装配' : '—'}
            </span>
          </div>
          {info ? (
            <>
              <div className="runtime-cap">
                <span className="runtime-cap__num">
                  {enabledCount}
                  <small> / {features.length} 项能力可用</small>
                </span>
                {missing.length > 0 ? (
                  <span className="ops__features">
                    {missing.map(([key]) => (
                      <span key={key} className="ops__feature runtime-cap__missing" title={key}>
                        {FEATURE_LABEL[key] ?? key}
                      </span>
                    ))}
                  </span>
                ) : (
                  <span className="ops__meta">没有缺失能力</span>
                )}
              </div>
              <details className="runtime-more">
                <summary>查看全部 {features.length} 项能力</summary>
                <span className="ops__features">
                  {features.map(([key, enabled]) => (
                    <span
                      key={key}
                      className={`ops__feature${enabled ? ' is-on' : ''}`}
                      title={key}
                    >
                      {FEATURE_LABEL[key] ?? key}：{enabled ? '可用' : '不可用'}
                    </span>
                  ))}
                </span>
              </details>
            </>
          ) : (
            <p className="ops__hint">
              {infoLoader.loading ? '正在读取运行信息…' : '运行信息不可用。'}
            </p>
          )}
        </section>

        <section className="ops__section" aria-label="当前会话上下文">
          <div className="runtime-card__head">
            <h3 className="ops__h3">
              <Icon name="message" size={14} /> 当前会话上下文
            </h3>
            <span className="ops__spacer" />
          </div>
          <div className="ops__toolbar">
            <select
              className="field__input ops__select"
              value={sessionId}
              onChange={(event) => setSessionId(event.target.value)}
              aria-label="选择会话"
            >
              <option value="">选择会话</option>
              {sessions.map((item) => (
                <option key={item.session_id} value={item.session_id}>
                  {item.title || '未命名会话'} · {item.session_id}
                </option>
              ))}
            </select>
            <button
              type="button"
              className="btn btn--ghost btn--tiny"
              onClick={() => {
                if (sessionId) void sessionLoader.reload()
              }}
              disabled={!sessionId || loading}
            >
              加载
            </button>
          </div>
          {!sessionId && <OpsEmpty>选择会话后查看该会话的上下文开销。</OpsEmpty>}
          {sessionId && loading && <OpsEmpty>正在读取会话上下文…</OpsEmpty>}
          {sessionId && !loading && !context && !error && (
            <OpsEmpty>这个会话还没有上下文记录。</OpsEmpty>
          )}
          {context && (
            <>
              <div className="ops__toolbar">
                <span className={`taskpill${context.context_2_0 ? ' taskpill--info' : ''}`}>
                  Context 2.0 {context.context_2_0 ? '启用' : '未启用'}
                </span>
                <span className="ops__meta">
                  动态上下文 {context.context_dynamic ? '启用' : '未启用'}
                </span>
                <span className="ops__meta">召回 {context.context_recall ? '启用' : '未启用'}</span>
              </div>
              {view.segments.length > 0 && (
                <div className="runtime-budget">
                  <div
                    className="runtime-budget__bar"
                    role="img"
                    aria-label={view.segments.map((seg) => seg.label).join('，')}
                  >
                    {view.segments.map((seg) => (
                      <i
                        key={seg.key}
                        className={seg.tone}
                        style={{ width: `${Math.max(Math.min(seg.percent, 100), 0)}%` }}
                      />
                    ))}
                  </div>
                  <div className="runtime-budget__legend">
                    {view.segments.map((seg) => (
                      <span key={seg.key}>
                        <i className={seg.tone} aria-hidden="true" />
                        {seg.label}
                      </span>
                    ))}
                  </div>
                </div>
              )}
              {view.detail.length > 0 && <p className="ops__hint">{view.detail.join(' · ')}</p>}
              {view.measured && <p className="ops__hint">{view.measured}</p>}
              <p className="ops__hint">
                压缩 {context.compactions.length} 次 · 裁剪 {context.trims.length} 次 · 诊断{' '}
                {context.diagnostics.length} 条
              </p>
              {(context.compactions.length > 0 ||
                context.trims.length > 0 ||
                context.diagnostics.length > 0) && (
                <details className="runtime-more">
                  <summary>查看最近事件</summary>
                  <ul className="ops__list">
                    {context.compactions.slice(-3).map((row, index) => (
                      <li
                        key={`c-${String(row.seq ?? index)}`}
                        className="ops__card ops__card--row"
                      >
                        <span className="tag">压缩</span>
                        <code className="ops__code ops__code--inline">{preview(row)}</code>
                      </li>
                    ))}
                    {context.trims.slice(-3).map((row, index) => (
                      <li
                        key={`t-${String(row.seq ?? index)}`}
                        className="ops__card ops__card--row"
                      >
                        <span className="tag">裁剪</span>
                        <code className="ops__code ops__code--inline">{preview(row)}</code>
                      </li>
                    ))}
                    {context.diagnostics.slice(-3).map((row, index) => (
                      <li
                        key={`d-${String(row.seq ?? index)}`}
                        className="ops__card ops__card--row"
                      >
                        <span className="tag">诊断</span>
                        <code className="ops__code ops__code--inline">{preview(row)}</code>
                      </li>
                    ))}
                  </ul>
                </details>
              )}
            </>
          )}
        </section>
      </div>
    </div>
  )
}
