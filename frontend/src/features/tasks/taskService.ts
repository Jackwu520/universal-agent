/**
 * 任务中心数据加载器（FE-04 / R02）。
 *
 * 唯一事实来源是后端 `GET /task-views`：它以 UnifiedTask list 为主，每个正式任务一条
 * 记录（task_id 为唯一身份），旧 Goal-only 会话以 `source="legacy_goal"` 只读投影。
 * 前端只做字段映射：不再按会话扫描自行裁决任务身份，也不把普通聊天塞进任务中心。
 */

import { api } from '../../core/api/client'
import type {
  ApprovalRequest,
  Goal,
  SessionDetail,
  SessionMeta,
  SessionStatus,
  TaskAggregateItem,
  TaskProjection,
  TaskViewRecord,
  TasksPage,
} from '../../core/contracts/types'
import { buildTaskView, sortTasks, type TaskView } from './taskModel'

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
    session_id: item.primary_session_id ?? item.session_id ?? item.task_id,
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
  const goal: Goal | null =
    item.goal_id !== null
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
    status: item.task_status,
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
  return buildTaskView(meta ?? metaFromAggregate(item), goal, projection, [], status ?? null, approvals, {
    actions: item.actions,
    recovery: item.recovery ?? null,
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
    brief: item.brief,
    briefChangeProposal: item.brief_change_proposal,
  })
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
  const page = await api.tasks({ limit: Math.max(limit, 50) })
  if (signal?.aborted) throw new DOMException('aborted', 'AbortError')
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

/** 按游标追加一页任务（「加载更多」用；请求/映射与首屏列表保持一致）。 */
export async function loadTaskPage(
  cursor: string,
  limit: number,
): Promise<{ tasks: TaskView[]; nextCursor: string | null; truncated: boolean }> {
  const page = await api.tasks({ limit, cursor })
  return {
    tasks: viewsFromPage(page),
    nextCursor: page.next_cursor,
    truncated: page.truncated,
  }
}

/** 把新一页任务按 taskId 去重追加到已有列表（分页期间轮询可能已带回同一任务）。 */
export function mergeTaskViews(prev: TaskView[], extra: TaskView[]): TaskView[] {
  const seen = new Set(prev.map((item) => item.taskId))
  return [...prev, ...extra.filter((item) => !seen.has(item.taskId))]
}

/** 聚合记录 + 会话细节 → 完整任务视图（不含聚合项的二次请求）。 */
async function hydrateTaskView(
  aggregate: TaskViewRecord,
  signal?: AbortSignal,
): Promise<TaskView> {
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
  const approvals =
    status?.status === 'running' ? await api.approvals(sid as string).catch(() => []) : []
  const view = aggregateToView(aggregate, detail?.meta, status, approvals)
  view.todos = detail?.todos ?? []
  view.recovery = aggregate.recovery ?? detail?.recovery ?? null
  return view
}

/** 按 task_id 读取单条任务完整视图（兼容 `goal:<session_id>` 只读投影）。 */
export async function loadTaskView(
  taskId: string,
  signal?: AbortSignal,
): Promise<TaskView> {
  const aggregate = await api.task(taskId)
  return hydrateTaskView(aggregate, signal)
}

export interface TaskDetailBundle {
  view: TaskView
  subagents: TaskAggregateItem[]
}

/**
 * 任务详情 + 子代理一并读取（R19）：聚合记录只请求一次，子代理与会话细节并行拉取；
 * 子代理读取失败不影响任务详情（与原先各自 `.catch` 的容错一致）。
 */
export async function loadTaskDetail(
  taskId: string,
  signal?: AbortSignal,
): Promise<TaskDetailBundle> {
  const aggregate = await api.task(taskId)
  const sid = aggregate.primary_session_id ?? aggregate.session_id ?? null
  const [view, subagents] = await Promise.all([
    hydrateTaskView(aggregate, signal),
    sid ? api.subagents(sid, signal).catch(() => null) : Promise.resolve(null),
  ])
  return { view, subagents: subagents?.items ?? [] }
}
