/**
 * 任务中心的展示模型（TASK-07 / TASK-08）。
 *
 * 单一事实来源是后端的任务相位投影（`GET /sessions/{id}` 的 `task` + `goal`）与
 * 会话实时状态（`GET /sessions/{id}/status`、`/approvals`）。前端**只做映射**：
 * - 不凭 `agent/turn-end` 或模型输出判定任务完成；
 * - 不自己发明任务状态机（暂停/继续/取消等能力以后端真实接口为准）；
 * - `complete` 与 `unverified` 必须分开显示（未通过核验不能写成「已完成」）。
 */

import type {
  ApprovalRequest,
  Goal,
  RecoveryView,
  SessionMeta,
  SessionStatus,
  TaskActions,
  TaskProjection,
  Todo,
} from '../../core/contracts/types'
import { verificationSummary, type VerificationSummary } from '../../core/state/goal'

export type TaskUiStatus =
  | 'running'
  | 'waiting_approval'
  | 'background'
  | 'paused'
  | 'blocked'
  | 'unverified'
  | 'verified'
  | 'exhausted'
  | 'interrupted'
  | 'no_goal'

export interface TaskView {
  sessionId: string
  meta: SessionMeta
  goal: Goal | null
  projection: TaskProjection | null
  todos: Todo[]
  status: TaskUiStatus
  label: string
  reason: string | null
  running: boolean
  approvals: ApprovalRequest[]
  /** 统一核验结论（与 GoalBar / 检视面板共用同一推导）。 */
  verification: VerificationSummary | null
  /** 人工确认（`POST /goal/confirm`）的前提：核验未通过且任务不在执行中。 */
  canConfirm: boolean
  /** 可以停止：仅当会话确实在跑（`POST /cancel` 是真实接口）。 */
  canStop: boolean
  exportable: boolean
  /** FE-04：后端给出的可执行操作提示（`/tasks` 的 actions，缺省时按相位保守推导）。 */
  actions: TaskActions
  /** FE-04：后端恢复诊断（中断原因/未定论工具/可恢复动作）。 */
  recovery: RecoveryView | null
  /** 后端报告的在途待审批数量（聚合接口只给计数）。 */
  pendingApprovals: number
  canPause: boolean
  canResume: boolean
  canClear: boolean
  canReverify: boolean
  canCancelDriver: boolean
  canCancelTurn: boolean
}

export interface TaskSignals {
  goal: Goal | null
  projection: TaskProjection | null
  status: SessionStatus | null
  approvals: ApprovalRequest[]
  /** 聚合接口返回的在途待审批计数（不构造假的 ApprovalRequest）。 */
  pendingApprovals?: number
  /** 聚合接口返回的进程内运行标记（会话未驻留内存时 status 查询拿不到它）。 */
  running?: boolean
}

export interface TaskExtra {
  actions?: TaskActions
  recovery?: RecoveryView | null
  pendingApprovals?: number
  running?: boolean
  driverInflight?: boolean
}

export const TASK_STATUS_LABEL: Record<TaskUiStatus, string> = {
  running: '执行中',
  waiting_approval: '等待审批',
  background: '后台运行',
  paused: '已暂停',
  blocked: '阻塞',
  unverified: '待核验',
  verified: '已完成（已核验）',
  exhausted: '已达轮次上限',
  interrupted: '中断待恢复',
  no_goal: '普通会话',
}

export const TASK_STATUS_TONE: Record<TaskUiStatus, string> = {
  running: 'run',
  waiting_approval: 'seal',
  background: 'info',
  paused: 'mute',
  blocked: 'danger',
  unverified: 'warn',
  verified: 'ok',
  exhausted: 'danger',
  interrupted: 'danger',
  no_goal: 'mute',
}

/** 把后端信号映射成界面状态。顺序即优先级，避免「正在跑却显示已完成」。 */
export function deriveTaskStatus(signals: TaskSignals): TaskUiStatus {
  const { goal, projection, status, approvals } = signals
  const running = status?.status === 'running' || signals.running === true
  const pending = approvals.length > 0 || (signals.pendingApprovals ?? 0) > 0
  if (!goal && (!projection || projection.status === 'no_goal')) {
    return running ? 'running' : 'no_goal'
  }
  if (running) return pending ? 'waiting_approval' : 'running'
  if (pending) return 'waiting_approval'
  const phase = projection?.status ?? (goal ? goal.phase : 'no_goal')
  switch (phase) {
    case 'complete':
      // 只有明确核验通过（completion_verified=true）才是 verified；字段缺失或 false
      // 一律按未通过核验处理——绝不把「只是声明完成」显示成已验证。
      return projection?.completion_verified === true ? 'verified' : 'unverified'
    case 'unverified':
      return 'unverified'
    case 'blocked':
      return 'blocked'
    case 'paused':
      return 'paused'
    case 'exhausted':
      return 'exhausted'
    case 'needs_repair':
      return 'interrupted'
    case 'active':
      // 目标仍是 active 且驱动器可继续、当前又没有在跑 → 由后台驱动器续跑。
      return projection?.drivable === false ? 'paused' : 'background'
    default:
      return 'no_goal'
  }
}

/** 没有后端 actions 时的保守推导（与后端 task_projection 的规则一致，只少运行态标志）。 */
export function fallbackActions(
  goal: Goal | null,
  projection: TaskProjection | null,
  running: boolean,
  driverInflight = false,
): TaskActions {
  const phase = goal?.phase ?? projection?.phase ?? null
  const vstate = goal?.verification?.state ?? projection?.verification_state ?? null
  return {
    pause: phase === 'active',
    resume: phase === 'paused' || phase === 'blocked',
    clear: goal !== null,
    cancel_turn: running,
    cancel_driver: driverInflight || phase === 'active',
    confirm: phase === 'complete' && (vstate === 'declared' || vstate === 'unverified'),
    reverify: phase === 'complete' && vstate !== null && vstate !== 'verified',
  }
}

export function buildTaskView(
  meta: SessionMeta,
  goal: Goal | null,
  projection: TaskProjection | null,
  todos: Todo[],
  status: SessionStatus | null,
  approvals: ApprovalRequest[],
  extra: TaskExtra = {},
): TaskView {
  const running = status?.status === 'running' || extra.running === true
  const pendingApprovals = extra.pendingApprovals ?? approvals.length
  const state = deriveTaskStatus({
    goal,
    projection,
    status,
    approvals,
    pendingApprovals,
    running,
  })
  const verification = verificationSummary(goal, projection)
  const verifiable =
    goal !== null &&
    goal.phase === 'complete' &&
    verification?.state !== 'verified' &&
    !running
  const canConfirm =
    verifiable &&
    (state === 'unverified' || projection?.status === 'unverified') &&
    projection?.status !== 'no_goal'
  const reason =
    state === 'blocked'
      ? goal?.blocker || projection?.reason || '目标被外部条件阻塞'
      : state === 'unverified'
        ? verification?.reason || projection?.reason || '完成声明尚未通过核验，等待人工确认'
        : state === 'exhausted'
          ? projection?.reason || `已达到最大轮次上限（${goal?.max_rounds ?? 0} 轮）`
          : state === 'interrupted'
            ? extra.recovery?.message || '上一轮被中断，等待恢复或继续'
            : null
  const actions = extra.actions ?? fallbackActions(goal, projection, running, extra.driverInflight)
  return {
    sessionId: meta.session_id,
    meta,
    goal,
    projection,
    todos,
    status: state,
    label: TASK_STATUS_LABEL[state],
    reason,
    running,
    approvals,
    verification,
    canConfirm,
    canStop: running,
    exportable: goal !== null || todos.length > 0,
    actions,
    recovery: extra.recovery ?? null,
    pendingApprovals,
    canPause: actions.pause,
    canResume: actions.resume,
    canClear: actions.clear,
    canReverify: actions.reverify,
    canCancelDriver: actions.cancel_driver,
    canCancelTurn: running || actions.cancel_turn,
  }
}

/** 任务中心列表只需要「有目标或正在跑」的会话；普通闲聊会话留在历史列表里。 */
export function isTaskCandidate(view: TaskView): boolean {
  return view.status !== 'no_goal' || view.running
}

export function taskTitle(view: TaskView): string {
  return view.goal?.objective || view.meta.title || '未命名会话'
}

/** 按「需要人关注 > 运行中 > 其余」排序，同组内新的在前。 */
export function sortTasks(views: TaskView[]): TaskView[] {
  const weight: Record<TaskUiStatus, number> = {
    waiting_approval: 0,
    blocked: 1,
    unverified: 2,
    interrupted: 3,
    running: 4,
    background: 5,
    paused: 6,
    exhausted: 7,
    verified: 8,
    no_goal: 9,
  }
  return [...views].sort((a, b) => {
    const diff = weight[a.status] - weight[b.status]
    if (diff !== 0) return diff
    return b.meta.created.localeCompare(a.meta.created)
  })
}

/** 人工确认接口的 409 冲突码 → 给用户看的一句话。 */
export function confirmConflictMessage(code: string | null): string {
  switch (code) {
    case 'GOAL_ID_MISMATCH':
      return '目标已经换了（ID 不一致），状态未修改。已刷新任务信息，请核对后再确认。'
    case 'GOAL_REVISION_MISMATCH':
      return '目标在此期间被修改过（版本已过期），状态未修改。已刷新，请核对最新内容后再确认。'
    case 'GOAL_ALREADY_VERIFIED':
      return '这个目标已经通过核验，无需重复确认。'
    case 'GOAL_STATE_CONFLICT':
      return '只有「已完成但尚未核验」的目标可以人工确认，当前状态已变化。'
    case 'GOAL_PAUSED':
    case 'GOAL_NOT_FOUND':
      return '目标不存在或状态已变化，操作未生效；已刷新，请核对后重试。'
    case 'SCHEDULE_STATE_CONFLICT':
    case 'RULE_STATE_CONFLICT':
      return '当前状态不支持这个操作（可能已取消或已变更），状态未修改。'
    default:
      return '操作未通过后端校验，状态未修改，请刷新后重试。'
  }
}

export function isGoalPhase(value: unknown): value is Goal['phase'] {
  return value === 'active' || value === 'paused' || value === 'blocked' || value === 'complete'
}
