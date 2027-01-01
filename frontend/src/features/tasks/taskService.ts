/**
 * 任务中心数据加载器（FE-04 / R02）。
 *
 * 唯一事实来源是后端 `GET /task-views`：它以 UnifiedTask list 为主，每个正式任务一条
 * 记录（task_id 为唯一身份），旧 Goal-only 会话以 `source="legacy_goal"` 只读投影。
 * 前端只做字段映射：不再按会话扫描自行裁决任务身份，也不把普通聊天塞进任务中心。
 */

import { ApiError, api } from '../../core/api/client'
import type {
  ApprovalRequest,
  Goal,
  ProjectTaskInput,
  ProjectTaskReceipt,
  SessionDetail,
  SessionMeta,
  SessionStatus,
  TaskAggregateItem,
  TaskExecutionTrace,
  TaskProjection,
  TaskTraceCall,
  TaskTraceTurn,
  TaskViewRecord,
  TasksPage,
} from '../../core/contracts/types'
import { buildTaskView, hasTaskState, sortTasks, taskOperationMode, type TaskView } from './taskModel'
import { conditionsEqual } from '../chat/GoalEditor'

export interface TaskOverview {
  tasks: TaskView[]
  /** 后端扫描了多少个会话（有界扫描上限内）。 */
  scanned: number
  errors: number
  partial: boolean
  /** 数据来源：api = 聚合接口；legacy 仅旧后端兼容字段，正常路径恒为 api。 */
  source: 'api' | 'legacy'
  truncated: boolean
  nextCursor: string | null
}

function metaFromAggregate(item: TaskViewRecord): SessionMeta {
  return {
    session_id: item.primary_session_id ?? item.session_id ?? '',
    title: item.title ?? item.name ?? null,
    created: item.created_at,
    cwd: item.cwd,
    parent_session: item.parent_session,
    format_version: 1,
  }
}

/** 聚合项 → 界面任务视图（只做字段映射；task_id 与四态由后端裁决）。 */
export function aggregateToView(
  item: TaskViewRecord,
  meta?: SessionMeta,
  status?: SessionStatus | null,
  approvals: ApprovalRequest[] = [],
): TaskView {
  const scoped = hasTaskState(item.source, item.status)
  const goal: Goal | null =
    !scoped && item.goal_id
      ? {
          id: item.goal_id,
          objective: item.objective ?? '',
          phase: item.phase ?? 'active',
          revision: item.revision ?? 1,
          rounds_started: item.rounds_started ?? 0,
          max_rounds: item.max_rounds ?? 0,
          blocker: item.blocker,
          verification: item.verification_state
            ? {
                state: item.verification_state,
                reason: item.verification_reason ?? '',
                checked_at: '',
                evidence: [],
                source: item.verification_source ?? 'program',
              }
            : null,
          acceptance: null,
          created_at: item.created_at,
          updated_at: item.updated_at,
        }
      : null
  const projection: TaskProjection = {
    status: item.task_status === 'unknown' ? goal?.phase ?? 'no_goal' : item.task_status,
    drivable: item.drivable,
    reason: item.reason,
    completion_verified: item.completion_verified,
    goal_id: item.goal_id,
    phase: item.phase,
    revision: item.revision,
    round_no: item.round_no,
    max_rounds: item.max_rounds,
    verification_state: item.verification_state,
    verification_source: item.verification_source,
    verification_reason: item.verification_reason,
    evidence: [],
    blocker: item.blocker,
    actions: item.actions,
  }
  const view = buildTaskView(meta ?? metaFromAggregate(item), goal, projection, [], status ?? null, approvals, {
    actions: item.actions,
    recovery: scoped ? null : item.recovery ?? null,
    objective: item.objective,
    updatedAt: item.updated_at,
    pendingApprovals: item.pending_approvals,
    running: item.running,
    driverInflight: item.driver_inflight,
    taskId: item.task_id,
    source: item.source,
    taskStatus: item.status,
    verificationState: item.verification,
    runState: item.run_state,
    notifyState: item.notify_state,
    requirementsVersion: item.requirements_version,
    primarySessionId: item.primary_session_id,
    sessionIds: item.session_ids,
    revision: item.revision,
    roundBudget: validBudget(item.round_budget) ? item.round_budget : undefined,
    operationMode: taskOperationMode(item.operation_mode),
    brief: item.brief,
    briefChangeProposal: item.brief_change_proposal,
  })
  // 只对比同源的原始信号；旧会话二次读取的 running、审批数组不能与摘要做等值判断。
  view.aggregateSignal = JSON.stringify([
    item.status, item.run_state, item.notify_state, item.operation_mode, item.task_status, item.phase, item.drivable, item.verification,
    item.completion_verified, item.verification_state, item.verification_source, item.blocker,
    item.running, item.driver_inflight, item.open_turn, item.pending_approvals,
    // 轮次由主会话推进，可能并不改变任务修订号。摘要只比较轮号和计数，不存执行明细。
    ...(item.source === 'unified' ? [item.round_no, item.rounds_started, item.round_budget?.limit, item.round_budget?.used] : []),
    item.brief_change_proposal?.proposal_hash, item.requirements_version,
    Object.entries(item.actions ?? {}).filter(([, allowed]) => allowed === true).map(([key]) => key).sort(),
  ])
  return view
}

/** 聚合分页 → 任务视图列表（列表首屏与分页追加共用同一映射）。 */
function viewsFromPage(page: TasksPage): TaskView[] {
  return page.items.map((item) => aggregateToView(item))
}

/** 任务列表：后端已按 task_id 去重并排除普通聊天，前端不再按会话裁决。 */
export async function loadTaskOverview(
  _sessions: SessionMeta[],
  { signal, limit = 24 }: { signal?: AbortSignal; limit?: number } = {},
): Promise<TaskOverview> {
  // 轮询至多发一页（200 条）。仅手动重扫超长列表时顺着新游标重建已读窗口。
  const size = Math.max(limit, 50)
  let result = await loadTaskPage(null, Math.min(size, 200), signal)
  for (let offset = 200; offset < size && result.nextCursor; offset += 200) {
    const page = await loadTaskPage(result.nextCursor, Math.min(size - offset, 200), signal)
    result = appendTaskPage(result, page)
  }
  return result
}

/** 首屏 / 续页共用单一映射；续页的扫描错误、截断提示不能丢。 */
export async function loadTaskPage(
  cursor: string | null,
  limit: number,
  signal?: AbortSignal,
): Promise<TaskOverview> {
  const params = cursor ? { limit, cursor } : { limit }
  const page = await (signal ? api.tasks(params, signal) : api.tasks(params))
  if (signal?.aborted) throw new DOMException('aborted', 'AbortError')
  if (cursor && page.next_cursor === cursor) throw new Error('任务分页位置未更新，请重新扫描。')
  return {
    tasks: sortTasks(viewsFromPage(page)),
    scanned: page.scanned,
    errors: page.errors,
    partial: page.errors > 0,
    source: 'api',
    truncated: page.truncated,
    nextCursor: page.next_cursor,
  }
}

export function appendTaskPage(previous: TaskOverview, page: TaskOverview): TaskOverview {
  return {
    ...page,
    tasks: mergeTaskViews(previous.tasks, page.tasks),
    truncated: previous.truncated || page.truncated,
    errors: Math.max(previous.errors, page.errors),
    partial: previous.partial || page.partial,
  }
}

/** 旧 Goal 的 taskId 只是会话别名。替换目标会重置 revision，备注也必须分开。 */
export function taskScopeKey(view: TaskView): string {
  return JSON.stringify([view.source, view.taskId, view.goal?.id ?? null])
}

/** 同一目标先比后端修订，再比读取发起顺序。换目标时修订不可比。 */
function newerThan(item: TaskView, old: TaskView): boolean {
  if (taskScopeKey(item) === taskScopeKey(old) && item.revision !== old.revision) {
    return (item.revision ?? -1) > (old.revision ?? -1)
  }
  return (item.readSequence ?? 0) > (old.readSequence ?? 0)
}

/** 把新一页任务按 taskId 去重追加到已有列表（分页期间轮询可能已带回同一任务）。 */
export function mergeTaskViews(prev: TaskView[], extra: TaskView[]): TaskView[] {
  const byId = new Map(prev.map(item => [item.taskId, item]))
  for (const item of extra) {
    const old = byId.get(item.taskId)
    if (!old || newerThan(item, old)) {
      byId.set(item.taskId, item)
    }
  }
  return sortTasks([...byId.values()])
}

export interface TaskReads {
  overview?: TaskOverview
  snapshot?: TaskDetailBundle
  /** 已离开分页窗口的摘要只参与读序检查，不并回列表，也不能作为详情展示。 */
  offPage?: Map<string, TaskView>
  checks: Map<string, string | null>
  windowSize: number
}

export function taskSummary(reads: TaskReads, id: string): TaskView | undefined {
  return reads.overview?.tasks.find(item => item.taskId === id) ?? reads.offPage?.get(id)
}

/** 保留详情编辑上下文；切离、读取异常或过时后不再展示上次读取的变更号。 */
export function discardTrace(snapshot: TaskDetailBundle | undefined, id: string) {
  return snapshot?.view.taskId === id && snapshot.executionTrace
    ? { ...snapshot, executionTrace: undefined } : snapshot
}

/** 刷新只保留本次可见集合；旧摘要不能覆盖较新的单读，摘要本身也不解除拒绝锁。 */
export function receivePage(previous: TaskReads, page: TaskOverview, sequence: number, size: number, append = false): TaskReads {
  const detail = previous.snapshot?.view
  const tasks = page.tasks.map(task => {
    const row = { ...task, readSequence: sequence }
    // 同版本、同状态的摘要保留详情已补齐的会话信号，列表与详情不分裂。
    return detail?.taskId === row.taskId && !detailOutdated(detail, row) && newerThan(row, detail)
      ? { ...detail, readSequence: sequence } : row
  })
  const latest = detail ? [detail] : []
  const ids = new Set(tasks.map(task => task.taskId))
  const prior = [...(previous.overview?.tasks ?? []), ...(previous.offPage?.values() ?? [])]
  const known = [...prior, ...latest].filter(task => ids.has(task.taskId))
  const incoming = { ...page, tasks: mergeTaskViews(tasks, known) }
  const overview = append && previous.overview ? appendTaskPage(previous.overview, incoming) : incoming
  // 通知直达可跨过可见窗口。离窗不能抹掉已见过的冲突，也不能让更早的在途单读解锁。
  const visible = new Set(overview.tasks.map(task => task.taskId))
  const offPage = new Map<string, TaskView>()
  for (const row of prior) {
    if (!visible.has(row.taskId) && (row.taskId === detail?.taskId || previous.checks.get(row.taskId) === null)) {
      offPage.set(row.taskId, row)
    }
  }
  const next = {
    ...previous,
    windowSize: size,
    overview,
    offPage,
  }
  if (detail && detailOutdated(detail, taskSummary(next, detail.taskId))) {
    next.snapshot = discardTrace(previous.snapshot, detail.taskId)
  }
  return next
}

export function receiveDetail(previous: TaskReads, bundle: TaskDetailBundle, sequence: number, selected: boolean): TaskReads {
  const view = { ...bundle.view, readSequence: sequence }
  const id = view.taskId
  const checks = new Map(previous.checks)
  const { overview, snapshot } = previous
  const summary = taskSummary(previous, id)
  // 同版本、同动作的轮询摘要不是冲突，不能让跨过轮询周期的慢单读一直失败。
  if (detailOutdated(view, summary) || (snapshot?.view.taskId === id && detailOutdated(view, snapshot.view))) {
    checks.set(id, '任务已更新，请重新读取后再操作。')
    return { ...previous, checks, snapshot: discardTrace(snapshot, id) }
  }
  checks.delete(id)
  const offPage = new Map(previous.offPage)
  offPage.delete(id)
  if (summary && newerThan(summary, view)) view.readSequence = summary.readSequence ?? sequence
  return {
    ...previous,
    checks,
    offPage,
    snapshot: selected ? { ...bundle, view } : discardTrace(snapshot, id),
    overview: summary && overview ? {
      ...overview, tasks: sortTasks(overview.tasks.map(item => item.taskId === id ? view : item)),
    } : overview,
  }
}

export function detailOutdated(detail: TaskView, summary: TaskView | undefined): boolean {
  if (!summary || !newerThan(summary, detail)) return false
  return taskScopeKey(summary) !== taskScopeKey(detail) || summary.revision !== detail.revision ||
    summary.sessionId !== detail.sessionId || summary.aggregateSignal !== detail.aggregateSignal
}

/** 兼容旧会话缺 task_id；正式任务有四态时必须明确同任务，不能借用整个会话的审批。 */
async function taskApprovals(aggregate: TaskViewRecord, sid: string, scoped: boolean): Promise<ApprovalRequest[]> {
  const pending = await api.approvals(sid).catch(() => [])
  return pending.filter(item => (item.task_id === aggregate.task_id || (!scoped && !item.task_id)) &&
    (!item.session_id || item.session_id === sid) && (!item.output_session || item.output_session === sid) &&
    (!item.timeout_at || Date.parse(item.timeout_at) > Date.now()))
}

/** 聚合记录 + 会话细节 → 完整任务视图（不含聚合项的二次请求）。 */
async function hydrateTaskView(
  aggregate: TaskViewRecord,
  signal?: AbortSignal,
): Promise<TaskView> {
  if (hasTaskState(aggregate.source, aggregate.status)) {
    const primary = aggregate.primary_session_id
    // 审批列表可能包含同会话其他任务和群聊子会话；聚合计数为零时不展示旧记录。
    const approvals = primary && aggregate.pending_approvals > 0
      ? await taskApprovals(aggregate, primary, true) : []
    return aggregateToView(aggregate, undefined, null, approvals)
  }
  const sid = aggregate.primary_session_id ?? aggregate.session_id
  let detail: SessionDetail | null = null
  if (sid) {
    try {
      detail = await api.getSession(sid, signal)
    } catch {
      detail = null
    }
  }
  const status = sid ? await api.sessionStatus(sid, signal).catch(() => null) : null
  const approvals = sid && status?.status === 'running' ? await taskApprovals(aggregate, sid, false) : []
  const view = aggregateToView(aggregate, detail?.meta, status, approvals)
  view.todos = detail?.todos ?? []
  view.recovery = aggregate.recovery ?? detail?.recovery ?? null
  return view
}

async function readTask(taskId: string, signal?: AbortSignal): Promise<TaskViewRecord> {
  const aggregate = await (signal ? api.task(taskId, signal) : api.task(taskId))
  if (aggregate.task_id !== taskId) throw new ApiError(409, '返回的任务与所选任务不一致，请重新打开。')
  return aggregate
}

/** 名称相同、同会话的旧 Goal、同号异内容，都不能当作本次提交成功。 */
function matchesBrief(input: ProjectTaskInput, brief: TaskViewRecord['brief']): boolean {
  return brief?.objective === input.objective && brief.constraints?.length === 0 && brief.requirements?.length === 0
    && Array.isArray(brief.deliverables) && brief.deliverables.length === input.deliverables.length
    && brief.deliverables.every((path, index) => path === input.deliverables[index])
    && Array.isArray(brief.acceptance) && brief.acceptance.every(Boolean)
    && conditionsEqual(input.conditions, brief.acceptance)
}

function validBudget(budget: TaskViewRecord['round_budget']): boolean {
  return !!budget && Number.isSafeInteger(budget.limit) && budget.limit > 0
    && Number.isSafeInteger(budget.used) && budget.used >= 0 && budget.used <= budget.limit
}

export function matchesSubmission(input: ProjectTaskInput, task: ProjectTaskReceipt): boolean {
  return task?.source === 'user' && task.id === input.task_id && task.name === input.name
    && !!taskOperationMode(task.operation_mode) && task.operation_mode === input.operation_mode
    && validBudget(task.round_budget) && task.round_budget.limit === input.round_limit && task.round_budget.used === 0
    && task.links?.primary_session_id === input.session_id && task.links.workspace === input.workspace_root
    && matchesBrief(input, task.brief)
}

/** 只核对原编号，不用可能截断或落后的列表，更不补发 POST。刷新后仅剩编号时不推断内容相同。 */
export async function checkSubmission(id: string, input?: ProjectTaskInput): Promise<TaskViewRecord> {
  const row = await readTask(id, AbortSignal.timeout(15000))
  if (row.source !== 'unified' || !row.primary_session_id || !row.cwd || !row.brief || !row.name
    || !taskOperationMode(row.operation_mode)) {
    throw new Error('未找到可核对的正式项目任务。')
  }
  if (input && (row.task_id !== input.task_id || row.name !== input.name
    || !validBudget(row.round_budget) || row.round_budget?.limit !== input.round_limit
    || row.operation_mode !== input.operation_mode
    || row.primary_session_id !== input.session_id || row.cwd !== input.workspace_root
    || !matchesBrief(input, row.brief))) {
    throw new Error('同号任务与提交内容或项目不一致，请在任务列表人工核对。')
  }
  return row
}

/** 已知操作上限的回执必须保持原任务和原模式；异常仅交给原编号读回，不重发写。 */
export function verifyTaskOperationReceipt(task: TaskView, receipt: unknown): void {
  // 兼容没有模式字段的旧任务视图，但不把它们称为已核对操作上限。
  if (!task.operationMode) return
  if (!receipt || typeof receipt !== 'object' || !('id' in receipt) || receipt.id !== task.taskId
    || !('operation_mode' in receipt) || taskOperationMode(receipt.operation_mode) !== task.operationMode) {
    throw new Error('操作回执与原任务编号或操作上限不符，未自动重试')
  }
}

export async function extendRoundBudget(task: TaskView, additional: number): Promise<string> {
  const before = task.roundBudget
  if (!before || task.source !== 'unified' || !task.revision || task.taskStatus !== 'paused'
    || task.actions.extend_rounds !== true) throw new Error('请刷新后核对任务预算。')
  const { task: receipt } = await api.extendTaskBudget(task.taskId, task.revision, additional)
  verifyTaskOperationReceipt(task, receipt)
  if (receipt?.id !== task.taskId || receipt.status !== 'paused' || receipt.revision !== task.revision + 1
    || receipt.round_budget?.used !== before.used || receipt.round_budget.limit !== before.limit + additional) {
    throw new Error('追加回执与本次操作不符，未自动重试')
  }
  return `已追加 ${additional} 轮，总上限 ${receipt.round_budget.limit} 轮。任务仍暂停。`
}

/** 按 task_id 读取单条任务完整视图（兼容 `goal:<session_id>` 只读投影）。 */
export async function loadTaskView(
  taskId: string,
  signal?: AbortSignal,
): Promise<TaskView> {
  const aggregate = await readTask(taskId)
  return hydrateTaskView(aggregate, signal)
}

export interface TaskDetailBundle {
  view: TaskView
  subagents: TaskAggregateItem[]
  executionTrace?: TaskExecutionTrace
}

// 白名单与展示共用同一张表。不要在详情或列表里保留任意工具名、正文、参数或错误。
export const TRACE_TOOL = {
  read_file: '读取文件', list_dir: '列出目录', glob: '查找文件', grep: '检索内容', shell: '运行命令',
  write_file: '写入文件', edit_file: '编辑文件', propose_patch: '提交修改提案',
  apply_change: '应用提案', revert_change: '撤销变更或丢弃提案', other: '其他工具',
} satisfies Record<TaskTraceCall['tool'], string>

export const TRACE_OUTCOME = {
  success: '工具成功', failed: '工具失败', not_executed: '未执行', partial: '执行中断，可能已生效',
  unknown: '结果未知', unmatched: '结果无法配对',
} satisfies Record<TaskTraceCall['outcome'], string>

export const TRACE_END = {
  completed: '本轮结束', blocked: '受阻', error: '出错', aborted: '已停止',
  max_tokens: '达到输出上限', interrupted: '意外中断', forked: '已分叉',
} satisfies Record<NonNullable<TaskTraceTurn['end_reason']>, string>

function readTrace(item: TaskViewRecord): TaskExecutionTrace | undefined {
  const trace = item.execution_trace
  if (item.source !== 'unified' || !trace || trace.task_id !== item.task_id ||
    typeof trace.session_id !== 'string' || !trace.session_id.trim() || trace.session_id !== item.primary_session_id ||
    typeof trace.truncated !== 'boolean' || !Array.isArray(trace.turns) || trace.turns.length > 10) return
  const turns: TaskTraceTurn[] = []
  const events = new Set<number>()
  let lastCall = -1
  let latestEvent = -1
  for (const row of trace.turns) {
    if (!row || !Number.isSafeInteger(row.turn) || row.turn <= (turns.at(-1)?.turn ?? 0) ||
      (row.end_reason !== null && (typeof row.end_reason !== 'string' || !Object.hasOwn(TRACE_END, row.end_reason))) ||
      !Array.isArray(row.tools) || row.tools.length > 10) return
    const tools: TaskTraceCall[] = []
    lastCall = latestEvent
    for (const call of row.tools) {
      if (!call) return
      const { step, call_seq, result_seq, tool, outcome, change_id } = call
      if (!Number.isSafeInteger(step) || step < 1 || !Number.isSafeInteger(call_seq) ||
        call_seq <= lastCall || events.has(call_seq) || typeof tool !== 'string' || !Object.hasOwn(TRACE_TOOL, tool) ||
        typeof outcome !== 'string' || !Object.hasOwn(TRACE_OUTCOME, outcome) ||
        (outcome === 'unmatched') !== (result_seq === null)) return
      if (result_seq !== null) {
        if (!Number.isSafeInteger(result_seq) || result_seq <= call_seq || events.has(result_seq)) return
        events.add(result_seq)
      }
      if (change_id !== null && (typeof change_id !== 'string' || !/^chg_[0-9a-f]{12}$/.test(change_id) ||
        outcome !== 'success' || !['write_file', 'edit_file', 'propose_patch', 'apply_change', 'revert_change'].includes(tool))) return
      events.add(call_seq)
      lastCall = call_seq
      latestEvent = Math.max(latestEvent, result_seq ?? call_seq)
      tools.push({ step, call_seq, result_seq, tool, outcome, change_id })
    }
    turns.push({ turn: row.turn, end_reason: row.end_reason, tools })
  }
  if (item.round_no !== (turns.at(-1)?.turn ?? null) || !Number.isSafeInteger(item.rounds_started) ||
    turns.length !== Math.min(10, item.rounds_started) ||
    (!trace.truncated && item.rounds_started > turns.length) ||
    (trace.truncated && item.rounds_started === turns.length && !turns.some(row => row.tools.length === 10))) return
  return { task_id: item.task_id, session_id: trace.session_id, truncated: trace.truncated, turns }
}

/**
 * 任务详情 + 子代理一并读取（R19）：聚合记录只请求一次，子代理与会话细节并行拉取；
 * 子代理读取失败不影响任务详情（与原先各自 `.catch` 的容错一致）。
 */
export async function loadTaskDetail(
  taskId: string,
  signal?: AbortSignal,
): Promise<TaskDetailBundle> {
  const aggregate = await readTask(taskId, signal)
  if (hasTaskState(aggregate.source, aggregate.status)) {
    // 子代理端点只标会话关系，不能把全部会话子代理归给某一条正式任务。
    return { view: await hydrateTaskView(aggregate, signal), subagents: [], executionTrace: readTrace(aggregate) }
  }
  const sid = aggregate.primary_session_id ?? aggregate.session_id ?? null
  const [view, subagents] = await Promise.all([
    hydrateTaskView(aggregate, signal),
    sid ? api.subagents(sid, signal).catch(() => null) : Promise.resolve(null),
  ])
  return { view, subagents: subagents?.items ?? [] }
}
