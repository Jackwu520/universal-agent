import { useCallback, useEffect, useMemo, useRef, useState } from 'react'

import { ApiError, api, errorText } from '../../core/api/client'
import { conditionText, verificationSourceLabel } from '../../core/state/goal'
import type { SessionMeta, TaskAggregateItem } from '../../core/contracts/types'
import { Icon } from '../../shared/Icon'
import {
  TASK_STATUS_TONE,
  confirmConflictMessage,
  taskTitle,
  type TaskView,
} from './taskModel'
import { loadTaskDetail, loadTaskOverview, loadTaskPage, mergeTaskViews } from './taskService'

interface TaskCenterProps {
  sessions: SessionMeta[]
  currentId: string | null
  /** 在任务详情里点「打开会话」：切回对话视图并选中该会话。 */
  onOpenSession: (id: string) => void
  /** 任务状态发生变化（停止/人工确认/控制）后让外层刷新会话列表与当前会话。 */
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

const PAGE_SIZE = 50

type TaskBucket = 'attention' | 'active' | 'done'

/** 收件箱分组标题（与状态胶囊文案区分，避免同一状态词在列表里重复出现）。 */
const TASK_BUCKET_TITLE: Record<TaskBucket, string> = {
  attention: '需要你决定',
  active: '正在运行',
  done: '已结束',
}

type GoalAction =
  | 'pause'
  | 'resume'
  | 'cancel'
  | 'clear'
  | 'reverify'
  | 'archive'
  | 'verify'
type CancelScope = 'turn' | 'driver'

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
  return (
    task.status === 'verified' ||
    task.status === 'no_goal' ||
    task.status === 'cancelled' ||
    task.status === 'archived'
  )
}

const GOAL_ACTION_TEXT: Record<GoalAction, string> = {
  pause: '已暂停任务（后端相位已更新）',
  resume: '已恢复任务（后端会继续驱动）',
  cancel: '已取消任务（后端驱动已停止）',
  clear: '已清除目标（旧会话）',
  reverify: '已提交系统重新核验（由后端权威核验器重算）',
  archive: '已归档任务',
  verify: '已写入人工核验结论（用户人工确认，非系统重新核验）',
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
  const [source, setSource] = useState<'api' | 'legacy'>('api')
  const [truncated, setTruncated] = useState(false)
  const [scanned, setScanned] = useState(0)
  const [nextCursor, setNextCursor] = useState<string | null>(null)
  const [loadingMore, setLoadingMore] = useState(false)
  const [filter, setFilter] = useState<(typeof FILTERS)[number]['key']>('all')
  const [selectedId, setSelectedId] = useState<string | null>(null)
  const [detail, setDetail] = useState<TaskView | null>(null)
  const [detailError, setDetailError] = useState<string | null>(null)
  const [subagents, setSubagents] = useState<TaskAggregateItem[]>([])
  const [note, setNote] = useState('')
  const [busy, setBusy] = useState(false)
  const abortRef = useRef<AbortController | null>(null)

  const reload = useCallback(async () => {
    const controller = new AbortController()
    abortRef.current?.abort()
    abortRef.current = controller
    setLoading(true)
    try {
      const overview = await loadTaskOverview(sessions, {
        signal: controller.signal,
        limit: PAGE_SIZE,
      })
      if (controller.signal.aborted) return
      setTasks(overview.tasks)
      setPartial(overview.partial)
      setSource(overview.source)
      setTruncated(overview.truncated)
      setScanned(overview.scanned)
      setNextCursor(overview.nextCursor)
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

  // 「加载更多」：请求/映射/去重合并统一收口在 taskService，组件只维护加载状态。
  const loadMore = useCallback(async () => {
    if (!nextCursor || loadingMore) return
    setLoadingMore(true)
    try {
      const page = await loadTaskPage(nextCursor, PAGE_SIZE)
      setTasks((prev) => mergeTaskViews(prev, page.tasks))
      setNextCursor(page.nextCursor)
      setTruncated(page.truncated)
    } catch (err) {
      setError(errorText(err))
    } finally {
      setLoadingMore(false)
    }
  }, [loadingMore, nextCursor])

  // 选中的任务跟随最新列表刷新；选中 task_id 失效时回落到第一个。
  useEffect(() => {
    const target =
      tasks.find((item) => item.taskId === selectedId) ??
      tasks.find((item) => item.sessionId === currentId) ??
      tasks[0] ??
      null
    if (!target) {
      setDetail(null)
      return
    }
    if (target.taskId !== selectedId) setSelectedId(target.taskId)
    // 列表轮询刷新时不要用聚合项覆盖完整详情（会丢失 acceptance / todo / 恢复诊断）。
    setDetail((prev) => (prev && prev.taskId === target.taskId ? prev : target))
  }, [tasks, selectedId, currentId])

  // 详情 + 子代理一次读取（聚合记录不再重复请求；子代理失败不影响详情）。
  const refreshDetail = useCallback(async (taskId: string) => {
    try {
      const { view, subagents: subs } = await loadTaskDetail(taskId)
      setDetail(view)
      setSubagents(subs)
      setDetailError(null)
    } catch (err) {
      setDetailError(errorText(err))
    }
  }, [])

  // 选中任务后总是拉一次完整详情（聚合列表没有 acceptance / todo / 恢复诊断细节）。
  useEffect(() => {
    if (!selectedId) return
    void refreshDetail(selectedId)
  }, [selectedId, refreshDetail, refreshToken])

  // 轻量轮询：任务列表与当前详情一起同步后端状态（8 秒，页面隐藏时停）。
  useEffect(() => {
    const timer = window.setInterval(() => {
      if (document.visibilityState !== 'visible') return
      void reload()
      if (selectedId) void refreshDetail(selectedId)
    }, 8000)
    return () => window.clearInterval(timer)
  }, [reload, refreshDetail, selectedId])

  const visible = useMemo(
    () => tasks.filter((task) => matchesFilter(task, filter)),
    [tasks, filter],
  )

  const counts = useMemo(() => {
    const map: Record<string, number> = {}
    for (const task of tasks) map[task.status] = (map[task.status] ?? 0) + 1
    return map
  }, [tasks])

  // 收件箱式分组：需要你决定 / 正在运行 / 已结束。分组口径与筛选 chip 完全一致。
  const bucketCounts = useMemo(
    () => ({
      attention: tasks.filter((task) => matchesFilter(task, 'attention')).length,
      active: tasks.filter((task) => matchesFilter(task, 'active')).length,
      done: tasks.filter((task) => matchesFilter(task, 'done')).length,
    }),
    [tasks],
  )
  const pendingTotal = useMemo(
    () => tasks.reduce((sum, task) => sum + task.pendingApprovals, 0),
    [tasks],
  )
  const groups = useMemo(() => {
    const order: TaskBucket[] = filter === 'all' ? ['attention', 'active', 'done'] : [filter]
    return order
      .map((key) => ({ key, items: visible.filter((task) => matchesFilter(task, key)) }))
      .filter((group) => group.items.length > 0)
  }, [filter, visible])

  /**
   * 任务控制统一执行器（R19）：统一忙碌态、操作前反馈清理、成功提示、409 版本/提案冲突
   * 处理与失败提示，以及成功/冲突后的列表 + 详情刷新、备注清理与外层通知。
   * `perform` 返回要展示的成功提示；返回 null 表示当前任务不适用该操作（不刷新直接结束）。
   */
  const runTaskAction = useCallback(
    async (
      task: TaskView,
      perform: () => Promise<string | null>,
      { clearNote = false }: { clearNote?: boolean } = {},
    ) => {
      const taskId = task.taskId
      const refreshAfterAction = async () => {
        await reload()
        await refreshDetail(taskId)
        onChanged()
      }
      setBusy(true)
      setNotice(null)
      setError(null)
      try {
        const message = await perform()
        if (message === null) return
        setNotice(message)
        if (clearNote) setNote('')
        await refreshAfterAction()
      } catch (err) {
        if (err instanceof ApiError && err.status === 409) {
          // 版本/提案身份冲突：后端未改状态，提示原因并刷新到最新状态再让用户重试。
          setNotice(confirmConflictMessage(err.code))
          await refreshAfterAction()
        } else {
          setError(errorText(err))
        }
      } finally {
        setBusy(false)
      }
    },
    [onChanged, refreshDetail, reload],
  )

  const stop = useCallback(
    (task: TaskView) =>
      runTaskAction(task, async () => {
        if (task.source === 'unified') {
          // 正式任务按 task_id 走统一取消链。
          await api.taskControl(task.taskId, 'cancel', note.trim() || undefined)
          return '已按 task_id 向后端发出取消请求'
        }
        // 旧 Goal-only 会话沿用会话取消接口，按后端回执如实提示。
        const result = await api.cancel(task.sessionId)
        return result.cancelled ? '已向后端发出停止请求' : '该会话当前没有在运行，未发送停止'
      }),
    [note, runTaskAction],
  )

  const cancelScope = useCallback(
    (task: TaskView, scope: CancelScope) =>
      runTaskAction(task, async () => {
        const result = await api.cancel(task.sessionId, scope)
        if (scope === 'turn') {
          return result.cancelled ? '已停止当前前台轮次' : '当前没有在跑的前台轮次'
        }
        return result.driver_stopped
          ? '已停止后台驱动并暂停目标'
          : result.goal_paused
            ? '没有在途驱动；已暂停目标相位'
            : '没有在途的后台驱动'
      }),
    [runTaskAction],
  )

  const control = useCallback(
    (task: TaskView, action: GoalAction) =>
      runTaskAction(
        task,
        async () => {
          const goal = task.goal
          const reason = note.trim() || undefined
          if (task.source === 'unified') {
            // 正式任务：全部按 task_id 调统一任务 API，不再借会话 Goal 裁决。
            if (action === 'pause' || action === 'resume' || action === 'cancel' || action === 'archive') {
              await api.taskControl(task.taskId, action, reason)
              return GOAL_ACTION_TEXT[action]
            }
            if (action === 'verify') {
              await api.taskVerify(task.taskId, { verified: true, reason: reason ?? '' })
              return GOAL_ACTION_TEXT.verify
            }
            if (action === 'reverify') {
              // B3/D1：重新核验必须由后端权威验收器重算，前端不得写 verified:true 冒充。
              const result = await api.taskReverify(task.taskId, reason ?? '')
              const verified = result?.task?.verification?.verified === true
              const detail = result?.task?.verification?.reason || (verified ? '验收条件满足' : '验收条件未满足')
              return verified ? `系统重新核验通过：${detail}` : `系统重新核验未通过：${detail}`
            }
            // 其余动作（如 clear）没有统一任务接口，沿用按取消处理。
            await api.taskControl(task.taskId, 'cancel', reason)
            return GOAL_ACTION_TEXT[action]
          }
          // 旧 Goal-only 会话：只读兼容投影，控制走原有会话 Goal 接口（goal_id + revision 做 CAS）。
          if (!goal) return null
          if (action === 'reverify') {
            const result = await api.reverifyGoal(task.sessionId, goal.id, goal.revision)
            return result.verified
              ? `重新核验通过：${result.reason || '验收条件满足'}`
              : `重新核验未通过：${result.reason || '验收条件不满足'}`
          }
          if (action === 'archive' || action === 'verify') return null
          const fn =
            action === 'pause'
              ? api.pauseGoal
              : action === 'resume'
                ? api.resumeGoal
                : api.clearGoal
          await fn(task.sessionId, goal.id, goal.revision, reason)
          return GOAL_ACTION_TEXT[action]
        },
        { clearNote: true },
      ),
    [note, runTaskAction],
  )

  const amend = useCallback(
    (task: TaskView, requirements: string[]) =>
      runTaskAction(
        task,
        async () => {
          // B3/D2=A：提交完整 requirements 列表（保留原条目 + 编辑/追加/明确删除），
          // 不再用单条备注覆盖原列表；后端 PATCH /brief 契约保持不变。
          await api.taskAmend(task.taskId, {
            requirements,
            ...(task.revision ? { expected_revision: task.revision } : {}),
            reason: note.trim() || '用户修改任务要求',
          })
          return `已提交要求变更（完整写入 ${requirements.length} 条 requirements）`
        },
        { clearNote: true },
      ),
    [note, runTaskAction],
  )

  const confirm = useCallback(
    (task: TaskView) =>
      runTaskAction(
        task,
        async () => {
          const goal = task.goal
          if (task.source === 'unified') {
            await api.taskVerify(task.taskId, { verified: true, reason: note.trim() || '人工核验通过' })
            return '已写入人工确认结论（由用户确认，非系统重新核验）'
          }
          if (!goal) return null
          await api.confirmCompletion(task.sessionId, goal.id, goal.revision, note.trim() || undefined)
          return '已写入人工确认（可审计的 manual 核验结论）'
        },
        { clearNote: true },
      ),
    [note, runTaskAction],
  )

  const briefChange = useCallback(
    (task: TaskView, action: 'confirm' | 'reject') => {
      // FIX-05：任务要求变更提案的用户确认入口——不需要手工构造 PATCH 或复制令牌。
      // CLOSE-03：必须携带页面当前展示的 proposal_hash；后台已换成新提案时后端
      // 返回 409，提示用户刷新后基于最新提案重新决定。
      const proposalHash = task.briefChangeProposal?.proposal_hash
      if (!proposalHash) {
        setError('提案身份缺失，请刷新任务列表后重试')
        return
      }
      return runTaskAction(
        task,
        async () => {
          if (action === 'confirm') {
            await api.taskBriefChangeConfirm(task.taskId, proposalHash)
            return '已确认任务要求变更，新要求已生效'
          }
          await api.taskBriefChangeReject(task.taskId, proposalHash, note.trim() || undefined)
          return '已拒绝变更提案，保留原任务要求'
        },
        { clearNote: true },
      )
    },
    [note, runTaskAction],
  )

  const selectTask = useCallback((task: TaskView) => {
    setSelectedId(task.taskId)
    setDetail((prev) => (prev && prev.taskId === task.taskId ? prev : task))
    setNotice(null)
    setDetailError(null)
  }, [])

  /**
   * 收件箱行动卡的主按钮：只放后端真实支持的一步动作。
   * 审批仍去对话页的审批弹窗处理（任务中心没有审批接口）；待核验可直接人工确认；中断/阻塞/暂停可恢复。
   */
  const quickActionFor = useCallback(
    (task: TaskView): { label: string; hint: string; run: () => void } | null => {
      if (task.status === 'waiting_approval' || task.pendingApprovals > 0) {
        return {
          label: '去批准',
          hint: '审批在对话页的审批弹窗里处理',
          run: () => onOpenSession(task.sessionId),
        }
      }
      if (task.status === 'unverified' && task.canConfirm) {
        return {
          label: '确认已完成',
          hint: '按当前核验结论人工确认（不等同于系统重新核验）',
          run: () => void confirm(task),
        }
      }
      if (
        (task.status === 'interrupted' || task.status === 'blocked' || task.status === 'paused') &&
        task.canResume
      ) {
        return { label: '恢复', hint: '让后端继续推进', run: () => void control(task, 'resume') }
      }
      return null
    },
    [confirm, control, onOpenSession],
  )

  return (
    <div className="tasks">
      <header className="tasks__head">
        <div>
          <h2 className="tasks__title">任务中心</h2>
          <p className="tasks__sub">
            先看需要你决定的事；点开任意一条，在右侧查看目标、验收条件、计划与产出。状态全部来自后端任务投影，完成声明不等于已完成。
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
        {source === 'api' && (
          <span className="tasks__hint tasks__hint--faint">聚合接口 · 已扫描 {scanned} 个会话</span>
        )}
      </div>

      {error && (
        <div className="err" role="alert" onClick={() => setError(null)}>
          {error}
        </div>
      )}
      {truncated && (
        <div className="tasks__banner">
          会话数量超过后端有界扫描上限，更早的会话未纳入本次聚合；可打开具体会话查看任务。
        </div>
      )}
      {partial && <div className="tasks__banner">部分会话读取失败，下列任务可能不完整。</div>}
      {notice && (
        <div className="tasks__banner tasks__banner--ok" role="status" onClick={() => setNotice(null)}>
          {notice}
        </div>
      )}

      <div className="tasks__body">
        <div className="tasks__list tasks__list--inbox" aria-label="任务列表">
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
          {!loading && visible.length > 0 && (
            <div className="tinbox">
              <div className="tstats" aria-label="任务概览">
                <div className="tstat">
                  <b className={bucketCounts.attention ? 'is-warn' : ''}>{bucketCounts.attention}</b>
                  <span>待我处理</span>
                </div>
                <div className="tstat">
                  <b className={bucketCounts.active ? 'is-run' : ''}>{bucketCounts.active}</b>
                  <span>进行中</span>
                </div>
                <div className="tstat">
                  <b>{pendingTotal}</b>
                  <span>待审批</span>
                </div>
                <div className="tstat">
                  <b>{bucketCounts.done}</b>
                  <span>已结束</span>
                </div>
              </div>

              {groups.map((group) => (
                <section
                  key={group.key}
                  className={`tgroup tgroup--${group.key}`}
                  aria-label={TASK_BUCKET_TITLE[group.key]}
                >
                  <div className="tgroup__head">
                    <h3 className="tgroup__title">{TASK_BUCKET_TITLE[group.key]}</h3>
                    <span className="tgroup__num">{group.items.length}</span>
                  </div>
                  {group.key === 'attention'
                    ? group.items.map((task) => {
                        const action = quickActionFor(task)
                        const picked = selectedId === task.taskId
                        return (
                          <article
                            key={task.taskId}
                            className={`taskcard taskcard--action card--${TASK_STATUS_TONE[task.status]}${picked ? ' is-on' : ''}`}
                          >
                            <button
                              type="button"
                              className="taskcard__pick"
                              onClick={() => selectTask(task)}
                              aria-pressed={picked}
                            >
                              <span className="taskcard__top">
                                <span className="taskcard__title">{taskTitle(task)}</span>
                                <span className={`taskpill taskpill--${TASK_STATUS_TONE[task.status]}`}>
                                  {task.label}
                                </span>
                              </span>
                              <span className="taskcard__meta">
                                <span>{task.source === 'unified' ? '统一任务' : '旧会话'}</span>
                                {task.goal && (
                                  <span>
                                    第 {task.goal.rounds_started}/{task.goal.max_rounds} 轮
                                  </span>
                                )}
                                {task.pendingApprovals > 0 && (
                                  <span>{task.pendingApprovals} 个待审批</span>
                                )}
                                <span>{formatTime(task.goal?.updated_at ?? task.meta.created)}</span>
                              </span>
                              {task.reason && (
                                <span className="taskcard__reason">{task.reason}</span>
                              )}
                            </button>
                            {action && (
                              <div className="taskcard__side">
                                <button
                                  type="button"
                                  className="btn btn--primary btn--tiny"
                                  title={action.hint}
                                  disabled={busy}
                                  onClick={action.run}
                                >
                                  {action.label}
                                </button>
                              </div>
                            )}
                          </article>
                        )
                      })
                    : group.items.map((task) => (
                        <button
                          key={task.taskId}
                          type="button"
                          className={`taskcard taskcard--compact${selectedId === task.taskId ? ' is-on' : ''}`}
                          onClick={() => selectTask(task)}
                        >
                          <span className="taskcard__top">
                            <span className="taskcard__title">{taskTitle(task)}</span>
                            <span className={`taskpill taskpill--${TASK_STATUS_TONE[task.status]}`}>
                              {task.label}
                            </span>
                          </span>
                          <span className="taskcard__meta">
                            {task.goal && (
                              <span>
                                第 {task.goal.rounds_started}/{task.goal.max_rounds} 轮
                              </span>
                            )}
                            {task.pendingApprovals > 0 && (
                              <span>{task.pendingApprovals} 个待审批</span>
                            )}
                            <span>{formatTime(task.goal?.updated_at ?? task.meta.created)}</span>
                          </span>
                          {task.reason && <span className="taskcard__reason">{task.reason}</span>}
                        </button>
                      ))}
                </section>
              ))}

              {nextCursor && source === 'api' && (
                <button
                  type="button"
                  className="btn btn--ghost"
                  onClick={() => void loadMore()}
                  disabled={loadingMore}
                >
                  {loadingMore ? '加载中…' : '加载更多任务'}
                </button>
              )}
            </div>
          )}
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
              subagents={subagents}
              onNote={setNote}
              onStop={() => void stop(detail)}
              onCancelScope={(scope) => void cancelScope(detail, scope)}
              onControl={(action) => void control(detail, action)}
              onConfirm={() => void confirm(detail)}
              onAmend={(requirements) => void amend(detail, requirements)}
              onBriefChange={(action) => void briefChange(detail, action)}
              onOpen={() => {
                if (detail.sessionId) onOpenSession(detail.sessionId)
              }}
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
  subagents,
  onNote,
  onStop,
  onCancelScope,
  onControl,
  onConfirm,
  onAmend,
  onBriefChange,
  onOpen,
}: {
  task: TaskView
  busy: boolean
  note: string
  subagents: TaskAggregateItem[]
  onNote: (value: string) => void
  onStop: () => void
  onCancelScope: (scope: CancelScope) => void
  onControl: (action: GoalAction) => void
  onConfirm: () => void
  onAmend: (requirements: string[]) => void
  onBriefChange: (action: 'confirm' | 'reject') => void
  onOpen: () => void
}) {
  const goal = task.goal
  const verification = task.verification
  const acceptance = goal?.acceptance ?? null
  const done = task.todos.filter((item) => item.status === 'completed').length
  const recovery = task.recovery
  const briefRequirementsKey = (task.brief?.requirements ?? []).join('\u0000')
  const draftKey = `${task.taskId}\u0000${task.requirementsVersion ?? ''}\u0000${briefRequirementsKey}`
  const [amendDraft, setAmendDraft] = useState<{ key: string; items: string[] }>(() => ({
    key: draftKey,
    items: [...(task.brief?.requirements ?? [])],
  }))
  const [amendError, setAmendError] = useState<string | null>(null)
  // 任务 / 要求版本 / 权威 requirements 内容变化时重置草稿；普通轮询刷新不覆盖用户编辑。
  const draftRequirements =
    amendDraft.key === draftKey ? amendDraft.items : [...(task.brief?.requirements ?? [])]
  const editRequirements = (update: (prev: string[]) => string[]) => {
    setAmendError(null)
    setAmendDraft((prev) => {
      const base = prev.key === draftKey ? prev.items : [...(task.brief?.requirements ?? [])]
      return { key: draftKey, items: update(base) }
    })
  }
  const updateRequirement = (index: number, value: string) => {
    editRequirements((prev) => prev.map((item, itemIndex) => (itemIndex === index ? value : item)))
  }
  const addRequirement = () => {
    editRequirements((prev) => [...prev, ''])
  }
  const removeRequirement = (index: number) => {
    editRequirements((prev) => prev.filter((_, itemIndex) => itemIndex !== index))
  }
  const submitAmend = () => {
    // R3-2：删除必须有明确用户意图（点「删除」按钮）。清空输入框只是把条目改成空
    // 内容，不能在下标过滤时被静默丢弃——空条目阻止提交并要求填写或显式删除。
    const trimmed = draftRequirements.map((item) => item.trim())
    const blankIndex = trimmed.findIndex((item) => item.length === 0)
    if (blankIndex >= 0) {
      setAmendError(
        `第 ${blankIndex + 1} 条要求内容为空：请填写内容，或点击「删除」明确移除该条目`,
      )
      return
    }
    setAmendError(null)
    onAmend(trimmed)
  }
  const recoveryWorthShowing =
    recovery !== null &&
    (recovery.needs_repair ||
      recovery.notes.length > 0 ||
      recovery.can_resume ||
      recovery.can_reverify ||
      Boolean(recovery.message))
  const pendingCount = task.pendingApprovals > 0 ? task.pendingApprovals : task.approvals.length

  return (
    <div className="taskdetail">
      <div className="taskdetail__head">
        <div>
          <h3 className="taskdetail__title">{taskTitle(task)}</h3>
          <div className="taskdetail__sub">
            {task.source === 'unified' ? '统一任务' : '旧会话兼容投影'}
            {task.goal ? ` · 第 ${task.goal.rounds_started}/${task.goal.max_rounds} 轮` : ''}
            {task.revision !== null && ` · 修订 r${task.revision}`}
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

      {task.source === 'unified' && task.briefChangeProposal && (
        <div className="taskdetail__section taskdetail__recovery" role="region" aria-label="任务要求变更确认">
          <h4 className="taskdetail__h4">
            任务要求变更确认
            <span className="taskpill taskpill--warn">待确认</span>
          </h4>
          <p className="taskdetail__faint">
            当前任务：<b>{taskTitle(task)}</b>（<code>{task.taskId}</code>）· 原要求版本 r
            {task.briefChangeProposal.base_version ?? task.requirementsVersion ?? '?'} → 提案基于该版本
          </p>
          <p className="taskdetail__faint">
            变更来源：模型提案（绑定真实用户消息 seq={task.briefChangeProposal.source_event_seq ?? '?'}）
            {task.briefChangeProposal.reason ? ` · 理由：${task.briefChangeProposal.reason}` : ''}
          </p>
          <dl className="taskfact">
            <div>
              <dt>原要求</dt>
              <dd>
                {task.brief?.requirements?.length
                  ? task.brief.requirements.map((item, index) => <div key={index}>- {item}</div>)
                  : '（原任务书没有登记具体要求条目）'}
              </dd>
            </div>
            <div>
              <dt>新要求（提案）</dt>
              <dd>
                {Array.isArray(task.briefChangeProposal.patch.requirements) &&
                task.briefChangeProposal.patch.requirements.length ? (
                  (task.briefChangeProposal.patch.requirements as string[]).map((item, index) => (
                    <div key={index}>- {item}</div>
                  ))
                ) : (
                  <span className="taskdetail__faint">提案不修改要求条目</span>
                )}
                {typeof task.briefChangeProposal.patch.objective === 'string' &&
                  task.briefChangeProposal.patch.objective && (
                    <div className="taskdetail__faint">新目标：{task.briefChangeProposal.patch.objective}</div>
                  )}
                {Array.isArray(task.briefChangeProposal.patch.deliverables) &&
                  task.briefChangeProposal.patch.deliverables.length > 0 && (
                    <div>
                      受影响交付物：
                      {(task.briefChangeProposal.patch.deliverables as string[]).join('、')}
                    </div>
                  )}
                {Array.isArray(task.briefChangeProposal.patch.acceptance) &&
                  task.briefChangeProposal.patch.acceptance.length > 0 && (
                    <div>
                      受影响验收条件：
                      {(task.briefChangeProposal.patch.acceptance as Array<{ kind: string; path: string }>)
                        .map((cond) => `${cond.kind} ${cond.path}`)
                        .join('；')}
                    </div>
                  )}
              </dd>
            </div>
          </dl>
          <p className="taskdetail__faint">
            确认后新要求立即生效并提升要求版本；拒绝则保留原任务要求并结束提案。变更不会绕过验收核验。
          </p>
          <div style={{ display: 'flex', gap: 8 }}>
            <button
              type="button"
              className="btn"
              disabled={busy}
              onClick={() => onBriefChange('confirm')}
            >
              确认修改
            </button>
            <button
              type="button"
              className="btn btn--ghost"
              disabled={busy}
              onClick={() => onBriefChange('reject')}
            >
              拒绝修改
            </button>
          </div>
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
                      <code>{cond.kind}</code> {conditionText(cond)}
                    </li>
                  ))}
                </ul>
              )}
            </dd>
          </div>
        )}
      </dl>

      <details className="taskdetail__tech">
        <summary>技术字段：四态 · 任务 ID · 修订号（排障时看）</summary>
        <dl className="taskfact">
          <div>
            <dt>四态（权威）</dt>
            <dd>
              status=<b>{task.taskStatus}</b> · verification=<b>{task.verificationState}</b> · run_state=
              <b>{task.runState}</b> · notify_state=<b>{task.notifyState}</b>
              {task.requirementsVersion !== null && <> · 要求版本 r{task.requirementsVersion}</>}
            </dd>
          </div>
          <div>
            <dt>标识</dt>
            <dd>
              任务 ID：<code>{task.taskId}</code>
              {task.sessionId && (
                <>
                  <br />
                  主会话：<code>{task.sessionId}</code>
                </>
              )}
            </dd>
          </div>
        </dl>
      </details>

      {recoveryWorthShowing && recovery && (
        <div className="taskdetail__section taskdetail__recovery">
          <h4 className="taskdetail__h4">
            恢复诊断
            {recovery.needs_repair && <span className="taskpill taskpill--danger">需要修复</span>}
          </h4>
          {recovery.message && <p>{recovery.message}</p>}
          {recovery.pending_turn !== null && (
            <p className="taskdetail__faint">
              未收尾轮次：turn {recovery.pending_turn}
            </p>
          )}
          {recovery.notes.length > 0 && (
            <ul className="taskdetail__list">
              {recovery.notes.map((item, index) => (
                <li key={`${item.code}-${item.tool}-${index}`}>
                  <code>{item.code}</code> {item.tool}
                  <span className="taskdetail__faint">
                    {' '}
                    · 参数 {JSON.stringify(item.arguments)}
                  </span>
                </li>
              ))}
            </ul>
          )}
          <p className="taskdetail__faint">
            未定论工具 {recovery.tool_outcome_unknown} 个 · 未开始 {recovery.tool_not_started} 个。
            恢复不会自动重放结果未知或可能已产生副作用的工具调用。
          </p>
        </div>
      )}

      <div className="taskdetail__section">
        <h4 className="taskdetail__h4">
          Todo 计划 <span className="taskdetail__faint">{task.todos.length ? `${done}/${task.todos.length} 完成` : ''}</span>
        </h4>
        {task.todos.length === 0 ? (
          <p className="taskdetail__faint">任务还没有 Todo 计划（或聚合列表尚未加载会话细节）。</p>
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

      <div className="taskdetail__section taskdetail__deliver">
        <h4 className="taskdetail__h4">产出与交付</h4>
        <p className="taskdetail__faint">
          当前后端未提供产物字段；任务产出的文件、报告或变更请到会话里查看。
        </p>
      </div>

      {pendingCount > 0 && (
        <div className="taskdetail__section">
          <h4 className="taskdetail__h4">等待审批（{pendingCount}）</h4>
          {task.approvals.length > 0 ? (
            <ul className="taskdetail__list">
              {task.approvals.map((item) => (
                <li key={item.tool_call_id}>
                  <code>{item.tool}</code> · {item.reason || '需要确认'}
                  {item.danger ? `（风险 ${item.danger}）` : ''}
                  {item.must_confirm ? ' · 必须逐次确认' : ''}
                </li>
              ))}
            </ul>
          ) : (
            <p className="taskdetail__faint">后端报告有 {pendingCount} 个待审批调用。</p>
          )}
          <p className="taskdetail__faint">审批需要在对话页的审批弹窗里处理，任务中心只展示真实待审批项。</p>
        </div>
      )}

      {subagents.length > 0 && (
        <div className="taskdetail__section">
          <h4 className="taskdetail__h4">子代理（{subagents.length}）</h4>
          <ul className="taskdetail__list">
            {subagents.map((item) => (
              <li key={item.session_id}>
                <code>{item.session_id}</code>
                {item.readonly ? ' · 只读' : ''}
                <span className="taskdetail__faint">
                  {' '}
                  · {item.status || item.task_status}
                  {typeof item.tool_calls === 'number' ? ` · ${item.tool_calls} 次工具调用` : ''}
                </span>
                {item.objective && (
                  <div className="taskdetail__sub">任务：{item.objective}</div>
                )}
                {item.summary && (
                  <div className="taskdetail__reason">结果：{item.summary}</div>
                )}
              </li>
            ))}
          </ul>
        </div>
      )}

      {(task.canConfirm || task.canPause || task.canResume || task.canClear || task.canReverify || task.canCancelTurn || task.canCancelDriver || task.canCancel || task.canArchive || task.canAmend || task.canVerify) && (
        <div className="taskdetail__section taskdetail__confirm">
          <h4 className="taskdetail__h4">任务控制</h4>
          <p className="taskdetail__faint">
            {task.source === 'unified'
              ? `正式任务按 task_id（${task.taskId}）调用统一任务接口${task.revision ? `，要求版本 r${task.revision} 做 CAS` : ''}。`
              : `旧 Goal-only 会话按目标 ID 与修订版本${goal ? `（${goal.id} @ r${goal.revision}）` : ''}操作。`}
          </p>
          <div className="taskdetail__confirmrow">
            <input
              className="field__input"
              value={note}
              onChange={(event) => onNote(event.target.value)}
              placeholder="备注（可选，写入暂停/恢复/确认记录）"
              aria-label={task.canConfirm ? '人工确认备注' : '任务控制备注'}
            />
            <div className="taskdetail__actionrow">
              {task.canPause && (
                <button
                  type="button"
                  className="btn"
                  onClick={() => onControl('pause')}
                  disabled={busy}
                >
                  暂停目标
                </button>
              )}
              {task.canResume && (
                <button
                  type="button"
                  className="btn btn--primary"
                  onClick={() => onControl('resume')}
                  disabled={busy}
                >
                  恢复目标
                </button>
              )}
              {task.canReverify && (
                <button
                  type="button"
                  className="btn"
                  onClick={() => onControl('reverify')}
                  disabled={busy}
                  title="由后端权威验收器重新核验（不伪造人工通过）"
                >
                  重新核验
                </button>
              )}
              {task.canConfirm && (
                <button
                  type="button"
                  className="btn btn--primary"
                  onClick={onConfirm}
                  disabled={busy}
                  title="人工确认完成（由用户确认，非系统重新核验）"
                >
                  <Icon name="check" size={14} />
                  人工确认已完成
                </button>
              )}
              {task.canClear && (
                <button
                  type="button"
                  className="btn"
                  onClick={() => onControl('clear')}
                  disabled={busy}
                >
                  清除目标
                </button>
              )}
              {task.canVerify && (
                <button
                  type="button"
                  className="btn"
                  onClick={() => onControl('verify')}
                  disabled={busy}
                  title="写入人工核验结论（用户人工确认，非系统重新核验）"
                >
                  人工核验通过
                </button>
              )}
              {task.canArchive && (
                <button
                  type="button"
                  className="btn"
                  onClick={() => onControl('archive')}
                  disabled={busy}
                >
                  归档
                </button>
              )}
              {task.canCancel && (
                <button
                  type="button"
                  className="btn btn--danger"
                  onClick={() => onControl('cancel')}
                  disabled={busy}
                >
                  取消任务
                </button>
              )}
            </div>
          </div>
          {task.source === 'unified' && task.canAmend && (
            <div className="taskdetail__amend" role="region" aria-label="修改任务要求">
              <h4 className="taskdetail__h4">
                改要求（完整 requirements 列表）
                <span className="taskdetail__faint">
                  当前 {task.brief?.requirements?.length ?? 0} 条 · 提交时整表写入并提升要求版本
                </span>
              </h4>
              <p className="taskdetail__faint">
                支持编辑条目、追加新要求与明确删除；提交的是完整列表（不会用单条备注覆盖原要求）。
              </p>
              {draftRequirements.length === 0 ? (
                <p className="taskdetail__faint">任务书当前没有 requirements 条目，可点击追加要求。</p>
              ) : (
                <ul className="taskdetail__list">
                  {draftRequirements.map((item, index) => (
                    <li
                      key={index}
                      style={{ display: 'flex', gap: 8, alignItems: 'center', marginBottom: 6 }}
                    >
                      <input
                        className="field__input"
                        aria-label={`要求 ${index + 1}`}
                        value={item}
                        onChange={(event) => updateRequirement(index, event.target.value)}
                        disabled={busy}
                      />
                      <button
                        type="button"
                        className="btn btn--ghost"
                        aria-label={`删除要求 ${index + 1}`}
                        onClick={() => removeRequirement(index)}
                        disabled={busy}
                      >
                        删除
                      </button>
                    </li>
                  ))}
                </ul>
              )}
              <div className="taskdetail__actionrow" style={{ marginTop: 8 }}>
                <button type="button" className="btn" onClick={addRequirement} disabled={busy}>
                  追加要求
                </button>
                <button
                  type="button"
                  className="btn btn--primary"
                  onClick={submitAmend}
                  disabled={busy}
                >
                  提交要求变更
                </button>
              </div>
              {amendError && (
                <div className="err" role="alert" style={{ marginTop: 6 }}>
                  {amendError}
                </div>
              )}
            </div>
          )}
        </div>
      )}

      <div className="taskdetail__actions">
        <button type="button" className="btn btn--ghost" onClick={onOpen}>
          <Icon name="message" size={14} />
          打开会话
        </button>
        {task.canCancelTurn && (
          <button
            type="button"
            className="btn"
            onClick={() => onCancelScope('turn')}
            disabled={busy}
            title="只停止当前前台轮次"
          >
            停止当前轮次
          </button>
        )}
        {task.canCancelDriver && (
          <button
            type="button"
            className="btn"
            onClick={() => onCancelScope('driver')}
            disabled={busy}
            title="停止后台驱动并暂停目标（不会取消目标本身）"
          >
            停止后台驱动
          </button>
        )}
        {task.canStop && (
          <button type="button" className="btn btn--danger" onClick={onStop} disabled={busy}>
            <Icon name="stop" size={13} />
            停止任务
          </button>
        )}
        {task.status === 'paused' && !task.canResume && (
          <span className="taskdetail__faint">目标处于暂停相位，当前后端未给出可恢复操作提示。</span>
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
