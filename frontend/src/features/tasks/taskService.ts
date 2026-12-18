/**
 * 任务中心数据加载器（FE-04）。
 *
 * 优先走产品接口层的聚合查询 `GET /tasks`（后端有界扫描 + 状态/目标过滤 + 偏移分页，
 * 解决 TASK-LIST-01「只扫最近 24 个会话」的问题）；旧后端没有该端点（404）或请求失败时
 * 自动回退到 FE-03 的按会话组合方式（读 `GET /sessions/{id}` + `/status` + `/approvals`），
 * 并在 `TaskOverview.source` 如实标明来源，界面提示降级，绝不把降级结果当成聚合接口的结果。
 */

import { api } from '../../core/api/client'
import type {
  ApprovalRequest,
  Goal,
  RecoveryView,
  SessionDetail,
  SessionMeta,
  SessionStatus,
  TaskActions,
  TaskAggregateItem,
  TaskProjection,
} from '../../core/contracts/types'
import { buildTaskView, isTaskCandidate, sortTasks, type TaskView } from './taskModel'

export interface TaskOverview {
  tasks: TaskView[]
  /** 扫描了多少个会话（后端有界扫描上限内）。 */
  scanned: number
  /** 单个会话读取失败的数量：部分失败仍展示其余任务。 */
  errors: number
  partial: boolean
  /** 数据来源：api = `GET /tasks` 聚合接口；legacy = 旧后端的按会话组合。 */
  source: 'api' | 'legacy'
  /** 后端有界扫描被截断（会话数超过上限）。 */
  truncated: boolean
  /** 下一页偏移游标（没有更多时为 null）。 */
  nextCursor: string | null
}

async function pool<T, R>(
  items: T[],
  limit: number,
  worker: (item: T, index: number) => Promise<R>,
): Promise<Array<R | null>> {
  const results: Array<R | null> = new Array(items.length).fill(null)
  let cursor = 0
  const runners = Array.from({ length: Math.min(limit, items.length) }, async () => {
    for (;;) {
      const index = cursor
      cursor += 1
      if (index >= items.length) return
      try {
        results[index] = await worker(items[index], index)
      } catch {
        results[index] = null
      }
    }
  })
  await Promise.all(runners)
  return results
}

function metaFromAggregate(item: TaskAggregateItem): SessionMeta {
  return {
    session_id: item.session_id,
    title: item.title,
    created: item.created_at,
    cwd: item.cwd,
    parent_session: item.parent_session,
    format_version: 1,
  }
}

/** 聚合项 → 界面任务视图（只做字段映射；不构造假的审批项）。 */
export function aggregateToView(
  item: TaskAggregateItem,
  meta?: SessionMeta,
  recovery?: RecoveryView | null,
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
  return buildTaskView(
    meta ?? metaFromAggregate(item),
    goal,
    projection,
    [],
    null,
    [],
    {
      actions: item.actions,
      recovery: item.recovery ?? recovery ?? null,
      pendingApprovals: item.pending_approvals,
      running: item.running,
      driverInflight: item.driver_inflight,
    },
  )
}

/** 聚合列表里只保留「有目标或正在运行/后台驱动」的候选任务（与旧路径的 isTaskCandidate 一致）。 */
function isAggregateCandidate(item: TaskAggregateItem): boolean {
  return (
    item.goal_id !== null ||
    item.task_status !== 'no_goal' ||
    item.running ||
    item.driver_inflight
  )
}

async function loadLegacyOverview(
  sessions: SessionMeta[],
  { signal, limit = 24 }: { signal?: AbortSignal; limit?: number },
): Promise<TaskOverview> {
  const recent = [...sessions]
    .sort((a, b) => b.created.localeCompare(a.created))
    .slice(0, limit)

  let errors = 0
  const details = await pool(recent, 4, async (meta) => {
    const detail = await api.getSession(meta.session_id, signal)
    return { meta, detail }
  })
  for (const item of details) {
    if (item === null) errors += 1
  }

  const seeds = details.filter((item): item is NonNullable<typeof item> => item !== null)
  const views = await pool(seeds, 4, async ({ meta, detail }, _index) => {
    let status: SessionStatus | null = null
    let approvals: ApprovalRequest[] = []
    const goal = detail.goal ?? null
    const projection = detail.task ?? null
    const candidate = goal !== null || (projection !== null && projection.status !== 'no_goal')
    if (candidate) {
      // status 是内存查询，很便宜；先拿它确认是否真的在跑。
      status = await api.sessionStatus(meta.session_id, signal).catch(() => null)
      if (status?.status === 'running') {
        approvals = await api.approvals(meta.session_id).catch(() => [])
      }
    }
    const view = buildTaskView(meta, goal, projection, detail.todos ?? [], status, approvals, {
      actions: detail.task?.actions,
      recovery: detail.recovery ?? null,
      pendingApprovals: detail.pending_approvals,
    })
    return { view, candidate }
  })

  const tasks = sortTasks(
    views
      .filter((item): item is NonNullable<typeof item> => item !== null)
      .map((item) => item.view)
      .filter(isTaskCandidate),
  )
  return {
    tasks,
    scanned: recent.length,
    errors,
    partial: errors > 0,
    source: 'legacy',
    truncated: false,
    nextCursor: null,
  }
}

export async function loadTaskOverview(
  sessions: SessionMeta[],
  { signal, limit = 24 }: { signal?: AbortSignal; limit?: number } = {},
): Promise<TaskOverview> {
  try {
    const page = await api.tasks({ limit: Math.max(limit, 50), cursor: undefined })
    if (signal?.aborted) throw new DOMException('aborted', 'AbortError')
    const byId = new Map(sessions.map((item) => [item.session_id, item]))
    const tasks = sortTasks(
      page.items
        .filter(isAggregateCandidate)
        .map((item) => aggregateToView(item, byId.get(item.session_id))),
    )
    return {
      tasks,
      scanned: page.scanned,
      errors: page.errors,
      partial: page.errors > 0,
      source: 'api',
      truncated: page.truncated,
      nextCursor: page.next_cursor,
    }
  } catch (err) {
    if ((err as { name?: string } | null)?.name === 'AbortError') throw err
    // 旧后端没有 `/tasks`（404）或接口不可用：回退到 FE-03 的按会话组合，并如实标注来源。
    return loadLegacyOverview(sessions, { signal, limit })
  }
}

/** 读取单个会话的完整任务视图（任务详情页与右侧面板共用）。 */
export async function loadTaskView(
  sessionId: string,
  signal?: AbortSignal,
): Promise<TaskView> {
  let detail: SessionDetail | null = null
  let detailError: unknown = null
  try {
    detail = await api.getSession(sessionId, signal)
  } catch (err) {
    detailError = err
  }
  let aggregate: (TaskAggregateItem & { recovery?: RecoveryView }) | null = null
  try {
    aggregate = await api.task(sessionId)
  } catch {
    aggregate = null
  }
  if (!detail) {
    if (aggregate) return aggregateToView(aggregate, undefined, aggregate.recovery)
    throw detailError ?? new Error('读取任务失败')
  }
  const projection = detail.task ?? null
  const goal = detail.goal ?? null
  const status = await api.sessionStatus(sessionId, signal).catch(() => null)
  const approvals =
    status?.status === 'running' ? await api.approvals(sessionId).catch(() => []) : []
  const actions: TaskActions | undefined = aggregate?.actions ?? projection?.actions
  return buildTaskView(detail.meta, goal, projection, detail.todos ?? [], status, approvals, {
    actions,
    recovery: aggregate?.recovery ?? detail.recovery ?? null,
    running: aggregate?.running,
    driverInflight: aggregate?.driver_inflight,
    pendingApprovals: aggregate?.pending_approvals ?? detail.pending_approvals,
  })
}
