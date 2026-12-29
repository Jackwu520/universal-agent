import { useEffect, useRef, useState } from 'react'

import { api, errorText } from '../../core/api/client'
import type { SessionMeta, ToolInfo } from '../../core/contracts/types'
import { Icon } from '../../shared/Icon'
import { ToolStateTags } from '../../shared/ToolStateTags'
import { useLoader } from '../../shared/useLoader'
import { OpsEmpty, OpsError, OpsNotice } from './OpsState'

function jsonPreview(value: unknown, max = 220): string {
  let text: string
  try {
    text = JSON.stringify(value)
  } catch {
    text = String(value)
  }
  if (!text) return '—'
  return text.length > max ? `${text.slice(0, max)}…` : text
}

/** 旧后端/精简测试桩可能没有 /tools：按接口不可用处理，不打断诊断页其余内容。 */
async function loadTools(sessionId: string): Promise<{ tools: ToolInfo[]; unavailable: boolean }> {
  const fn = (api as { tools?: (id?: string) => Promise<ToolInfo[]> }).tools
  if (typeof fn !== 'function') return { tools: [], unavailable: true }
  try {
    return { tools: await fn(sessionId || undefined), unavailable: false }
  } catch {
    return { tools: [], unavailable: true }
  }
}

/**
 * 系统设置 › 诊断：从「运行观测 › 运行与上下文」搬来的排障明细。
 * 工具态六栏、LLM 预算原始字段、会话上下文与任务记忆台账——平时不用看，排障时才翻。
 */
export function DiagnosticsPanel({
  sessions,
  currentId,
}: {
  sessions: SessionMeta[]
  currentId: string | null
}) {
  const [sessionId, setSessionId] = useState(currentId ?? sessions[0]?.session_id ?? '')
  const [notice, setNotice] = useState<string | null>(null)
  const [dismissed, setDismissed] = useState(false)

  const infoLoader = useLoader(async () => {
    const [nextInfo, toolResult] = await Promise.all([
      api.runtimeInfo(),
      loadTools(sessionId),
    ])
    return { info: nextInfo, tools: toolResult.tools, toolsUnavailable: toolResult.unavailable }
  })
  const info = infoLoader.data?.info ?? null
  const tools = infoLoader.data?.tools ?? []
  const toolsUnavailable = infoLoader.data?.toolsUnavailable ?? false

  const sessionLoader = useLoader(async () => {
    if (!sessionId) return null
    const [ctx, mem] = await Promise.all([
      api.sessionContext(sessionId),
      api.sessionTaskMemory(sessionId).catch((err) => {
        if ((err as { status?: number }).status === 404) return null
        throw err
      }),
    ])
    return { context: ctx, taskMemory: mem }
  })
  const context = sessionLoader.data?.context ?? null
  const taskMemory = sessionLoader.data?.taskMemory ?? null
  const loading = sessionLoader.loading

  useEffect(() => {
    if (currentId && !sessionId) setSessionId(currentId)
  }, [currentId, sessionId])

  // useLoader 挂载时已按初始 sessionId 取过一次，这里只在切换会话时重载。
  const lastSessionId = useRef(sessionId)
  useEffect(() => {
    if (lastSessionId.current === sessionId) return
    lastSessionId.current = sessionId
    if (sessionId) {
      setNotice(null)
      void sessionLoader.reload()
      void infoLoader.reload()
    }
  }, [sessionId, sessionLoader.reload, infoLoader.reload])

  const error = infoLoader.error ?? sessionLoader.error
  useEffect(() => setDismissed(false), [error])

  const refreshAll = async () => {
    setNotice(null)
    await infoLoader.reload()
    if (sessionId) await sessionLoader.reload()
  }

  const budget = info?.llm_budget ?? null
  return (
    <div className="ops__pane">
      <OpsError
        error={!dismissed && error ? errorText(error) : null}
        onDismiss={() => setDismissed(true)}
      />
      <OpsNotice notice={notice} onDismiss={() => setNotice(null)} />

      <div className="ops__toolbar">
        <span className="ops__meta">
          排障用的原始数据：六栏工具态、LLM 预算原始字段、会话上下文与任务记忆明细。
        </span>
        <span className="ops__spacer" />
        <button type="button" className="btn btn--ghost btn--tiny" onClick={() => void refreshAll()}>
          <Icon name="refresh" size={12} />
          刷新
        </button>
      </div>

      <section className="ops__section">
        <h3 className="ops__h3">
          <Icon name="panel" size={14} /> 工具态（已安装 / 已允许 / 已启动 / 可发现 / 本请求已声明 /
          实际调用）
        </h3>
        <p className="ops__hint">
          六栏只读后端 /tools 字段，缺字段显示 unknown（不按来源/风险推断）；线上搜索未验证（NOT_RUN）。
        </p>
        {toolsUnavailable ? (
          <OpsEmpty>工具清单接口不可用，状态未读取。</OpsEmpty>
        ) : tools.length === 0 ? (
          <OpsEmpty>没有已注册工具。</OpsEmpty>
        ) : (
          <ul className="ops__list">
            {tools.map((tool) => (
              <li key={tool.name} className="ops__card ops__card--row">
                <span className="tag">{tool.name}</span>
                <ToolStateTags tool={tool} className="ops__meta" titleSuffix="" />
              </li>
            ))}
          </ul>
        )}
      </section>

      <section className="ops__section">
        <h3 className="ops__h3">
          <Icon name="panel" size={14} /> LLM 预算（原始）
        </h3>
        <dl className="runtime">
          <div>
            <dt>LLM 预算（原始）</dt>
            <dd>
              {budget ? (
                <>
                  上下文窗口 {budget.context_window ?? '—'} · 最大输出 {budget.max_output_tokens ?? '—'} ·
                  安全余量 {budget.safety_margin_tokens ?? '—'} · 有效输入预算{' '}
                  {budget.effective_input_budget ?? '—'} · 输出预留 {budget.output_reserve ?? '—'} ·
                  来源 {budget.source}
                  {budget.enabled === false ? `（未启用：${budget.reason || '原因未给出'}）` : ''}
                </>
              ) : (
                '—'
              )}
            </dd>
          </div>
        </dl>
      </section>

      <section className="ops__section">
        <h3 className="ops__h3">
          <Icon name="message" size={14} /> 会话上下文 / 任务记忆（只读）
        </h3>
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
              setNotice(null)
              if (sessionId) void sessionLoader.reload()
            }}
            disabled={!sessionId || loading}
          >
            加载
          </button>
        </div>
        {loading && <OpsEmpty>正在读取会话上下文…</OpsEmpty>}
        {context && (
          <>
            <p className="ops__hint">{context.note}</p>
            <dl className="runtime">
              <div>
                <dt>预算参数</dt>
                <dd>
                  核心 {context.budgets.task_state_core_chars ?? '—'} 字 · 动态{' '}
                  {context.budgets.task_state_dynamic_chars ?? '—'} 字 · 轻量任务 TTL{' '}
                  {context.budgets.lightweight_task_ttl_turns ?? '—'} 轮 · 保守窗口{' '}
                  {context.budgets.conservative_window_tokens ?? '—'} tokens
                </dd>
              </div>
              <div>
                <dt>Token 保护</dt>
                <dd className="ops__mono">{jsonPreview(context.token_guard, 400)}</dd>
              </div>
              <div>
                <dt>压缩 / 裁剪 / 诊断</dt>
                <dd>
                  压缩 {context.compactions.length} 次 · 裁剪 {context.trims.length} 次 · 诊断{' '}
                  {context.diagnostics.length} 条（只含预算计数与元数据，不含系统提示词/消息正文/密钥）
                </dd>
              </div>
            </dl>
            {context.compactions.length > 0 && (
              <ul className="ops__list">
                {context.compactions.slice(-5).map((row, index) => (
                  <li key={`c-${String(row.seq ?? index)}`} className="ops__card ops__card--row">
                    <span className="tag">压缩</span>
                    <span className="ops__meta">#{String(row.seq ?? '—')}</span>
                    <code className="ops__code ops__code--inline">{jsonPreview(row)}</code>
                  </li>
                ))}
              </ul>
            )}
            {context.trims.length > 0 && (
              <ul className="ops__list">
                {context.trims.slice(-5).map((row, index) => (
                  <li key={`t-${String(row.seq ?? index)}`} className="ops__card ops__card--row">
                    <span className="tag">裁剪</span>
                    <span className="ops__meta">#{String(row.seq ?? '—')}</span>
                    <code className="ops__code ops__code--inline">{jsonPreview(row)}</code>
                  </li>
                ))}
              </ul>
            )}
            {context.diagnostics.length > 0 && (
              <ul className="ops__list">
                {context.diagnostics.slice(-5).map((row, index) => (
                  <li key={`d-${String(row.seq ?? index)}`} className="ops__card ops__card--row">
                    <span className="tag">诊断</span>
                    <span className="ops__meta">#{String(row.seq ?? '—')}</span>
                    <code className="ops__code ops__code--inline">{jsonPreview(row)}</code>
                  </li>
                ))}
              </ul>
            )}
          </>
        )}
        {taskMemory && (
          <>
            <h4 className="ops__h4">
              任务记忆（Context 2.0：{taskMemory.context_2_0 ? '启用' : '未启用'} · 当前任务{' '}
              <code>{taskMemory.current_task_id ?? '—'}</code>）
            </h4>
            <p className="ops__hint">
              活动记录 {taskMemory.active.length} 条 · 任务记忆事件 {taskMemory.records.length} 条 ·
              生命周期事件 {taskMemory.lifecycle.length} 条
            </p>
            {taskMemory.active.length > 0 ? (
              <ul className="ops__list">
                {taskMemory.active.map((row, index) => (
                  <li key={`a-${index}`} className="ops__card ops__card--row">
                    <span className="tag">活动</span>
                    <code className="ops__code ops__code--inline">{jsonPreview(row, 320)}</code>
                  </li>
                ))}
              </ul>
            ) : (
              <OpsEmpty>这个会话没有活动的任务记忆记录。</OpsEmpty>
            )}
            {taskMemory.lifecycle.length > 0 && (
              <ul className="ops__list">
                {taskMemory.lifecycle.slice(-5).map((row, index) => (
                  <li key={`l-${String(row.seq ?? index)}`} className="ops__card ops__card--row">
                    <span className="tag">生命周期</span>
                    <span className="ops__meta">#{String(row.seq ?? '—')}</span>
                    <code className="ops__code ops__code--inline">{jsonPreview(row.data)}</code>
                  </li>
                ))}
              </ul>
            )}
          </>
        )}
      </section>
    </div>
  )
}
