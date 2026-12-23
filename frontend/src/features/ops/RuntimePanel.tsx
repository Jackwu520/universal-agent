import { useCallback, useEffect, useState } from 'react'

import {
  api,
  errorText,
  readToolState,
  TOOL_STATE_KEYS,
  TOOL_STATE_LABELS,
} from '../../core/api/client'
import type {
  RuntimeInfo,
  SessionContextView,
  SessionMeta,
  TaskMemoryView,
  ToolInfo,
} from '../../core/contracts/types'
import { Icon } from '../../shared/Icon'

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

export function RuntimePanel({
  sessions,
  currentId,
}: {
  sessions: SessionMeta[]
  currentId: string | null
}) {
  const [info, setInfo] = useState<RuntimeInfo | null>(null)
  const [tools, setTools] = useState<ToolInfo[]>([])
  const [toolsUnavailable, setToolsUnavailable] = useState(false)
  const [context, setContext] = useState<SessionContextView | null>(null)
  const [taskMemory, setTaskMemory] = useState<TaskMemoryView | null>(null)
  const [sessionId, setSessionId] = useState(currentId ?? sessions[0]?.session_id ?? '')
  const [error, setError] = useState<string | null>(null)
  const [notice, setNotice] = useState<string | null>(null)
  const [loading, setLoading] = useState(false)

  const loadInfo = useCallback(async () => {
    try {
      // 旧后端/精简测试桩可能没有 /tools：按接口不可用处理，不打断运行信息展示。
      const toolTask =
        typeof api.tools === 'function' ? api.tools().catch(() => null) : Promise.resolve(null)
      const [nextInfo, toolList] = await Promise.all([api.runtimeInfo(), toolTask])
      setInfo(nextInfo)
      setTools(toolList ?? [])
      setToolsUnavailable(toolList === null)
      setError(null)
    } catch (err) {
      setError(errorText(err))
    }
  }, [])

  useEffect(() => {
    void loadInfo()
  }, [loadInfo])

  const loadSession = useCallback(async (id: string) => {
    if (!id) return
    setLoading(true)
    setNotice(null)
    try {
      const [ctx, mem] = await Promise.all([
        api.sessionContext(id),
        api.sessionTaskMemory(id).catch((err) => {
          if ((err as { status?: number }).status === 404) return null
          throw err
        }),
      ])
      setContext(ctx)
      setTaskMemory(mem)
      setError(null)
    } catch (err) {
      setError(errorText(err))
    } finally {
      setLoading(false)
    }
  }, [])

  useEffect(() => {
    if (currentId && !sessionId) setSessionId(currentId)
  }, [currentId, sessionId])

  useEffect(() => {
    if (sessionId) void loadSession(sessionId)
  }, [sessionId, loadSession])

  const refreshAll = async () => {
    setNotice(null)
    await loadInfo()
    if (sessionId) await loadSession(sessionId)
  }

  const budget = info?.llm_budget ?? null
  return (
    <div className="ops__pane">
      {error && (
        <div className="err" role="alert" onClick={() => setError(null)}>
          {error}
        </div>
      )}
      {notice && (
        <div className="tasks__banner tasks__banner--ok" role="status" onClick={() => setNotice(null)}>
          {notice}
        </div>
      )}

      <div className="ops__toolbar">
        <span className="taskpill taskpill--info">
          后端 {info?.backend === 'ua-2' ? 'UA-2 候选' : info ? 'main' : '读取中'}
        </span>
        <span className="ops__meta">工作区 {info?.workspace || '—'}</span>
        <span className="ops__meta">通知总线 {info?.notice_bus ? '已装配' : '未装配'}</span>
        <span className="ops__spacer" />
        <button type="button" className="btn btn--ghost" onClick={() => void refreshAll()}>
          <Icon name="refresh" size={14} />
          刷新
        </button>
      </div>

      <section className="ops__section">
        <h3 className="ops__h3">
          <Icon name="panel" size={14} /> 模型与上下文运行信息
        </h3>
        <dl className="runtime">
          <div>
            <dt>后端能力</dt>
            <dd className="ops__features">
              {info
                ? Object.entries(info.features).map(([key, enabled]) => (
                    <span
                      key={key}
                      className={`ops__feature${enabled ? ' is-on' : ''}`}
                      title={key}
                    >
                      {FEATURE_LABEL[key] ?? key}：{enabled ? '可用' : '不可用'}
                    </span>
                  ))
                : '读取中…'}
            </dd>
          </div>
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
          <Icon name="panel" size={14} /> 工具态（已安装 / 已允许 / 已启动 / 可发现 / 本请求已声明 / 实际调用）
        </h3>
        <p className="ops__hint">
          六栏只读后端 /tools 字段，缺字段显示 unknown（不按来源/风险推断）；线上搜索未验证（NOT_RUN）。
        </p>
        {toolsUnavailable ? (
          <p className="ops__empty">工具清单接口不可用，状态未读取。</p>
        ) : tools.length === 0 ? (
          <p className="ops__empty">没有已注册工具。</p>
        ) : (
          <ul className="ops__list">
            {tools.map((tool) => (
              <li key={tool.name} className="ops__card ops__card--row">
                <span className="tag">{tool.name}</span>
                {TOOL_STATE_KEYS.map((key) => (
                  <span className="ops__meta" key={key} title={TOOL_STATE_LABELS[key]}>
                    {TOOL_STATE_LABELS[key]}：{readToolState(tool, key)}
                  </span>
                ))}
              </li>
            ))}
          </ul>
        )}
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
            className="btn btn--ghost"
            onClick={() => sessionId && void loadSession(sessionId)}
            disabled={!sessionId || loading}
          >
            加载
          </button>
        </div>
        {loading && <p className="ops__empty">正在读取会话上下文…</p>}
        {context && (
          <>
            <p className="ops__hint">{context.note}</p>
            <dl className="runtime">
              <div>
                <dt>Context 开关</dt>
                <dd>
                  Context 2.0：{context.context_2_0 ? '启用' : '未启用'} · 动态上下文：
                  {context.context_dynamic ? '启用' : '未启用'} · 召回：
                  {context.context_recall ? '启用' : '未启用'}
                </dd>
              </div>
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
              <p className="ops__empty">这个会话没有活动的任务记忆记录。</p>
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
