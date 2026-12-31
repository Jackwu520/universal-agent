import { useCallback, useEffect, useMemo, useRef, useState, type ReactNode } from 'react'

import { ApiError, api, errorText } from '../../core/api/client'
import { conditionText, verificationSourceLabel } from '../../core/state/goal'
import type { SessionMeta, TaskAggregateItem, TaskExecutionTrace } from '../../core/contracts/types'
import { Icon } from '../../shared/Icon'
import {
  TASK_STATUS_LABEL,
  TASK_OPERATION_LABEL,
  TASK_STATUS_TONE,
  confirmConflictMessage,
  matchesFilter,
  taskBucket,
  taskRounds,
  type TaskBucket,
  type TaskFilter,
  type TaskUiStatus,
  taskTitle,
  type TaskView,
} from './taskModel'
import {
  detailOutdated,
  discardTrace,
  extendRoundBudget,
  loadTaskDetail,
  loadTaskOverview,
  loadTaskPage,
  receiveDetail,
  receivePage,
  verifyTaskOperationReceipt,
  taskScopeKey,
  taskSummary,
  type TaskReads,
} from './taskService'
import { ExecutionTrace, TaskHistory } from './TaskHistory'
import { TaskCreateDialog } from './TaskCreateDialog'

interface TaskCenterProps {
  headerActions?: ReactNode
  initialTaskId?: string
  focusVisit?: number
  sessions: SessionMeta[]
  currentId: string | null
  /** 在任务详情里点「打开会话」：切回对话视图并选中该会话。 */
  onOpenSession: (id: string) => void
  onOpenApprovals?: () => void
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
const STATUS_FILTERS: TaskUiStatus[] = [
  'running', 'waiting_approval', 'failed', 'interrupted', 'cancelled', 'verified',
  'unverified', 'waiting_input', 'waiting_child', 'queued', 'paused', 'blocked',
  'exhausted', 'archived', 'unknown',
]
const EMPTY_TASKS: TaskView[] = []

/** 收件箱分组标题（与状态胶囊文案区分，避免同一状态词在列表里重复出现）。 */
const TASK_BUCKET_TITLE: Record<TaskBucket, string> = {
  attention: '需要你决定',
  active: '进行中的任务',
  done: '已结束',
}

type GoalAction =
  | 'pause'
  | 'resume'
  | 'cancel'
  | 'clear'
  | 'reverify'
  | 'archive'
type CancelScope = 'turn' | 'driver'

const GOAL_ACTION_TEXT: Record<GoalAction, string> = {
  pause: '已暂停任务（后端相位已更新）',
  resume: '已恢复任务，执行状态以最新记录为准',
  cancel: '已取消任务，已发生的操作不会回滚',
  clear: '已清除目标（旧会话）',
  reverify: '已提交系统重新核验（由后端权威核验器重算）',
  archive: '已归档任务',
}

export function TaskCenter({
  headerActions,
  initialTaskId,
  focusVisit,
  sessions,
  currentId,
  onOpenSession,
  onOpenApprovals,
  onChanged,
  refreshToken,
}: TaskCenterProps) {
  const [reads, setReads] = useState<TaskReads>(
    () => ({ checks: new Map(), windowSize: PAGE_SIZE }),
  )
  const { overview, snapshot, checks, windowSize } = reads
  const { tasks = EMPTY_TASKS, partial, truncated, scanned, nextCursor, source } = overview ?? {}
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState<string | null>(null)
  const [actionError, setActionError] = useState<string | null>(null)
  const [notice, setNotice] = useState<{ taskId: string; title: string; message: string } | null>(null)
  const [loadingMore, setLoadingMore] = useState(false)
  const [filter, setFilter] = useState<TaskFilter>('all')
  const visible = useMemo(() => tasks.filter(task => matchesFilter(task, filter)), [tasks, filter])
  // 每次通知定位覆盖上次手选，但不重挂整个任务中心，避免重复点击丢草稿和在途锁。
  const [picked, setPicked] = useState<{ id: string; visit?: number; direct?: boolean }>()
  const manual = picked && picked.visit === focusVisit ? picked : null
  const focusId = manual ? (manual.direct ? manual.id : null) : initialTaskId
  const focused = !!focusId
  const selectedId = focusId ?? visible.find(task => task.taskId === manual?.id)?.taskId
    ?? visible.find(task => task.sessionId === currentId)?.taskId ?? visible[0]?.taskId ?? null
  const current = snapshot?.view.taskId === selectedId ? snapshot.view : null
  const stale = !!current && detailOutdated(current, taskSummary(reads, current.taskId))
  const detail = stale ? null : current
  const detailError = selectedId ? checks.get(selectedId) : undefined
  const [draft, setDraft] = useState<{ taskId: string; scope: string; text: string }>()
  const note = detail && draft?.scope === taskScopeKey(detail) ? draft.text : ''
  const [busy, setBusy] = useState(false)
  const abortRef = useRef<AbortController | null>(null)
  const sequence = useRef(0)
  const requests = useRef(new Map<string, symbol>())
  const selected = useRef<string | null>(selectedId)
  const clearOnDenied = useCallback((err: unknown) => {
    if (!(err instanceof ApiError) || ![401, 403].includes(err.status)) return
    requests.current.clear()
    setDraft(undefined)
    setReads(previous => ({ checks: previous.checks, windowSize: PAGE_SIZE }))
  }, [])

  const reload = useCallback(async (poll = false) => {
    if (poll && (abortRef.current || windowSize > 200)) return
    const order = ++sequence.current
    const controller = new AbortController()
    abortRef.current?.abort()
    abortRef.current = controller
    setLoadingMore(false)
    if (!poll) setLoading(true)
    try {
      const result = await loadTaskOverview(sessions, {
        signal: controller.signal,
        limit: windowSize,
      })
      if (controller.signal.aborted) return
      setReads(prev => receivePage(prev, result, order, windowSize))
      setError(null)
    } catch (err) {
      if (controller.signal.aborted) return
      clearOnDenied(err)
      setError(`任务列表刷新失败：${errorText(err)}`)
    } finally {
      if (abortRef.current === controller) {
        abortRef.current = null
        setLoading(false)
      }
    }
  }, [sessions, windowSize, clearOnDenied])

  // 扩展已读窗口本身不应再发一次首屏请求。
  const reloadRef = useRef(reload)
  useEffect(() => { reloadRef.current = reload }, [reload])
  useEffect(() => {
    void reloadRef.current()
    return () => abortRef.current?.abort()
  }, [sessions, refreshToken])

  // 「加载更多」：请求/映射/去重合并统一收口在 taskService，组件只维护加载状态。
  const loadMore = useCallback(async () => {
    if (!nextCursor || abortRef.current) return
    const order = ++sequence.current
    const controller = new AbortController()
    abortRef.current = controller
    setLoadingMore(true)
    try {
      const page = await loadTaskPage(nextCursor, PAGE_SIZE, controller.signal)
      if (controller.signal.aborted) return
      setReads(prev => receivePage(prev, page, order, windowSize + PAGE_SIZE, true))
      setError(null)
    } catch (err) {
      if (controller.signal.aborted) return
      clearOnDenied(err)
      setError(`后续任务读取失败，可重试加载：${errorText(err)}`)
    } finally {
      if (abortRef.current === controller) {
        abortRef.current = null
        setLoadingMore(false)
      }
    }
  }, [nextCursor, windowSize, clearOnDenied])

  // 详情 + 子代理一次读取（聚合记录不再重复请求；子代理失败不影响详情）。
  const refreshDetail = useCallback(async (taskId: string) => {
    // 只允许同一任务的更新请求替代之前的核对。切到 B 不能让 A 的拒绝失效。
    const pending = requests.current
    const request = Symbol(taskId)
    const order = ++sequence.current
    pending.set(taskId, request)
    setReads(prev => ({ ...prev, checks: new Map(prev.checks).set(taskId, prev.checks.get(taskId) ?? null) }))
    try {
      const bundle = await loadTaskDetail(taskId, AbortSignal.timeout(15000))
      if (pending.get(taskId) !== request) return
      const isSelected = selected.current === taskId
      setReads(prev => receiveDetail(prev, bundle, order, isSelected))
    } catch (err) {
      if (pending.get(taskId) !== request) return
      // 权限拒绝、对象丢失与错号必须清空；临时故障仅锁住操作，保留已载入的编辑草稿。
      const denied = err instanceof ApiError && [401, 403, 404, 409].includes(err.status)
      if (denied) setDraft(prev => prev?.taskId === taskId ? undefined : prev)
      setReads(prev => {
        const offPage = new Map(prev.offPage)
        if (denied) offPage.delete(taskId)
        return {
          ...prev,
          offPage,
          snapshot: denied && prev.snapshot?.view.taskId === taskId ? undefined : discardTrace(prev.snapshot, taskId),
          checks: new Map(prev.checks).set(taskId, errorText(err) || '任务详情暂时无法读取。'),
        }
      })
    } finally {
      if (pending.get(taskId) === request) pending.delete(taskId)
    }
  }, [])

  // 选中任务后总是拉一次完整详情（聚合列表没有 acceptance / todo / 恢复诊断细节）。
  useEffect(() => {
    selected.current = selectedId
    setReads(prev => {
      const old = prev.snapshot?.view.taskId
      return old && old !== selectedId && prev.snapshot?.executionTrace
        ? { ...prev, snapshot: discardTrace(prev.snapshot, old) } : prev
    })
    if (!selectedId) return
    void refreshDetail(selectedId)
    return () => { selected.current = null }
  }, [selectedId, refreshDetail, refreshToken, focusVisit])

  // 新版摘要先到时，旧详情不能继续写；失败后保留重试入口，不循环读。
  useEffect(() => {
    if (stale && selectedId && !checks.has(selectedId) && !requests.current.has(selectedId)) {
      void refreshDetail(selectedId)
    }
  }, [stale, selectedId, checks, refreshDetail])

  // 轻量轮询：任务列表与当前详情一起同步后端状态（8 秒，页面隐藏时停）。
  useEffect(() => {
    const timer = window.setInterval(() => {
      if (document.visibilityState !== 'visible') return
      void reload(true)
      if (selectedId && !requests.current.has(selectedId)) void refreshDetail(selectedId)
    }, 8000)
    return () => window.clearInterval(timer)
  }, [reload, refreshDetail, selectedId])

  const countFor = (key: TaskFilter) => tasks.filter(task => matchesFilter(task, key)).length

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
    const order: TaskBucket[] = ['attention', 'active', 'done']
    return order
      .map((key) => ({ key, items: visible.filter((task) => taskBucket(task) === key) }))
      .filter((group) => group.items.length > 0)
  }, [visible])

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
      if (busy || checks.has(taskId) || requests.current.has(taskId) || (stale && taskId === selectedId)) return
      // 保留回执来源，不能在随后通知重绑时把 A 的成功提示贴给 B。
      const describe = (message: string) => ({ taskId, title: taskTitle(task), message })
      const refreshAfterAction = async (verifyTarget = false) => {
        // 回执不明时，核对原任务不依赖列表是否返回、用户是否已切走或筛选为空。
        void reloadRef.current()
        if (selected.current === taskId || verifyTarget) {
          await refreshDetail(taskId)
        } else {
          // 非选中快捷写不夺焦点。任何写前发起的读取作废，直到用户单读核对才再开放。
          requests.current.delete(taskId)
          setReads(prev => ({
            ...prev,
            checks: new Map(prev.checks).set(taskId, '操作已提交，请打开任务核对最新状态。'),
          }))
        }
        onChanged()
      }
      setBusy(true)
      setNotice(null)
      setActionError(null)
      try {
        const message = await perform()
        if (message === null) return
        setNotice(describe(message))
        if (clearNote) setDraft(prev => prev?.scope === taskScopeKey(task) && prev.text === note ? undefined : prev)
        await refreshAfterAction()
      } catch (err) {
        if (err instanceof ApiError && err.status === 409) {
          // 版本/提案身份冲突：后端未改状态，提示原因并刷新到最新状态再让用户重试。
          setNotice(describe(confirmConflictMessage(err.code)))
          await refreshAfterAction(true)
        } else {
          setActionError(`${taskTitle(task)}：${errorText(err)}。请核对任务状态后再操作。`)
          // 写回超时可能已经生效。只读回任务，不自动重发控制动作。
          await refreshAfterAction(true)
        }
      } finally {
        setBusy(false)
      }
    },
    [busy, checks, note, onChanged, refreshDetail, selectedId, stale],
  )

  const stop = useCallback(
    (task: TaskView) =>
      runTaskAction(task, async () => {
        if (task.source !== 'legacy_goal') return null
        // 旧 Goal-only 会话沿用会话取消接口，按后端回执如实提示。
        const result = await api.cancel(task.sessionId)
        return result.cancelled ? '已向后端发出停止请求' : '该会话当前没有在运行，未发送停止'
      }),
    [runTaskAction],
  )

  const cancelScope = useCallback(
    (task: TaskView, scope: CancelScope) =>
      runTaskAction(task, async () => {
        const result = await api.cancel(task.sessionId, scope)
        if (result.scope !== scope) return '停止回执与请求不一致，请核对最新状态'
        if (scope === 'turn') {
          return result.cancelled ? '已向当前轮次发送停止请求' : '当前没有可停止的轮次'
        }
        if (result.task_paused) return '已暂停绑定任务'
        if (result.goal_paused) return '已暂停目标'
        if (result.driver_stopped && result.cancelled) return '已向后台轮次发送停止请求，暂停状态待确认'
        return result.driver_inflight === false
          ? '没有在途的后台驱动，未确认目标暂停'
          : '未确认后台任务已暂停，请核对最新状态'
      }),
    [runTaskAction],
  )

  const control = useCallback(
    (task: TaskView, action: GoalAction) =>
      runTaskAction(
        task,
        async () => {
          const goal = task.goal
          const reason = task.taskId === selectedId ? note.trim() || undefined : undefined
          if (task.source === 'unified') {
            // 正式任务：全部按 task_id 调统一任务 API，不再借会话 Goal 裁决。
            if (action === 'pause' || action === 'resume' || action === 'cancel' || action === 'archive') {
              const result = await api.taskControl(task.taskId, action, reason)
              verifyTaskOperationReceipt(task, result?.task)
              return GOAL_ACTION_TEXT[action]
            }
            if (action === 'reverify') {
              // B3/D1：重新核验必须由后端权威验收器重算，前端不得写 verified:true 冒充。
              const result = await api.taskReverify(task.taskId, reason ?? '')
              const verified = result?.task?.verification?.verified === true
              const detail = result?.task?.verification?.reason || (verified ? '验收条件满足' : '验收条件未满足')
              return verified ? `系统重新核验通过：${detail}` : `系统重新核验未通过：${detail}`
            }
            // 清除旧 Goal 与取消任务不是同一动作。
            return null
          }
          // 旧 Goal-only 会话：只读兼容投影，控制走原有会话 Goal 接口（goal_id + revision 做 CAS）。
          if (!goal) return null
          if (action === 'reverify') {
            const result = await api.reverifyGoal(task.sessionId, goal.id, goal.revision)
            return result.verified
              ? `重新核验通过：${result.reason || '验收条件满足'}`
              : `重新核验未通过：${result.reason || '验收条件不满足'}`
          }
          if (action === 'archive' || action === 'cancel') return null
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
    [note, runTaskAction, selectedId],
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
          const reason = task.taskId === selectedId ? note.trim() : ''
          if (task.source === 'unified') {
            await api.taskVerify(task.taskId, { verified: true, reason: reason || '人工核验通过' })
            return '已写入人工确认结论（由用户确认，非系统重新核验）'
          }
          if (!goal) return null
          await api.confirmCompletion(task.sessionId, goal.id, goal.revision, reason || undefined)
          return '已写入人工确认（可审计的 manual 核验结论）'
        },
        { clearNote: true },
      ),
    [note, runTaskAction, selectedId],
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
    if (selected.current === task.taskId) void refreshDetail(task.taskId)
    setPicked({ id: task.taskId, visit: focusVisit })
    setNotice(null)
  }, [focusVisit, refreshDetail])

  /**
   * 收件箱行动卡的主按钮：只放后端真实支持的一步动作。
   * 审批交给统一中心；未接入中心的宿主仍可打开所属会话。任务页不自行发决定。
   */
  const quickActionFor = useCallback(
    (task: TaskView): { label: string; hint: string; run: () => void } | null => {
      if (task.pendingApprovals > 0 && onOpenApprovals) {
        return { label: '查看审批', hint: '在审批中心核对任务、来源和操作范围', run: onOpenApprovals }
      }
      if (task.pendingApprovals > 0 && task.sessionId) {
        return {
          label: '查看会话审批',
          hint: '打开所属会话，审批前请核对任务、来源和操作范围',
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
    [confirm, control, onOpenSession, onOpenApprovals],
  )

  return (
    <div className="tasks">
      <header className="tasks__head">
        <div>
          <h2 className="tasks__title">任务中心</h2>
          {tasks.length > 0 && <p className="tasks__sub">选择任务，查看最近活动、执行状态和核验结果。</p>}
        </div>
        <div className="tasks__headtools">
          <TaskCreateDialog sessions={sessions} currentId={currentId}
            onRefresh={onChanged}
            onView={id => {
              if (selected.current === id) void refreshDetail(id)
              setPicked({ id, visit: focusVisit, direct: true })
              setNotice(null)
            }} />
          <button type="button" className="btn btn--ghost" onClick={() => void reload()} disabled={loading}>
            <Icon name="refresh" size={14} />
            重新扫描
          </button>
        </div>
        {headerActions}
      </header>

      <div className="tasks__chips">
        <div className="tasks__chips" role="tablist" aria-label="任务筛选">
        {FILTERS.map((item) => {
          const count = countFor(item.key)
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
        </div>
        <select className="tasks__status" aria-label="按任务状态筛选"
          value={STATUS_FILTERS.some(key => key === filter) ? filter : 'all'}
          onChange={event => setFilter(STATUS_FILTERS.find(key => key === event.target.value) ?? 'all')}>
          <option value="all">全部状态</option>
          {STATUS_FILTERS.map(key => (
            <option key={key} value={key}>{TASK_STATUS_LABEL[key]} · {countFor(key)}</option>
          ))}
        </select>
        {source === 'api' && !loading && (
          <span className="tasks__hint tasks__hint--faint">聚合接口 · 已扫描 {scanned} 个会话 · 统计仅含已加载的 {tasks.length} 项</span>
        )}
      </div>

      {error && (
        <div className="err" role="alert" onClick={() => setError(null)}>
          {error}
        </div>
      )}
      {actionError && <div className="err" role="alert">{actionError}</div>}
      {truncated && (
        <div className="tasks__banner">
          会话数量超过后端有界扫描上限，更早的会话未纳入本次聚合；可打开具体会话查看任务。
        </div>
      )}
      {partial && <div className="tasks__banner">部分会话读取失败，下列任务可能不完整。</div>}
      {windowSize > 200 && <div className="tasks__banner">已展开多页，仅当前详情自动更新。请重新扫描以刷新列表。</div>}
      {focused && !visible.some(task => task.taskId === selectedId) && visible.length > 0 && (
        <div className="tasks__banner">{manual?.direct ? '新建' : '通知指定'}的任务不在当前列表内，已单独查询详情。</div>
      )}
      {notice && (
        <div className="tasks__banner tasks__banner--ok" role="status" onClick={() => setNotice(null)}>
          {notice.taskId === selectedId ? notice.message : `${notice.title}（${notice.taskId}）：${notice.message}`}
        </div>
      )}

      <div className={visible.length || focused ? 'tasks__body' : 'tasks__body tasks__body--empty'}>
        <div className="tasks__list tasks__list--inbox" aria-label="任务列表">
          {loading && tasks.length === 0 && <div className="tasks__empty">正在读取任务…</div>}
          {!loading && visible.length === 0 && focused && (
            <div className="tasks__empty">当前列表没有匹配项，已按指定任务编号单独查询详情。</div>
          )}
          {!loading && visible.length === 0 && !focused && (
            <div className="tasks__empty">
              <Icon name="zap" size={20} />
              <span>{nextCursor || partial || truncated || error ? '已加载的任务中暂无匹配项' : tasks.length === 0 ? '还没有带目标的任务' : '这个筛选下没有任务'}</span>
              <span className="tasks__emptysub">
                {nextCursor ? '还有任务未加载，可继续查找。' : tasks.length ? '切换到「全部」查看其他任务。' : '点「新建任务」选择项目，或在对话里点「设定目标」来跟踪进度。'}
              </span>
            </div>
          )}
          {visible.length > 0 && (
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
                                <span>{formatTime(task.updatedAt ?? task.meta.created)}</span>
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
                                  disabled={busy || checks.has(task.taskId) || (picked && !detail)}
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
                            <span>{formatTime(task.updatedAt ?? task.meta.created)}</span>
                          </span>
                          {task.reason && <span className="taskcard__reason">{task.reason}</span>}
                        </button>
                      ))}
                </section>
              ))}

            </div>
          )}
          {nextCursor && source === 'api' && (
            <button type="button" className="btn btn--ghost tasks__more"
              onClick={() => void loadMore()} disabled={loadingMore || loading}>
              {loadingMore ? '加载中…' : '加载更多任务'}
            </button>
          )}
        </div>

        <section className="tasks__detail" aria-label="任务详情" hidden={!visible.length && !focused}>
          {detailError && <div className="err" role="alert">{detailError}
            {selectedId && <button className="btn btn--ghost btn--tiny" type="button" onClick={() => void refreshDetail(selectedId)}>重试读取</button>}
          </div>}
          {!detail ? (
            <div className="tasks__empty">
              <span>{focused ? (detailError ? '无法打开指定任务。' : '正在读取指定任务…') : '选择一个任务查看目标、计划、轮次与核验结论。'}</span>
            </div>
          ) : (
            <TaskDetail
              key={taskScopeKey(detail)}
              task={detail}
              busy={busy || checks.has(detail.taskId)}
              note={note}
              subagents={snapshot?.subagents ?? []}
              executionTrace={detailError ? undefined : snapshot?.executionTrace}
              onOpenApprovals={onOpenApprovals}
              onNote={text => setDraft({ taskId: detail.taskId, scope: taskScopeKey(detail), text })}
              onStop={() => void stop(detail)}
              onCancelScope={(scope) => void cancelScope(detail, scope)}
              onControl={(action) => void control(detail, action)}
              onAddRounds={additional => void runTaskAction(detail, () => extendRoundBudget(detail, additional))}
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

function AddRounds({ busy, onAdd }: { busy: boolean; onAdd: (n: number) => void }) {
  const [raw, setRaw] = useState('')
  const n = taskRounds(raw)
  return (
    <div className="taskcreate__grid">
      <input className="field__input" inputMode="numeric" aria-label="追加轮数" placeholder="1–10000 轮"
        value={raw} disabled={busy} onChange={e => setRaw(e.target.value)} />
      <button type="button" className="btn btn--tiny" disabled={busy || !n} onClick={e => {
        if (!n || e.detail > 1) return
        setRaw('')
        onAdd(n)
      }}>追加轮数</button>
    </div>
  )
}

function TaskDetail({
  task,
  busy,
  note,
  subagents,
  executionTrace,
  onNote,
  onStop,
  onCancelScope,
  onControl,
  onAddRounds,
  onConfirm,
  onAmend,
  onBriefChange,
  onOpenApprovals,
  onOpen,
}: {
  task: TaskView
  busy: boolean
  note: string
  subagents: TaskAggregateItem[]
  executionTrace?: TaskExecutionTrace
  onNote: (value: string) => void
  onStop: () => void
  onCancelScope: (scope: CancelScope) => void
  onControl: (action: GoalAction) => void
  onAddRounds: (n: number) => void
  onConfirm: () => void
  onAmend: (requirements: string[]) => void
  onBriefChange: (action: 'confirm' | 'reject') => void
  onOpenApprovals?: () => void
  onOpen: () => void
}) {
  const goal = task.goal
  const verification = task.verification
  const acceptance = task.brief ? { conditions: task.brief.acceptance, source: '任务书' } : goal?.acceptance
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
        {task.source === 'unified' && task.meta.cwd && (
          <div><dt>任务目录</dt><dd><code>{task.meta.cwd}</code></dd></div>
        )}
        <div>
          <dt>任务目标</dt>
          <dd>{task.brief?.objective || task.objective || goal?.objective || '未登记任务目标'}</dd>
        </div>
        <div>
          <dt>执行轮次</dt>
          <dd>
            {goal ? (
              <>
                已开始 {goal.rounds_started} / 上限 {goal.max_rounds} 轮 · 目标相位 {goal.phase}
              </>
            ) : task.projection?.round_no != null ? `主会话最近关联轮次：${task.projection.round_no}` : '暂无可归属的轮次记录'}
          </dd>
        </div>
        {task.source === 'unified' && <div>
          <dt>允许操作</dt>
          <dd>{task.operationMode ? TASK_OPERATION_LABEL[task.operationMode] : '服务端未提供可核对的操作上限'}
            <p className="taskdetail__faint">仅表示任务上限，实际执行仍受系统权限、审批、后台与隔离策略约束。</p>
          </dd>
        </div>}
        {task.source === 'unified' && <div>
          <dt>任务总轮数</dt>
          <dd>{task.roundBudget ? <>
            已用 {task.roundBudget.used} / {task.roundBudget.limit} 轮
            {task.taskStatus === 'paused' && task.roundBudget.used === task.roundBudget.limit &&
              <p className="taskdetail__faint">轮数已用完。核对执行记录后可追加，追加不会自动恢复。</p>}
            {task.taskStatus === 'paused' && task.actions.extend_rounds === true && !!task.revision && (
              <AddRounds key={task.revision} busy={busy} onAdd={onAddRounds} />
            )}
          </> : '服务端未提供可核对的轮数预算'}</dd>
        </div>}
        <div>
          <dt>执行时间</dt>
          <dd>
            创建 {formatTime(task.meta.created)} · 更新 {formatTime(task.updatedAt)}
          </dd>
        </div>
        <div>
          <dt>核验结论</dt>
          <dd>
            {verification ? (
              <>
                <b>{verification.state}</b>（{verification.source === 'model' ? '模型声明' : verification.source === 'user' ? '人工确认' : verification.source === 'unknown' ? '来源未知' : verificationSourceLabel(verification.source)}） ·{' '}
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

      {task.source === 'unified' && <>
        {task.primarySessionId && <ExecutionTrace trace={executionTrace} />}
        <TaskHistory taskId={task.taskId} revision={task.revision} />
      </>}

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

      {task.source === 'legacy_goal' && <div className="taskdetail__section">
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
      </div>}

      <div className="taskdetail__section taskdetail__deliver">
        <h4 className="taskdetail__h4">产出与交付</h4>
        <p className="taskdetail__faint">
          暂无可下载的产物列表。{task.sessionId && '文件和报告请到会话里查看。'}
        </p>
      </div>

      {pendingCount > 0 && (
        <div className="taskdetail__section">
          <h4 className="taskdetail__h4">等待审批（{pendingCount}）</h4>
          {task.approvals.length > 0 ? (
            <ul className="taskdetail__list">
              {task.approvals.map((item) => (
                <li key={item.id || item.tool_call_id}>
                  <code>{item.tool}</code> · {item.reason || '需要确认'}
                  {item.danger ? `（风险 ${item.danger}）` : ''}
                  {item.must_confirm ? ' · 必须逐次确认' : ''}
                </li>
              ))}
            </ul>
          ) : (
            <p className="taskdetail__faint">后端报告有 {pendingCount} 个待审批调用。</p>
          )}
          {onOpenApprovals ? <button type="button" className="btn" onClick={onOpenApprovals}>打开审批中心</button>
            : <p className="taskdetail__faint">请在所属会话中核对审批请求。</p>}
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
              {task.source === 'legacy_goal' && task.canClear && (
                <button
                  type="button"
                  className="btn"
                  onClick={() => onControl('clear')}
                  disabled={busy}
                >
                  清除目标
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
                  {task.canStop ? '停止并取消任务' : '取消任务'}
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
        {task.sessionId && <button type="button" className="btn btn--ghost" onClick={onOpen}>
          <Icon name="message" size={14} />
          打开会话
        </button>}
        {task.canCancelTurn && (
          <button
            type="button"
            className="btn"
            onClick={() => onCancelScope('turn')}
            disabled={busy}
            title="向当前运行的轮次发送停止请求"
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
            title="请求停止后台轮次并暂停目标，不影响前台对话"
          >
            停止后台驱动
          </button>
        )}
        {task.source === 'legacy_goal' && task.canStop && (
          <button type="button" className="btn btn--danger" onClick={onStop} disabled={busy}>
            <Icon name="stop" size={13} />
            停止任务
          </button>
        )}
        {task.status === 'paused' && !task.canResume && !task.actions.extend_rounds && (
          <span className="taskdetail__faint">目标处于暂停相位，当前后端未给出可恢复操作提示。</span>
        )}
        {task.status === 'background' && (
          <span className="taskdetail__faint">
            该目标可由后台继续执行，实际进度以最新状态为准。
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
