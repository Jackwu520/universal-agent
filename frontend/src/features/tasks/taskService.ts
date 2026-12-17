/**
 * 任务中心数据加载器：只用现有真实接口组合出任务视图。
 *
 * 后端目前没有 `GET /tasks` 的聚合端点，这里按会话读取
 * `GET /sessions/{id}`（含 `task` / `goal` / `todos` 投影），再对「有目标或可能在跑」的
 * 会话补 `GET /sessions/{id}/status`；正在跑的再补 `/approvals` 判断是否在等审批。
 * 已记录接口需求 TASK-LIST-01（见开发报告第 7 节）。
 */

import { api } from '../../core/api/client'
import type { ApprovalRequest, SessionMeta, SessionStatus } from '../../core/contracts/types'
import { buildTaskView, isTaskCandidate, sortTasks, type TaskView } from './taskModel'

export interface TaskOverview {
  tasks: TaskView[]
  /** 扫描了多少个会话（最近的 N 个）。 */
  scanned: number
  /** 单个会话读取失败的数量：部分失败仍展示其余任务。 */
  errors: number
  partial: boolean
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

export async function loadTaskOverview(
  sessions: SessionMeta[],
  { signal, limit = 24 }: { signal?: AbortSignal; limit?: number } = {},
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
    const view = buildTaskView(meta, goal, projection, detail.todos ?? [], status, approvals)
    return { view, candidate }
  })

  const tasks = sortTasks(
    views
      .filter((item): item is NonNullable<typeof item> => item !== null)
      .map((item) => item.view)
      .filter(isTaskCandidate),
  )
  return { tasks, scanned: recent.length, errors, partial: errors > 0 }
}

/** 读取单个会话的完整任务视图（任务详情页与右侧面板共用）。 */
export async function loadTaskView(
  sessionId: string,
  signal?: AbortSignal,
): Promise<TaskView> {
  const detail = await api.getSession(sessionId, signal)
  const projection = detail.task ?? null
  const goal = detail.goal ?? null
  const status = await api.sessionStatus(sessionId, signal).catch(() => null)
  const approvals =
    status?.status === 'running' ? await api.approvals(sessionId).catch(() => []) : []
  return buildTaskView(detail.meta, goal, projection, detail.todos ?? [], status, approvals)
}
