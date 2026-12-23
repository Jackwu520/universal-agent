import { useEffect, useMemo, useState } from 'react'

import { api } from '../../core/api/client'
import type {
  LlmTraceContextRow,
  MemoryRecordView,
  SessionContextView,
  Usage,
} from '../../core/contracts/types'
import { verificationSourceLabel } from '../../core/state/goal'
import { Icon } from '../../shared/Icon'
import { cacheHitRate, formatTokenCount } from '../../shared/usage'
import type { TaskView } from '../tasks/taskModel'
import { taskTitle } from '../tasks/taskModel'

type GroupKey = 'inject' | 'taskMem' | 'ltm'

type TraceState =
  | { kind: 'loading' }
  | { kind: 'ready'; rows: LlmTraceContextRow[] }
  | { kind: 'unavailable' }

type TaskMemoryState =
  | { kind: 'loading' }
  | { kind: 'ready'; rows: Array<Record<string, unknown>> }
  | { kind: 'error' }

type LongMemoryState =
  | { kind: 'loading' }
  | { kind: 'ready'; items: MemoryRecordView[]; confirmed: number | null; candidate: number | null }
  | { kind: 'error' }

type ContextState =
  | { kind: 'loading' }
  | { kind: 'ready'; value: SessionContextView }
  | { kind: 'error' }

type LoadResult<T> = { ok: true; value: T } | { ok: false }

export interface MemoryTabProps {
  /** 面板已打开且停在「记忆」页签时才拉取，收起或切走不占请求。 */
  active: boolean
  /** 轮次 / 流状态变化时触发重拉（每轮结束自动更新）。 */
  refreshKey: string
  sessionId: string | null
  task: TaskView | null
  usage?: Usage
  contextTokens: number
  windowTokens: number | null
  turn: number | null
  streaming: boolean
  onOpenTaskCenter?: () => void
  onOpenMemoryCenter?: () => void
  onStop: () => void
}

const EMPTY_CONTEXT: SessionContextView = {
  session_id: '',
  context_2_0: false,
  context_dynamic: false,
  context_recall: false,
  budgets: {},
  token_guard: {},
  compactions: [],
  trims: [],
  diagnostics: [],
}

/* —— 文案映射（与 DESIGN-SPEC §3 一致） —— */

const TASK_KIND_LABEL: Record<string, string> = {
  goal: '目标',
  constraint: '约束',
  decision: '决定',
  fact: '事实',
  evidence: '证据',
  failure: '失败',
  open_question: '待确认',
  progress: '进展',
  artifact: '产物',
  plan: '计划',
  note: '笔记',
}

const TASK_KIND_TONE: Record<string, 'moss' | 'amber' | 'neutral' | 'seal'> = {
  goal: 'moss',
  decision: 'moss',
  progress: 'moss',
  constraint: 'amber',
  open_question: 'amber',
  failure: 'seal',
}

const TASK_AUTHOR_LABEL: Record<string, string> = {
  user: '你',
  program: '程序',
  model: '模型笔记',
}

const LTM_KIND_LABEL: Record<string, string> = {
  preference: '偏好',
  rule: '规则',
  fact: '事实',
}

const LTM_KIND_TONE: Record<string, 'moss' | 'amber' | 'neutral'> = {
  preference: 'amber',
  rule: 'moss',
  fact: 'neutral',
}

const SEG_BY_CATEGORY: Record<string, string> = {
  long_term_memory: 'seg-1',
  experience: 'seg-1',
  current_task: 'seg-1',
  system_rules: 'seg-2',
  skill: 'seg-2',
  tool_definitions: 'seg-2',
  agents_md: 'seg-2',
  strategy_hint: 'seg-2',
  history_summary: 'seg-3',
  tool_results: 'seg-3',
  tool_arguments: 'seg-3',
  user_input: 'seg-3',
  attachments: 'seg-3',
}

function pad2(value: number): string {
  return String(value).padStart(2, '0')
}

function clockOf(value: unknown): string | null {
  if (typeof value === 'number' && Number.isFinite(value)) {
    const date = new Date(value > 1e12 ? value : value * 1000)
    return Number.isNaN(date.getTime())
      ? null
      : `${pad2(date.getHours())}:${pad2(date.getMinutes())}`
  }
  if (typeof value === 'string' && value.trim()) {
    const date = new Date(value)
    if (!Number.isNaN(date.getTime())) {
      return `${pad2(date.getHours())}:${pad2(date.getMinutes())}`
    }
  }
  return null
}

function finiteNumber(value: unknown): number | null {
  return typeof value === 'number' && Number.isFinite(value) ? value : null
}

function scopeLabel(scope: string): string {
  if (scope === 'global') return '全局'
  if (scope === 'workspace') return '工作区'
  if (scope === 'device:local') return '本机'
  if (scope.startsWith('profile:')) return '档案'
  return scope
}

function trimReason(row: Record<string, unknown>): string {
  const raw = typeof row.reason === 'string' ? row.reason.trim() : ''
  if (!raw) return '预算裁剪'
  if (raw === 'task_boundary') return '任务边界归档'
  if (raw === 'budget' || raw === 'max_tokens') return '预算裁剪'
  return raw
}

function taskMemorySource(source: unknown, createdAt: unknown): string | null {
  if (source && typeof source === 'object') {
    const row = source as Record<string, unknown>
    const seq = finiteNumber(row.seq)
    if (seq !== null) return `#seq:${seq}`
    if (typeof row.tool === 'string' && row.tool) return `工具 ${row.tool}`
    if (typeof row.path === 'string' && row.path) return row.path
    if (typeof row.type === 'string' && row.type) return row.type
  }
  return clockOf(createdAt)
}

function phaseOf(task: TaskView): { label: string; tone: 'moss' | 'amber' } | null {
  switch (task.status) {
    case 'running':
      return { label: '进行中', tone: 'moss' }
    case 'verified':
      return { label: '已完成', tone: 'moss' }
    case 'paused':
      return { label: '已暂停', tone: 'amber' }
    case 'blocked':
      return { label: '被阻塞', tone: 'amber' }
    case 'no_goal':
      // 普通会话没有目标：不挂状态徽标，只留空态说明（与设计稿一致）。
      return null
    default:
      return { label: task.label, tone: 'amber' }
  }
}

/* —— 数据读取：全部为现有只读接口；失败按区块降级，不补假数据 —— */

async function pullTrace(sessionId: string): Promise<LoadResult<LlmTraceContextRow[]>> {
  try {
    const list = await api.llmTraceRequests({ session_id: sessionId, limit: 1 })
    const latest = list?.items?.[0]
    if (!latest) return { ok: true, value: [] }
    const detail = await api.llmTraceDetail(latest.request_id)
    const rows = Array.isArray(detail?.context) ? detail.context : []
    return { ok: true, value: rows }
  } catch {
    return { ok: false }
  }
}

async function pullTaskMemory(
  sessionId: string,
): Promise<LoadResult<Array<Record<string, unknown>>>> {
  try {
    const view = await api.sessionTaskMemory(sessionId)
    const rows = Array.isArray(view?.active) ? view.active : []
    return { ok: true, value: rows }
  } catch {
    return { ok: false }
  }
}

async function pullExpTotal(status: string): Promise<number | null> {
  try {
    const page = await api.experiences({ status, limit: 1 })
    return typeof page?.total === 'number' ? page.total : null
  } catch {
    return null
  }
}

async function pullLongMemory(): Promise<
  LoadResult<{ items: MemoryRecordView[]; confirmed: number | null; candidate: number | null }>
> {
  try {
    const page = await api.memories({ limit: 4 })
    const items = Array.isArray(page?.items) ? page.items : []
    const [confirmed, candidate] = await Promise.all([
      pullExpTotal('confirmed'),
      pullExpTotal('candidate'),
    ])
    return { ok: true, value: { items, confirmed, candidate } }
  } catch {
    return { ok: false }
  }
}

async function pullContext(sessionId: string): Promise<LoadResult<SessionContextView>> {
  try {
    const view = await api.sessionContext(sessionId)
    if (!view || typeof view !== 'object') return { ok: false }
    return {
      ok: true,
      value: {
        ...view,
        budgets: view.budgets ?? {},
        token_guard: view.token_guard ?? {},
        compactions: Array.isArray(view.compactions) ? view.compactions : [],
        trims: Array.isArray(view.trims) ? view.trims : [],
        diagnostics: Array.isArray(view.diagnostics) ? view.diagnostics : [],
      },
    }
  } catch {
    return { ok: false }
  }
}

function Skeleton() {
  return (
    <div className="mp-skel" aria-hidden="true">
      <i />
      <i />
      <i />
    </div>
  )
}

/** 右侧检视面板的「记忆」页签：本轮在用 → 这次对话记得 → 跨会话知道 → 忘了什么。 */
export function MemoryTab({
  active,
  refreshKey,
  sessionId,
  task,
  usage,
  contextTokens,
  windowTokens,
  turn,
  streaming,
  onOpenTaskCenter,
  onOpenMemoryCenter,
  onStop,
}: MemoryTabProps) {
  const [trace, setTrace] = useState<TraceState>({ kind: 'loading' })
  const [taskMem, setTaskMem] = useState<TaskMemoryState>({ kind: 'loading' })
  const [longMem, setLongMem] = useState<LongMemoryState>({ kind: 'loading' })
  const [ctx, setCtx] = useState<ContextState>({ kind: 'loading' })
  const [updatedAt, setUpdatedAt] = useState<Date | null>(null)
  const [refreshing, setRefreshing] = useState(false)
  const [reloadTick, setReloadTick] = useState(0)
  const [collapsed, setCollapsed] = useState<Record<GroupKey, boolean>>({
    inject: false,
    taskMem: false,
    ltm: false,
  })
  const [injectAll, setInjectAll] = useState(false)
  const [openSource, setOpenSource] = useState<string | null>(null)
  const [memAll, setMemAll] = useState(false)

  useEffect(() => {
    if (!active) return
    let cancelled = false
    setRefreshing(true)
    void (async () => {
      const [nextTrace, nextTaskMem, nextLongMem, nextCtx] = await Promise.all([
        sessionId
          ? pullTrace(sessionId)
          : Promise.resolve({ ok: true as const, value: [] as LlmTraceContextRow[] }),
        sessionId
          ? pullTaskMemory(sessionId)
          : Promise.resolve({ ok: true as const, value: [] as Array<Record<string, unknown>> }),
        pullLongMemory(),
        sessionId
          ? pullContext(sessionId)
          : Promise.resolve({ ok: true as const, value: EMPTY_CONTEXT }),
      ])
      if (cancelled) return
      if (nextTrace.ok) setTrace({ kind: 'ready', rows: nextTrace.value })
      else
        setTrace((prev) =>
          prev.kind === 'ready' && prev.rows.length > 0 ? prev : { kind: 'unavailable' },
        )
      if (nextTaskMem.ok) setTaskMem({ kind: 'ready', rows: nextTaskMem.value })
      else
        setTaskMem((prev) =>
          prev.kind === 'ready' && prev.rows.length > 0 ? prev : { kind: 'error' },
        )
      if (nextLongMem.ok)
        setLongMem({
          kind: 'ready',
          items: nextLongMem.value.items,
          confirmed: nextLongMem.value.confirmed,
          candidate: nextLongMem.value.candidate,
        })
      else
        setLongMem((prev) =>
          prev.kind === 'ready' && prev.items.length > 0 ? prev : { kind: 'error' },
        )
      if (nextCtx.ok) setCtx({ kind: 'ready', value: nextCtx.value })
      else setCtx((prev) => (prev.kind === 'ready' ? prev : { kind: 'error' }))
      setUpdatedAt(new Date())
      setRefreshing(false)
    })()
    return () => {
      cancelled = true
    }
  }, [active, refreshKey, reloadTick, sessionId])

  const retry = () => setReloadTick((tick) => tick + 1)
  const toggleGroup = (key: GroupKey) =>
    setCollapsed((prev) => ({ ...prev, [key]: !prev[key] }))

  /* —— S1 水位与命中 —— */
  const used = Math.max(0, contextTokens)
  const percent = windowTokens ? Math.min(100, (used / windowTokens) * 100) : null
  const hitRate = usage ? cacheHitRate(usage) : null
  const hasUsage = usage
    ? usage.input_tokens > 0 ||
      usage.cache_read_tokens > 0 ||
      usage.cache_write_tokens > 0 ||
      usage.output_tokens > 0
    : false
  const highWater = percent !== null && percent >= 80

  /* —— S2 本轮注入 —— */
  const injectRows = useMemo(() => {
    if (trace.kind !== 'ready') return []
    return [...trace.rows]
      .filter((row) => Number.isFinite(row.tokens_estimate))
      .sort((a, b) => b.tokens_estimate - a.tokens_estimate)
  }, [trace])
  const injectTotal = injectRows.reduce((sum, row) => sum + row.tokens_estimate, 0)
  const injectMax = injectRows[0]?.tokens_estimate || 1
  const injectVisible = injectAll ? injectRows : injectRows.slice(0, 4)
  const injectEstimated = injectRows.some((row) => row.estimated)

  /* —— S4 任务记忆 —— */
  const taskRows = useMemo(() => {
    if (taskMem.kind !== 'ready') return []
    return taskMem.rows
      .map((row) => ({
        kind: typeof row.kind === 'string' ? row.kind : '',
        text: typeof row.text === 'string' ? row.text : '',
        author: typeof row.author === 'string' ? row.author : '',
        createdAt: row.created_at,
        source: row.source,
      }))
      .filter((row) => row.text.trim().length > 0)
  }, [taskMem])
  const taskVisible = memAll ? taskRows : taskRows.slice(0, 3)

  /* —— S5 长期记忆 —— */
  const longItems = longMem.kind === 'ready' ? longMem.items : []

  /* —— S6 遗忘与压缩 —— */
  const contextValue = ctx.kind === 'ready' ? ctx.value : null
  const compactions = contextValue?.compactions ?? []
  const trims = contextValue?.trims ?? []
  const diagnostics = contextValue?.diagnostics ?? []
  const latestCompaction = compactions.length ? compactions[compactions.length - 1] : null
  const latestTrim = trims.length ? trims[trims.length - 1] : null
  const compactionClock = latestCompaction ? clockOf(latestCompaction.ts) : null
  const compactionBefore = latestCompaction ? finiteNumber(latestCompaction.before_chars) : null
  const compactionAfter = latestCompaction ? finiteNumber(latestCompaction.after_chars) : null
  const trimClock = latestTrim ? clockOf(latestTrim.ts) : null
  const forgetEmpty = compactions.length === 0 && trims.length === 0

  /* —— S3 当前任务 —— */
  const goal = task?.goal ?? null
  const todos = task?.todos ?? []
  const doneCount = todos.filter((item) => item.status === 'completed').length
  const doingCount = todos.filter((item) => item.status === 'in_progress').length
  const pendingCount = Math.max(0, todos.length - doneCount - doingCount)
  const moreTodos = Math.max(0, todos.length - 3)
  const phase = task ? phaseOf(task) : null

  const updatedLabel = updatedAt
    ? `${pad2(updatedAt.getHours())}:${pad2(updatedAt.getMinutes())}`
    : null

  return (
    <div className="mp-pane" aria-busy={refreshing}>
      {/* S1 水位与命中 */}
      <section className="mp-group" aria-label="上下文水位">
        <div className="mp-group__head">
          <h3 className="mp-group__title">上下文</h3>
          <span className={`mp-badge${highWater ? ' mp-badge--amber' : ''}`}>
            {percent !== null ? `${percent.toFixed(1)}%` : '窗口未知'}
          </span>
        </div>
        <div className="mp-meter-line">
          <span className="mp-meter-num">{formatTokenCount(used)}</span>
          <span className="mp-meter-unit">
            {windowTokens ? `/ ${formatTokenCount(windowTokens)} tok` : ' tok'}
          </span>
        </div>
        <div
          className="mp-track"
          role="img"
          aria-label={percent !== null ? `上下文已用 ${percent.toFixed(1)}%` : '上下文窗口未知'}
        >
          {windowTokens && used > 0 && (
            <i
              className={`mp-track__fill${highWater ? ' mp-track__fill--amber' : ''}`}
              style={{ width: `${percent ?? 0}%` }}
            />
          )}
        </div>
        {hasUsage && usage ? (
          <div className="mp-hitrow">
            <span className="mp-hitrow__rate">
              本轮命中{' '}
              <b>{hitRate !== null ? `${hitRate.toFixed(0)}%` : '—'}</b>
            </span>
            <span className="mp-hitrow__detail">
              命中 {formatTokenCount(usage.cache_read_tokens)} · 未命中{' '}
              {formatTokenCount(usage.input_tokens)} · 输出 {formatTokenCount(usage.output_tokens)}
            </span>
          </div>
        ) : null}
        <p className="mp-note">
          {hasUsage
            ? `按最近一次请求的 prompt token 与模型窗口计算 · ${turn ? `第 ${turn} 轮` : '尚无轮次'}`
            : '发出第一条消息后显示上下文占用与缓存命中。'}
        </p>
      </section>

      {/* S2 本轮注入 */}
      <section className="mp-group" aria-label="本轮注入">
        <div className="mp-group__head">
          <button
            type="button"
            className="mp-group__toggle"
            aria-expanded={!collapsed.inject}
            aria-controls="mp-inject-body"
            onClick={() => toggleGroup('inject')}
          >
            <Icon name="chevronDown" size={12} />
            <span>本轮注入</span>
          </button>
          {trace.kind === 'ready' && injectRows.length > 0 && (
            <span className="mp-group__count">{formatTokenCount(injectTotal)} tok</span>
          )}
        </div>
        {!collapsed.inject && (
          <div id="mp-inject-body">
            {trace.kind === 'loading' && <Skeleton />}
            {trace.kind === 'unavailable' && (
              <p className="mp-empty">
                注入明细暂不可用：请求追踪未开启或本次会话未取得管理授权。
              </p>
            )}
            {trace.kind === 'ready' && injectRows.length === 0 && (
              <p className="mp-empty">
                还没发出消息，这里会在第一轮后显示模型收到的内容构成。
              </p>
            )}
            {trace.kind === 'ready' && injectRows.length > 0 && (
              <>
                <div className="mp-inject">
                  {injectVisible.map((row) => {
                    const hasSource = Array.isArray(row.sources) && row.sources.length > 0
                    const open = openSource === row.category
                    return (
                      <div key={row.category} className="mp-inject__item">
                        <button
                          type="button"
                          className={`mp-inject__row${open ? ' is-open' : ''}`}
                          aria-expanded={hasSource ? open : undefined}
                          onClick={() => {
                            if (!hasSource) return
                            setOpenSource(open ? null : row.category)
                          }}
                        >
                          <span className="mp-inject__name">{row.label}</span>
                          <span className="mp-inject__bar" aria-hidden="true">
                            <i
                              className={`mp-seg mp-seg--${
                                SEG_BY_CATEGORY[row.category] ?? 'seg-2'
                              }`}
                              style={{
                                width: `${Math.max(
                                  1,
                                  Math.min(100, (row.tokens_estimate / injectMax) * 100),
                                )}%`,
                              }}
                            />
                          </span>
                          <span className="mp-inject__val">
                            {formatTokenCount(row.tokens_estimate)}
                          </span>
                        </button>
                        {open && hasSource && (
                          <div className="mp-inject__src">
                            来源：
                            <span className="mono">
                              {row.sources.slice(0, 3).join(' · ')}
                              {row.sources.length > 3
                                ? ` 等 ${row.sources.length} 个`
                                : ''}
                            </span>
                          </div>
                        )}
                      </div>
                    )
                  })}
                </div>
                {injectRows.length > 4 && (
                  <button
                    type="button"
                    className="mp-linkbtn"
                    aria-expanded={injectAll}
                    onClick={() => setInjectAll((prev) => !prev)}
                  >
                    {injectAll ? '收起' : `展开全部 ${injectRows.length} 项`}
                  </button>
                )}
                {injectEstimated && (
                  <p className="mp-note">数值为程序估算，与计费口径可能略有出入</p>
                )}
              </>
            )}
          </div>
        )}
      </section>

      {/* S3 当前任务 */}
      <section className="mp-group" aria-label="当前任务">
        <div className="mp-group__head">
          <h3 className="mp-group__title">当前任务</h3>
          {goal && (
            <span className="mp-group__count">
              第 {goal.rounds_started}/{goal.max_rounds} 轮
            </span>
          )}
        </div>
        {!task ? (
          <p className="mp-empty mp-empty--13">当前没有选中会话。</p>
        ) : (
          <>
            {goal && <p className="mp-goal">{taskTitle(task)}</p>}
            {(phase || task.canStop) && (
              <div className="mp-task-row">
                {phase && (
                  <span className={`mp-phase${phase.tone === 'amber' ? ' mp-phase--amber' : ''}`}>
                    {phase.label}
                  </span>
                )}
                {task.canStop && (
                  <button type="button" className="btn btn--danger btn--tiny" onClick={onStop}>
                    停止
                  </button>
                )}
              </div>
            )}
            {!goal && todos.length === 0 && (
              <p className="mp-empty mp-empty--13">
                这个会话还没有登记目标。描述要做的事，智能体会规划步骤并在需要时创建目标。
              </p>
            )}
            {!goal && todos.length > 0 && (
              <p className="mp-empty mp-empty--13">
                这个会话还没有登记目标，已有 {todos.length} 条 Todo。
              </p>
            )}
            {todos.length > 0 && (
              <>
                <div
                  className="mp-todo-prog"
                  role="img"
                  aria-label={`Todo 已完成 ${doneCount} 项，共 ${todos.length} 项`}
                >
                  {doneCount > 0 && (
                    <span className="mp-todo-prog__done" style={{ flexGrow: doneCount }} />
                  )}
                  {doingCount > 0 && (
                    <span className="mp-todo-prog__doing" style={{ flexGrow: doingCount }} />
                  )}
                  {pendingCount > 0 && (
                    <span className="mp-todo-prog__todo" style={{ flexGrow: pendingCount }} />
                  )}
                </div>
                <div className="mp-task-row">
                  <span className="mp-todo-meta">
                    Todo {doneCount}/{todos.length}
                  </span>
                </div>
                <ul className="mp-todos">
                  {todos.slice(0, 3).map((todo, index) => (
                    <li
                      key={`${todo.content}-${index}`}
                      className={`is-${todo.status}`}
                    >
                      <span className="mp-dot" aria-hidden="true" />
                      <span>{todo.content}</span>
                    </li>
                  ))}
                </ul>
                {moreTodos > 0 && <p className="mp-todo-more">还有 {moreTodos} 条</p>}
              </>
            )}
            {task.reason && <p className="mp-reason">{task.reason}</p>}
            {task.recovery && <RecoveryNote task={task} />}
            {task.verification && (
              <div className="inspector__verify">
                核验：<b>{task.verification.state}</b>（
                {verificationSourceLabel(task.verification.source)}） · {task.verification.label}
                {task.verification.reason ? ` — ${task.verification.reason}` : ''}
                {task.verification.evidence.length > 0 && (
                  <div className="inspector__meta">
                    证据：{task.verification.evidence.join('；')}
                  </div>
                )}
                {task.verification.live && (
                  <div className="inspector__meta">
                    结论来自后端对当前工作区的实时核验（与目标条、任务中心一致）。
                  </div>
                )}
              </div>
            )}
            {goal?.acceptance && (
              <div className="inspector__verify">
                权威验收条件（{goal.acceptance.source || '未记录'} · v{goal.acceptance.version}）：
                {goal.acceptance.conditions.length === 0 ? (
                  <span className="inspector__meta">无自动条件 → 只能人工确认</span>
                ) : (
                  <ul className="inspector__todos">
                    {goal.acceptance.conditions.map((cond, index) => (
                      <li key={`${cond.kind}-${cond.path}-${index}`}>
                        <span className="inspector__tick" aria-hidden="true" />
                        <span>
                          <code>{cond.kind}</code> {cond.path}
                          {cond.value ? ` = ${JSON.stringify(cond.value)}` : ''}
                        </span>
                      </li>
                    ))}
                  </ul>
                )}
              </div>
            )}
            {(goal || todos.length > 0) && onOpenTaskCenter && (
              <button type="button" className="mp-linkbtn" onClick={onOpenTaskCenter}>
                去任务中心
                <Icon name="chevronRight" size={12} />
              </button>
            )}
          </>
        )}
      </section>

      {/* S4 任务记忆 */}
      <section className="mp-group" aria-label="任务记忆">
        <div className="mp-group__head">
          <button
            type="button"
            className="mp-group__toggle"
            aria-expanded={!collapsed.taskMem}
            aria-controls="mp-taskmem-body"
            onClick={() => toggleGroup('taskMem')}
          >
            <Icon name="chevronDown" size={12} />
            <span>任务记忆</span>
          </button>
          {taskMem.kind === 'ready' && (
            <span className="mp-group__count">{taskRows.length} 条</span>
          )}
        </div>
        {!collapsed.taskMem && (
          <div id="mp-taskmem-body">
            {taskMem.kind === 'loading' && <Skeleton />}
            {taskMem.kind === 'error' && (
              <p className="mp-empty">
                任务记忆读取失败，
                <button type="button" className="mp-inline-link" onClick={retry}>
                  重试
                </button>
              </p>
            )}
            {taskMem.kind === 'ready' && taskRows.length === 0 && (
              <p className="mp-empty">还没有任务记忆。对话中它会把关键结论记在这里。</p>
            )}
            {taskMem.kind === 'ready' && taskRows.length > 0 && (
              <>
                {taskVisible.map((row, index) => {
                  const author = TASK_AUTHOR_LABEL[row.author] ?? row.author
                  const source = taskMemorySource(row.source, row.createdAt)
                  const meta = [author, source].filter(Boolean).join(' · ')
                  const tone = TASK_KIND_TONE[row.kind] ?? 'neutral'
                  return (
                    <div key={index} className="mp-mem">
                      <div className="mp-mem__top">
                        <span className={`mp-tag mp-tag--${tone}`}>
                          {TASK_KIND_LABEL[row.kind] ?? (row.kind || '记录')}
                        </span>
                      </div>
                      <p className="mp-mem__text">{row.text}</p>
                      {meta && <div className="mp-mem__meta">{meta}</div>}
                    </div>
                  )
                })}
                {taskRows.length > 3 && (
                  <button
                    type="button"
                    className="mp-linkbtn"
                    aria-expanded={memAll}
                    onClick={() => setMemAll((prev) => !prev)}
                  >
                    {memAll ? '收起' : `展开其余 ${taskRows.length - 3} 条`}
                  </button>
                )}
              </>
            )}
          </div>
        )}
      </section>

      {/* S5 长期记忆 */}
      <section className="mp-group" aria-label="长期记忆">
        <div className="mp-group__head">
          <button
            type="button"
            className="mp-group__toggle"
            aria-expanded={!collapsed.ltm}
            aria-controls="mp-ltm-body"
            onClick={() => toggleGroup('ltm')}
          >
            <Icon name="chevronDown" size={12} />
            <span>长期记忆</span>
          </button>
          {longMem.kind === 'ready' && (
            <span className="mp-group__count">{longItems.length} 条</span>
          )}
        </div>
        {!collapsed.ltm && (
          <div id="mp-ltm-body">
            {longMem.kind === 'loading' && <Skeleton />}
            {longMem.kind === 'error' && (
              <p className="mp-empty">
                长期记忆读取失败，
                <button type="button" className="mp-inline-link" onClick={retry}>
                  重试
                </button>
              </p>
            )}
            {longMem.kind === 'ready' && (
              <>
                {longItems.length === 0 ? (
                  <p className="mp-empty">
                    长期记忆还是空的。可以直接告诉我「记住：以后回答先给结论」。
                  </p>
                ) : (
                  longItems.slice(0, 4).map((item) => {
                    const tone = LTM_KIND_TONE[item.kind] ?? 'neutral'
                    const tags = Array.isArray(item.tags) ? item.tags.slice(0, 2) : []
                    const meta = [scopeLabel(item.scope), tags.join(' ')]
                      .filter(Boolean)
                      .join(' · ')
                    return (
                      <div key={item.id} className="mp-mem">
                        <div className="mp-mem__top">
                          <span className={`mp-tag mp-tag--${tone}`}>
                            {LTM_KIND_LABEL[item.kind] ?? (item.kind || '记忆')}
                          </span>
                        </div>
                        <p className="mp-mem__text">{item.text}</p>
                        {meta && <div className="mp-mem__meta">{meta}</div>}
                      </div>
                    )
                  })
                )}
                {(longMem.confirmed !== null || longMem.candidate !== null) && (
                  <div className="mp-exp-line">
                    经验：已确认 <span className="mono">{longMem.confirmed ?? 0}</span> 条 · 候选{' '}
                    <span className="mono">{longMem.candidate ?? 0}</span> 条
                  </div>
                )}
                {onOpenMemoryCenter && (
                  <button type="button" className="mp-linkbtn" onClick={onOpenMemoryCenter}>
                    在记忆中心管理
                    <Icon name="chevronRight" size={12} />
                  </button>
                )}
              </>
            )}
          </div>
        )}
      </section>

      {/* S6 遗忘与压缩 */}
      <section className="mp-group" aria-label="遗忘与压缩">
        <div className="mp-group__head">
          <h3 className="mp-group__title">遗忘与压缩</h3>
          {ctx.kind === 'ready' && (compactions.length > 0 || trims.length > 0) && (
            <span className="mp-group__count">
              压缩 {compactions.length} · 裁剪 {trims.length}
            </span>
          )}
        </div>
        {ctx.kind === 'loading' && <Skeleton />}
        {ctx.kind === 'error' && (
          <p className="mp-empty">
            遗忘与压缩读取失败，
            <button type="button" className="mp-inline-link" onClick={retry}>
              重试
            </button>
          </p>
        )}
        {ctx.kind === 'ready' && (
          <>
            {forgetEmpty && diagnostics.length === 0 && (
              <p className="mp-empty">没有压缩或裁剪记录，对话完整保留在上下文里。</p>
            )}
            {latestCompaction && (
              <p className="mp-forget-line">
                最近压缩：{compactionBefore !== null ? compactionBefore.toLocaleString('en-US') : '—'}{' '}
                字 → {compactionAfter !== null ? compactionAfter.toLocaleString('en-US') : '—'} 字
                {compactionClock ? ` · ${compactionClock}` : ''}
              </p>
            )}
            {latestTrim && (
              <p className="mp-forget-line">
                最近裁剪：{trimReason(latestTrim)}
                {trimClock ? ` · ${trimClock}` : ''}
              </p>
            )}
            {diagnostics.length > 0 && (
              <p className="mp-forget-line">诊断：{diagnostics.length} 条</p>
            )}
            {!forgetEmpty && (
              <p className="mp-note">更早内容仍保存在会话日志，可按序号回查。</p>
            )}
          </>
        )}
      </section>

      {/* S7 页脚 */}
      <footer className="mp-foot">
        <span>只读视图 · 每轮结束自动更新</span>
        <span className="mono">
          {refreshing || !updatedLabel ? '更新中…' : `更新于 ${updatedLabel}`}
        </span>
      </footer>
      {streaming && (
        <span className="mp-sr" aria-live="polite">
          对话进行中，当前记忆会在本轮结束后刷新
        </span>
      )}
    </div>
  )
}

function RecoveryNote({ task }: { task: TaskView }) {
  const recovery = task.recovery
  if (!recovery) return null
  const show =
    recovery.needs_repair ||
    recovery.notes.length > 0 ||
    recovery.can_resume ||
    recovery.can_reverify ||
    Boolean(recovery.message)
  if (!show) return null
  return (
    <div className="inspector__verify">
      恢复诊断：
      {recovery.needs_repair ? <b>需要修复</b> : '无需修复'}
      {recovery.pending_turn !== null && recovery.pending_turn !== undefined
        ? ` · 挂起轮次 ${recovery.pending_turn}`
        : ''}
      {recovery.message ? ` — ${recovery.message}` : ''}
      {recovery.notes.length > 0 && (
        <div className="inspector__meta">
          未完成调用：
          {recovery.notes.map((note) => `${note.tool || note.code}（${note.code}）`).join('、')}
        </div>
      )}
      {recovery.tool_outcome_unknown > 0 && (
        <div className="inspector__meta">
          结果未知的工具调用 {recovery.tool_outcome_unknown} 个（不会自动重放）
        </div>
      )}
    </div>
  )
}
