/**
 * 任务中心的展示模型（TASK-07 / TASK-08）。
 *
 * 正式任务取 `/task-views` 的任务四态；仅旧 Goal 投影回落到会话状态。前端只做映射：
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
  TaskOperationMode,
  TaskProjection,
  TaskViewRecord,
  Todo,
} from '../../core/contracts/types'
import { verificationSummary, type VerificationSummary } from '../../core/state/goal'

export const TASK_OPERATION_LABEL: Record<TaskOperationMode, string> = {
  read_only: '只读', limited_edit: '限定编辑', controlled_execution: '受控执行',
}

/** 无法识别的服务端值不得在界面上猜成可编辑/可执行。 */
export function taskOperationMode(value: unknown): TaskOperationMode | undefined {
  return typeof value === 'string' && Object.hasOwn(TASK_OPERATION_LABEL, value)
    ? value as TaskOperationMode : undefined
}

export type TaskUiStatus =
  | 'running'
  | 'queued'
  | 'waiting_input'
  | 'waiting_child'
  | 'failed'
  | 'unknown'
  | 'waiting_approval'
  | 'background'
  | 'paused'
  | 'blocked'
  | 'unverified'
  | 'verified'
  | 'exhausted'
  | 'interrupted'
  | 'no_goal'
  | 'cancelled'
  | 'archived'

export interface TaskView {
  /** 唯一业务任务身份（裁决字段）；旧 Goal-only 会话为 `goal:<session_id>`。 */
  taskId: string
  /** unified = 正式 UnifiedTask；legacy_goal = 旧 Goal-only 只读兼容投影。 */
  source: 'unified' | 'legacy_goal'
  /** 业务态四要素（缺字段显示 unknown）。 */
  taskStatus: string
  verificationState: string
  runState: string
  notifyState: string
  requirementsVersion: number | null
  /** 任务修订号（改要求 CAS 用）。 */
  revision: number | null
  roundBudget?: TaskViewRecord['round_budget']
  operationMode?: TaskOperationMode
  primarySessionId: string | null
  sessionIds: string[]
  /** 兼容字段：主会话，仅用于展示与打开会话，不参与任务裁决。 */
  sessionId: string
  meta: SessionMeta
  objective?: string | null
  updatedAt?: string
  /** 同一修订的在途读取排序，只在当前面板内有意义。 */
  readSequence?: number
  /** 会话详情补全前的任务状态和能力签名；同版本轮询不应丢掉已补全信息。 */
  aggregateSignal?: string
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
  /** FIX-05：原任务书摘要（unified 任务），变更确认卡片对照用。 */
  brief: TaskViewRecord['brief']
  /** FIX-05：待确认的要求变更提案（unified 任务，后端已脱敏）。 */
  briefChangeProposal: TaskViewRecord['brief_change_proposal']
  canPause: boolean
  canResume: boolean
  canClear: boolean
  canReverify: boolean
  canCancelDriver: boolean
  canCancelTurn: boolean
  /** 以下仅 unified 任务可操作（按 task_id 调 /tasks/{id}/...）。 */
  canCancel: boolean
  canArchive: boolean
  canAmend: boolean
  canVerify: boolean
}

/** 后端权威状态字段：TaskSignals 与 TaskExtra 共用同一组可选信号（避免两处重复声明）。 */
export interface TaskStateFields {
  source?: 'unified' | 'legacy_goal'
  /** 聚合接口返回的在途待审批计数（不构造假的 ApprovalRequest）。 */
  pendingApprovals?: number
  /** 聚合接口返回的进程内运行标记（会话未驻留内存时 status 查询拿不到它）。 */
  running?: boolean
  /** 权威四态：来自 UnifiedTask，优先于会话 Goal 相位。 */
  taskStatus?: string
  verificationState?: string
  runState?: string
  notifyState?: string
}

export interface TaskSignals extends TaskStateFields {
  goal: Goal | null
  projection: TaskProjection | null
  status: SessionStatus | null
  approvals: ApprovalRequest[]
}

export interface TaskExtra extends TaskStateFields {
  actions?: TaskActions
  recovery?: RecoveryView | null
  driverInflight?: boolean
  taskId?: string
  objective?: string | null
  updatedAt?: string
  requirementsVersion?: number | null
  primarySessionId?: string | null
  sessionIds?: string[]
  revision?: number | null
  roundBudget?: TaskViewRecord['round_budget']
  operationMode?: TaskOperationMode
  /** FIX-05：原任务书摘要与待确认变更提案（unified 任务才有）。 */
  brief?: TaskViewRecord['brief']
  briefChangeProposal?: TaskViewRecord['brief_change_proposal']
}

export const TASK_STATUS_LABEL: Record<TaskUiStatus, string> = {
  running: '执行中',
  queued: '等待执行',
  waiting_input: '等待输入',
  waiting_child: '等待子任务',
  failed: '执行失败',
  unknown: '运行状态待核实',
  waiting_approval: '等待审批',
  background: '后台运行',
  paused: '已暂停',
  blocked: '阻塞',
  unverified: '待核验',
  verified: '已完成（已核验）',
  exhausted: '已达轮次上限',
  interrupted: '中断待恢复',
  no_goal: '普通会话',
  cancelled: '已取消',
  archived: '已归档',
}

export const TASK_STATUS_TONE: Record<TaskUiStatus, string> = {
  running: 'run',
  queued: 'mute',
  waiting_input: 'warn',
  waiting_child: 'info',
  failed: 'danger',
  unknown: 'mute',
  waiting_approval: 'seal',
  background: 'info',
  paused: 'mute',
  blocked: 'danger',
  unverified: 'warn',
  verified: 'ok',
  exhausted: 'danger',
  interrupted: 'danger',
  no_goal: 'mute',
  cancelled: 'mute',
  archived: 'mute',
}

/** 运行中口径：会话实时状态或聚合运行标记任一为真（状态推导与视图构建共用）。 */
function isRunningSignal(status: SessionStatus | null, running?: boolean): boolean {
  return status?.status === 'running' || running === true
}

export function hasTaskState(source?: TaskView['source'], status?: string): boolean {
  return source !== 'legacy_goal' && !!status && status !== 'unknown'
}

/** 把后端信号映射成界面状态。正式任务先按 UnifiedTask 四态裁决，旧投影再回落会话相位。 */
export function deriveTaskStatus(signals: TaskSignals): TaskUiStatus {
  const { goal, projection, status, approvals } = signals
  const running = isRunningSignal(status, signals.running)
  const pending = approvals.length > 0 || (signals.pendingApprovals ?? 0) > 0
  const biz = signals.taskStatus
  const vstate = signals.verificationState ?? 'unknown'
  const run = signals.runState ?? 'unknown'
  if (hasTaskState(signals.source, biz)) {
    if (biz === 'cancelled') return 'cancelled'
    if (biz === 'archived') return 'archived'
    if (biz === 'completed') return vstate === 'verified' && projection?.verification_source !== 'model' ? 'verified' : 'unverified'
    if (biz === 'paused') return 'paused'
    if (biz === 'blocked') {
      // 旧响应中带 goal_id 的 blocker 属于会话 Goal，不作为正式任务的失败证据。
      if (projection?.goal_id || !projection?.blocker) return 'blocked'
      if (projection.status === 'needs_repair') return 'interrupted'
      return projection.status === 'blocked' ? 'failed' : 'blocked'
    }
    if (biz === 'pending' || biz === 'active') {
      if (run === 'wait_approval' || pending) return 'waiting_approval'
      if (run === 'wait_verify') return 'unverified'
      if (run === 'wait_input') return 'waiting_input'
      if (run === 'wait_child') return 'waiting_child'
      if (run === 'blocked') return 'blocked'
      if (run === 'running' || signals.running) return 'running'
      if (run === 'idle' || biz === 'pending') return 'queued'
    }
    return 'unknown'
  }
  // legacy_goal：没有正式任务四态，保留按会话 Goal 相位的只读推导。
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

function taskVerification(extra: TaskExtra, projection: TaskProjection | null): VerificationSummary | null {
  const state = extra.verificationState
  if (state !== 'verified' && state !== 'unverified') return null
  const source = projection?.verification_source ?? 'unknown'
  const declared = source === 'model'
  return {
    state: declared ? 'declared' : state,
    label: declared ? '模型声明，尚未核验' : state === 'verified' ? '核验通过' : '未通过核验',
    source,
    reason: projection?.verification_reason ?? '',
    checkedAt: '',
    evidence: projection?.evidence ?? [],
    live: false,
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
  const source = extra.source ?? 'legacy_goal'
  const scoped = hasTaskState(source, extra.taskStatus)
  const live = extra.taskStatus === 'active' || extra.taskStatus === 'pending' || extra.taskStatus === 'blocked'
  const pendingApprovals = scoped && !live ? 0 : Math.max(extra.pendingApprovals ?? 0, approvals.length)
  const running = scoped
    ? live && (extra.running === true || (extra.taskStatus !== 'blocked' && extra.runState === 'running'))
    : isRunningSignal(status, extra.running)
  const state = deriveTaskStatus({
    source,
    goal,
    projection,
    status,
    approvals,
    pendingApprovals,
    running,
    taskStatus: extra.taskStatus,
    verificationState: extra.verificationState,
    runState: extra.runState,
    notifyState: extra.notifyState,
  })
  const verification = scoped ? taskVerification(extra, projection) : verificationSummary(goal, projection)
  const actions = extra.actions ?? fallbackActions(goal, projection, running, extra.driverInflight)
  const verifiable =
    goal !== null &&
    goal.phase === 'complete' &&
    verification?.state !== 'verified' &&
    !running
  const canConfirm = source === 'unified'
    ? state === 'unverified' && !running && (extra.actions?.confirm === true || extra.actions?.verify === true)
    : verifiable &&
      (state === 'unverified' || projection?.status === 'unverified') &&
      projection?.status !== 'no_goal'
  const reason =
    state === 'failed' || (scoped && state === 'interrupted')
      ? projection?.reason || projection?.blocker || null
    : state === 'blocked'
      ? goal?.blocker || projection?.reason || '目标被外部条件阻塞'
      : state === 'unverified'
        ? verification?.reason || projection?.reason || '完成声明尚未通过核验，等待人工确认'
        : state === 'exhausted'
          ? projection?.reason || `已达到最大轮次上限（${goal?.max_rounds ?? 0} 轮）`
          : state === 'interrupted'
            ? extra.recovery?.message || '上一轮被中断，等待恢复或继续'
            : null
  const canCancel = source === 'unified' && actions.cancel === true &&
    !['cancelled', 'archived', 'completed'].includes(extra.taskStatus ?? '')
  const primary = extra.primarySessionId === undefined ? meta.session_id : extra.primarySessionId
  return {
    taskId: extra.taskId ?? meta.session_id,
    source,
    taskStatus: extra.taskStatus ?? 'unknown',
    verificationState: extra.verificationState ?? 'unknown',
    runState: extra.runState ?? 'unknown',
    notifyState: extra.notifyState ?? 'unknown',
    requirementsVersion: extra.requirementsVersion ?? null,
    revision: extra.revision ?? null,
    roundBudget: scoped ? extra.roundBudget : undefined,
    // 操作上限是独立的持久事实；未知业务态不得吞掉已识别的正式任务模式。
    operationMode: source === 'unified' ? extra.operationMode : undefined,
    primarySessionId: primary,
    sessionIds: extra.sessionIds ?? [meta.session_id],
    sessionId: primary ?? '',
    meta,
    objective: extra.objective,
    updatedAt: extra.updatedAt,
    goal,
    projection,
    todos,
    status: state,
    label: TASK_STATUS_LABEL[state],
    reason,
    running,
    approvals: pendingApprovals ? approvals : [],
    verification,
    canConfirm,
    canStop: running && (!scoped || canCancel),
    exportable: goal !== null || todos.length > 0,
    actions,
    recovery: extra.recovery ?? null,
    pendingApprovals,
    brief: extra.brief ?? undefined,
    briefChangeProposal: extra.briefChangeProposal ?? undefined,
    canPause: actions.pause && (!scoped || extra.taskStatus === 'active' || extra.taskStatus === 'blocked'),
    canResume: actions.resume && (!scoped || extra.taskStatus === 'paused'),
    canClear: !scoped && actions.clear,
    canReverify: actions.reverify && (!scoped || (state === 'unverified' && !running)),
    canCancelDriver: source === 'legacy_goal' && actions.cancel_driver,
    canCancelTurn: source === 'legacy_goal' && (running || actions.cancel_turn),
    canCancel,
    canArchive: source === 'unified' && actions.archive === true,
    canAmend: source === 'unified' && actions.amend === true,
    canVerify: canConfirm && source === 'unified' && actions.verify === true,
  }
}

/** 任务中心列表只需要「有目标或正在跑」的会话；普通闲聊会话留在历史列表里。 */
export function isTaskCandidate(view: TaskView): boolean {
  return view.status !== 'no_goal' || view.running
}

export type TaskBucket = 'attention' | 'active' | 'done'
export type TaskFilter = 'all' | TaskBucket | TaskUiStatus

export function matchesFilter(task: TaskView, filter: TaskFilter): boolean {
  if (filter === 'all' || taskBucket(task) === filter || task.status === filter) return true
  // 独立 DAG 节点可与受阻节点并存。保留主状态，同时让真实待批和在途任务可检索。
  if (filter === 'waiting_approval') return task.pendingApprovals > 0
  if (filter === 'running') return task.running || task.status === 'background'
  return false
}

/** 侧栏和任务面板使用同一分组，已结束的记录不占用侧栏。 */
export function taskBucket(task: TaskView): TaskBucket {
  if (task.pendingApprovals > 0 || ['waiting_approval', 'waiting_input', 'blocked', 'failed', 'unverified', 'interrupted', 'exhausted', 'unknown'].includes(task.status)) {
    return 'attention'
  }
  if (['running', 'background', 'paused', 'queued', 'waiting_child'].includes(task.status)) return 'active'
  return 'done'
}

export function taskTitle(view: TaskView): string {
  return view.brief?.objective || view.objective || view.goal?.objective || view.meta.title || '未命名任务'
}

/** 按「需要人关注 > 运行中 > 其余」排序，同组内新的在前。 */
export function sortTasks(views: TaskView[]): TaskView[] {
  const weight: Record<TaskUiStatus, number> = {
    waiting_approval: 0,
    waiting_input: 1,
    failed: 1,
    unknown: 3,
    waiting_child: 5,
    queued: 5,
    blocked: 1,
    unverified: 2,
    interrupted: 3,
    running: 4,
    background: 5,
    paused: 6,
    exhausted: 7,
    verified: 8,
    no_goal: 9,
    cancelled: 10,
    archived: 11,
  }
  return [...views].sort((a, b) => {
    const diff = weight[a.status] - weight[b.status]
    if (diff !== 0) return diff
    return (b.updatedAt || b.meta.created).localeCompare(a.updatedAt || a.meta.created)
  })
}

/** 人工确认接口的 409 冲突码 → 给用户看的一句话。 */
/** 创建和追加共同的输入边界，不把空白、小数或指数解析成授权。 */
export function taskRounds(text: string): number | null {
  return /^[1-9]\d{0,4}$/.test(text) && Number(text) <= 10000 ? Number(text) : null
}

export function confirmConflictMessage(code: string | null): string {
  switch (code) {
    case 'TASK_STALE':
      return '任务已更新，本次修改未生效。请核对最新版本后再操作。'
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
    case 'TASK_PROPOSAL_SUPERSEDED':
    case 'TASK_NO_PROPOSAL':
      return '变更提案已更新或已被处理（你看到的可能不是最新版）。已刷新，请基于最新提案重新确认或拒绝。'
    default:
      return '操作未通过后端校验，状态未修改，请刷新后重试。'
  }
}
