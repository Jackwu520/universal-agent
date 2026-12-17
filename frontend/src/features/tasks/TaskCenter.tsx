import { useCallback, useEffect, useMemo, useRef, useState } from 'react'

import { ApiError, api, errorText } from '../../core/api/client'
import { verificationSourceLabel } from '../../core/state/goal'
import type { SessionMeta } from '../../core/contracts/types'
import { Icon } from '../../shared/Icon'
import {
  TASK_STATUS_TONE,
  confirmConflictMessage,
  taskTitle,
  type TaskView,
} from './taskModel'
import { loadTaskOverview, loadTaskView } from './taskService'

interface TaskCenterProps {
  sessions: SessionMeta[]
  currentId: string | null
  /** 在任务详情里点「打开会话」：切回对话视图并选中该会话。 */
  onOpenSession: (id: string) => void
  /** 任务状态发生变化（停止/人工确认）后让外层刷新会话列表与当前会话。 */
  onChanged: () => void
  /** 外层递增此值触发重新扫描。 */
  refreshToken: number
}

const FILTERS: Array<{ key: 'all' | 'attention' | 'active' | 'done'; label: string }> = [
  { key: 'all', label: '全部' },
  { key: 'attention', label: '需要我处理' },
  { key: 'active', label: '进行中' },
  { key: 'done', label: '已结束' },
]

function matchesFilter(task: TaskView, filter: (typeof FILTERS)[number]['key']): boolean {
  if (filter === 'all') return true
  if (filter === 'attention') {
    return (
      task.status === 'waiting_approval' ||
      task.status === 'blocked' ||
      task.status === 'unverified' ||
      task.status === 'interrupted' ||
      task.status === 'exhausted'
    )
  }
  if (filter === 'active') {
    return task.status === 'running' || task.status === 'background' || task.status === 'paused'
  }
  return task.status === 'verified' || task.status === 'no_goal'
}

export function TaskCenter({
  sessions,
  currentId,
  onOpenSession,
  onChanged,
  refreshToken,
}: TaskCenterProps) {
  const [tasks, setTasks] = useState<TaskView[]>([])
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState<string | null>(null)
  const [notice, setNotice] = useState<string | null>(null)
  const [partial, setPartial] = useState(false)
  const [filter, setFilter] = useState<(typeof FILTERS)[number]['key']>('all')
  const [selectedId, setSelectedId] = useState<string | null>(null)
  const [detail, setDetail] = useState<TaskView | null>(null)
  const [detailError, setDetailError] = useState<string | null>(null)
  const [note, setNote] = useState('')
  const [busy, setBusy] = useState(false)
  const abortRef = useRef<AbortController | null>(null)

  const reload = useCallback(async () => {
    const controller = new AbortController()
    abortRef.current?.abort()
    abortRef.current = controller
    setLoading(true)
    try {
      const overview = await loadTaskOverview(sessions, { signal: controller.signal })
      if (controller.signal.aborted) return
      setTasks(overview.tasks)
      setPartial(overview.partial)
      setError(null)
    } catch (err) {
      if (controller.signal.aborted) return
      setError(errorText(err))
    } finally {
      if (!controller.signal.aborted) setLoading(false)
    }
  }, [sessions])

  useEffect(() => {
    void reload()
    return () => abortRef.current?.abort()
  }, [reload, refreshToken])

  // 轻量轮询：任务中心要能看到后台运行/审批/核验的最新后端状态（8 秒，页面隐藏时停）。
  useEffect(() => {
    const timer = window.setInterval(() => {
      if (document.visibilityState === 'visible') void reload()
    }, 8000)
    return () => window.clearInterval(timer)
  }, [reload])

  // 选中的任务跟随最新列表刷新；选中 id 失效时回落到第一个。
  useEffect(() => {
    const target =
      tasks.find((item) => item.sessionId === (selectedId ?? currentId)) ?? tasks[0] ?? null
    if (!target) {
      setDetail(null)
      return
    }
    if (target.sessionId !== selectedId) setSelectedId(target.sessionId)
    setDetail(target)
  }, [tasks, selectedId, currentId])

  const refreshDetail = useCallback(async (id: string) => {
    try {
      setDetail(await loadTaskView(id))
      setDetailError(null)
    } catch (err) {
      setDetailError(errorText(err))
    }
  }, [])

  // 详情打开时直接拉一次单任务视图，避免列表未收录（例如超过扫描上限的旧会话）。
  useEffect(() => {
    if (!selectedId) return
    if (tasks.some((item) => item.sessionId === selectedId)) return
    void refreshDetail(selectedId)
  }, [selectedId, tasks, refreshDetail])

  const visible = useMemo(
    () => tasks.filter((task) => matchesFilter(task, filter)),
    [tasks, filter],
  )

  const counts = useMemo(() => {
    const map: Record<string, number> = {}
    for (const task of tasks) map[task.status] = (map[task.status] ?? 0) + 1
    return map
  }, [tasks])

  const stop = useCallback(
    async (id: string) => {
      setBusy(true)
      try {
        const result = await api.cancel(id)
        setNotice(result.cancelled ? '已向后端发出停止请求' : '该会话当前没有在运行，未发送停止')
        await reload()
        await refreshDetail(id)
        onChanged()
      } catch (err) {
        setError(errorText(err))
      } finally {
        setBusy(false)
      }
    },
    [onChanged, refreshDetail, reload],
  )

  const confirm = useCallback(
    async (task: TaskView) => {
      const goal = task.goal
      if (!goal) return
      setBusy(true)
      setNotice(null)
      try {
        await api.confirmCompletion(task.sessionId, goal.id, goal.revision, note.trim() || undefined)
        setNotice('已写入人工确认（可审计的 manual 核验结论）')
        setNote('')
        await reload()
        await refreshDetail(task.sessionId)
        onChanged()
      } catch (err) {
        if (err instanceof ApiError && err.status === 409) {
          setNotice(confirmConflictMessage(err.code))
          await reload()
          await refreshDetail(task.sessionId)
          onChanged()
        } else {
          setError(errorText(err))
        }
      } finally {
        setBusy(false)
      }
    },
    [note, onChanged, refreshDetail, reload],
  )

  return (
    <div className="tasks">
      <header className="tasks__head">
        <div>
          <h2 className="tasks__title">任务中心</h2>
          <p className="tasks__sub">
            状态全部来自后端任务相位投影；<b>完成声明不等于已完成</b>，待核验的任务需要人工确认。
          </p>
        </div>
        <button type="button" className="btn btn--ghost" onClick={() => void reload()} disabled={loading}>
          <Icon name="refresh" size={14} />
          重新扫描
        </button>
      </header>

      <div className="tasks__chips" role="tablist" aria-label="任务筛选">
        {FILTERS.map((item) => {
          const count =
            item.key === 'all' ? tasks.length : tasks.filter((task) => matchesFilter(task, item.key)).length
          return (
            <button
              key={item.key}
              type="button"
              role="tab"
              aria-selected={filter === item.key}
              className={`tasks__chip${filter === item.key ? ' is-on' : ''}`}
              onClick={() => setFilter(item.key)}
            >
              {item.label}
              <span className="tasks__chipnum">{count}</span>
            </button>
          )
        })}
        {counts.unverified ? (
          <span className="tasks__hint">
            <Icon name="alert" size={12} /> {counts.unverified} 个任务等待核验
          </span>
        ) : null}
      </div>

      {error && (
        <div className="err" role="alert" onClick={() => setError(null)}>
          {error}
        </div>
      )}
      {partial && <div className="tasks__banner">部分会话读取失败，下列任务可能不完整。</div>}
      {notice && (
        <div className="tasks__banner tasks__banner--ok" role="status" onClick={() => setNotice(null)}>
          {notice}
        </div>
      )}

      <div className="tasks__body">
        <div className="tasks__list" aria-label="任务列表">
          {loading && tasks.length === 0 && <div className="tasks__empty">正在读取任务…</div>}
          {!loading && visible.length === 0 && (
            <div className="tasks__empty">
              <Icon name="zap" size={20} />
              <span>{tasks.length === 0 ? '还没有带目标的任务' : '这个筛选下没有任务'}</span>
              <span className="tasks__emptysub">
                在对话里让智能体用目标工具（或由用户入口）创建目标后，任务会出现在这里。
              </span>
            </div>
          )}
          {visible.map((task) => (
            <button
              key={task.sessionId}
              type="button"
              className={`taskcard${selectedId === task.sessionId ? ' is-on' : ''}`}
              onClick={() => {
                setSelectedId(task.sessionId)
                setDetail(task)
                setNotice(null)
                setDetailError(null)
              }}
            >
              <span className="taskcard__top">
                <span className="taskcard__title">{taskTitle(task)}</span>
                <span className={`taskpill taskpill--${TASK_STATUS_TONE[task.status]}`}>
                  {task.label}
                </span>
              </span>
              <span className="taskcard__meta">
                <span>{task.meta.session_id}</span>
                {task.goal && (
                  <span>
                    第 {task.goal.rounds_started}/{task.goal.max_rounds} 轮
                  </span>
                )}
                {task.approvals.length > 0 && <span>{task.approvals.length} 个待审批</span>}
              </span>
              {task.reason && <span className="taskcard__reason">{task.reason}</span>}
            </button>
          ))}
        </div>

        <section className="tasks__detail" aria-label="任务详情">
          {detailError && <div className="err">{detailError}</div>}
          {!detail ? (
            <div className="tasks__empty">
              <span>选择一个任务查看目标、计划、轮次与核验结论。</span>
            </div>
          ) : (
            <TaskDetail
              task={detail}
              busy={busy}
              note={note}
              onNote={setNote}
              onStop={() => void stop(detail.sessionId)}
              onConfirm={() => void confirm(detail)}
              onOpen={() => onOpenSession(detail.sessionId)}
            />
          )}
        </section>
      </div>
    </div>
  )
}

function TaskDetail({
  task,
  busy,
  note,
  onNote,
  onStop,
  onConfirm,
  onOpen,
}: {
  task: TaskView
  busy: boolean
  note: string
  onNote: (value: string) => void
  onStop: () => void
  onConfirm: () => void
  onOpen: () => void
}) {
  const goal = task.goal
  const verification = task.verification
  const acceptance = goal?.acceptance ?? null
  const done = task.todos.filter((item) => item.status === 'completed').length
  return (
    <div className="taskdetail">
      <div className="taskdetail__head">
        <div>
          <h3 className="taskdetail__title">{taskTitle(task)}</h3>
          <div className="taskdetail__sub">
            所属会话：{task.meta.title || '未命名会话'} · <code>{task.sessionId}</code>
          </div>
        </div>
        <span className={`taskpill taskpill--${TASK_STATUS_TONE[task.status]}`}>{task.label}</span>
      </div>

      {task.reason && (
        <div className={`taskdetail__reason taskdetail__reason--${TASK_STATUS_TONE[task.status]}`}>
          <Icon name="alert" size={14} />
          <span>{task.reason}</span>
        </div>
      )}

      <dl className="taskfact">
        <div>
          <dt>任务目标</dt>
          <dd>{goal ? goal.objective : '这个会话没有登记目标（只有对话轮次）。'}</dd>
        </div>
        <div>
          <dt>执行轮次</dt>
          <dd>
            {goal ? (
              <>
                已开始 {goal.rounds_started} / 上限 {goal.max_rounds} 轮 · 目标相位 {goal.phase}
              </>
            ) : (
              '—'
            )}
          </dd>
        </div>
        <div>
          <dt>执行时间</dt>
          <dd>
            {goal
              ? `创建 ${formatTime(goal.created_at)} · 更新 ${formatTime(goal.updated_at)}`
              : `会话创建 ${formatTime(task.meta.created)}`}
          </dd>
        </div>
        <div>
          <dt>核验结论</dt>
          <dd>
            {verification ? (
              <>
                <b>{verification.state}</b>（{verificationSourceLabel(verification.source)}） ·{' '}
                {verification.label}
                {verification.reason ? ` · ${verification.reason}` : ''}
                <span className="taskdetail__faint">
                  {verification.checkedAt
                    ? ` 核验于 ${formatTime(verification.checkedAt)}`
                    : verification.live
                      ? ' 结论来自后端实时核验'
                      : ''}
                </span>
                {verification.evidence.length > 0 && (
                  <span className="taskdetail__evidence">
                    证据：{verification.evidence.join('；')}
                  </span>
                )}
              </>
            ) : (
              '尚无核验结论（旧目标或尚未声明完成）'
            )}
          </dd>
        </div>
        {acceptance && (
          <div>
            <dt>权威验收条件</dt>
            <dd>
              {acceptance.conditions.length === 0 ? (
                <span className="taskdetail__faint">
                  没有可自动判断的条件（来源 {acceptance.source}）→ 只能人工确认
                </span>
              ) : (
                <ul className="taskdetail__list">
                  {acceptance.conditions.map((cond, index) => (
                    <li key={`${cond.kind}-${cond.path}-${index}`}>
                      <code>{cond.kind}</code> {cond.path}
                      {cond.value ? ` = ${JSON.stringify(cond.value)}` : ''}
                    </li>
                  ))}
                </ul>
              )}
            </dd>
          </div>
        )}
      </dl>

      <div className="taskdetail__section">
        <h4 className="taskdetail__h4">
          Todo 计划 <span className="taskdetail__faint">{task.todos.length ? `${done}/${task.todos.length} 完成` : ''}</span>
        </h4>
        {task.todos.length === 0 ? (
          <p className="taskdetail__faint">任务还没有 Todo 计划。</p>
        ) : (
          <ul className="taskdetail__todos">
            {task.todos.map((todo, index) => (
              <li key={`${todo.content}-${index}`} className={`is-${todo.status}`}>
                <span className="taskdetail__dot" aria-hidden="true" />
                <span>{todo.content}</span>
                <span className="taskdetail__faint">{todoStatusLabel(todo.status)}</span>
              </li>
            ))}
          </ul>
        )}
      </div>

      {task.approvals.length > 0 && (
        <div className="taskdetail__section">
          <h4 className="taskdetail__h4">等待审批（{task.approvals.length}）</h4>
          <ul className="taskdetail__list">
            {task.approvals.map((item) => (
              <li key={item.tool_call_id}>
                <code>{item.tool}</code> · {item.reason || '需要确认'}
                {item.danger ? `（风险 ${item.danger}）` : ''}
              </li>
            ))}
          </ul>
          <p className="taskdetail__faint">审批需要在对话页的审批弹窗里处理，任务中心只展示真实待审批项。</p>
        </div>
      )}

      {task.canConfirm && (
        <div className="taskdetail__section taskdetail__confirm">
          <h4 className="taskdetail__h4">人工确认完成</h4>
          <p className="taskdetail__faint">
            仅确认「已完成但未通过核验」的目标。提交时会带上后端的真实目标 ID 与修订版本
            {goal ? `（${goal.id} @ r${goal.revision}）` : ''}，若期间被修改会拒绝且不修改状态。
          </p>
          <div className="taskdetail__confirmrow">
            <input
              className="field__input"
              value={note}
              onChange={(event) => onNote(event.target.value)}
              placeholder="确认备注（可选，会写入审计记录）"
              aria-label="人工确认备注"
            />
            <button type="button" className="btn btn--primary" onClick={onConfirm} disabled={busy}>
              <Icon name="check" size={14} />
              确认已完成
            </button>
          </div>
        </div>
      )}

      <div className="taskdetail__actions">
        <button type="button" className="btn btn--ghost" onClick={onOpen}>
          <Icon name="message" size={14} />
          打开会话
        </button>
        {task.canStop && (
          <button type="button" className="btn btn--danger" onClick={onStop} disabled={busy}>
            <Icon name="stop" size={13} />
            停止任务
          </button>
        )}
        {task.status === 'paused' && (
          <span className="taskdetail__faint">
            目标处于暂停相位；后端当前未提供前端「继续/恢复」接口，请回到会话由智能体工具恢复。
          </span>
        )}
        {task.status === 'background' && (
          <span className="taskdetail__faint">
            后台驱动器正在推进该目标；刷新或断线不会让它变成完成。
          </span>
        )}
      </div>
    </div>
  )
}

function todoStatusLabel(status: string): string {
  if (status === 'completed') return '完成'
  if (status === 'in_progress') return '进行中'
  return '待办'
}

function formatTime(iso: string | undefined | null): string {
  if (!iso) return '—'
  const date = new Date(iso)
  if (Number.isNaN(date.getTime())) return iso
  const pad = (n: number) => String(n).padStart(2, '0')
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())} ${pad(date.getHours())}:${pad(date.getMinutes())}`
}
