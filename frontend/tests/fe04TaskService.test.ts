import { beforeEach, describe, expect, it, vi } from 'vitest'

import type {
  RecoveryView,
  SessionDetail,
  SessionMeta,
  SessionStatus,
  TaskActions,
  TaskViewRecord,
} from '../src/core/contracts/types'

const mocks = vi.hoisted(() => ({
  getSession: vi.fn(),
  sessionStatus: vi.fn(),
  approvals: vi.fn(),
  tasks: vi.fn(),
  task: vi.fn(),
  subagents: vi.fn(),
}))

vi.mock('../src/core/api/client', () => ({
  api: mocks,
  ApiError: class ApiError extends Error {
    status = 0
    code: string | null = null
  },
  errorText: (err: unknown) => (err instanceof Error ? err.message : String(err)),
}))

import { loadTaskOverview, loadTaskView } from '../src/features/tasks/taskService'

const META: SessionMeta = {
  session_id: 's1',
  title: '会话一',
  created: '2026-12-17T12:00:00.000Z',
  cwd: null,
  parent_session: null,
  format_version: 1,
}

const ACTIONS: TaskActions = {
  pause: false,
  resume: true,
  clear: true,
  cancel_turn: false,
  cancel_driver: true,
  confirm: false,
  reverify: false,
  cancel: false,
  archive: false,
  amend: false,
  verify: false,
}

/** `/task-views` 聚合记录（task_id 为唯一身份；四态由后端统一任务裁决）。 */
function item(overrides: Partial<TaskViewRecord> = {}): TaskViewRecord {
  return {
    task_id: 'task_1',
    source: 'unified',
    primary_session_id: 's1',
    session_ids: ['s1'],
    session_id: 's1',
    title: '会话一',
    name: '会话一',
    description: '',
    cwd: null,
    parent_session: null,
    created_at: '2026-12-17T12:00:00.000Z',
    updated_at: '2026-12-17T12:05:00.000Z',
    goal_id: 'g1',
    objective: '整理回忆录',
    phase: 'paused',
    task_status: 'paused',
    drivable: false,
    reason: null,
    round_no: 1,
    max_rounds: 3,
    rounds_started: 1,
    revision: 2,
    blocker: null,
    completion_verified: null,
    verification_state: null,
    verification_source: null,
    verification_reason: null,
    pending_approvals: 0,
    running: false,
    driver_inflight: false,
    open_turn: null,
    status: 'unknown',
    verification: 'unknown',
    run_state: 'unknown',
    notify_state: 'unknown',
    requirements_version: null,
    actions: ACTIONS,
    ...overrides,
  }
}

function detail(extra: Partial<SessionDetail> = {}): SessionDetail {
  return {
    meta: META,
    events: [],
    metrics: {
      turns_started: 1,
      turns_completed: 1,
      turns_aborted: 0,
      turns_failed: 0,
      steps: 1,
      assistant_messages: 1,
      tool_calls: 0,
      tool_errors: 0,
      approvals_asked: 0,
      approvals_denied: 0,
      retries: 0,
      usage: { input_tokens: 0, output_tokens: 0, cache_read_tokens: 0, cache_write_tokens: 0 },
    },
    todos: [],
    goal: null,
    task: {
      status: 'paused',
      drivable: false,
      reason: null,
      completion_verified: null,
    },
    ...extra,
  }
}

const IDLE: SessionStatus = {
  resident: true,
  status: 'idle',
  pending_next_turn: 0,
  pending_next_step: 0,
}

beforeEach(() => {
  for (const mock of Object.values(mocks)) mock.mockReset()
  mocks.sessionStatus.mockResolvedValue(IDLE)
  mocks.approvals.mockResolvedValue([])
  mocks.subagents.mockResolvedValue({ parent_session_id: 's1', count: 0, items: [] })
})

describe('loadTaskOverview（唯一事实来源是 /task-views 聚合）', () => {
  it('保留后端 actions 与待审批计数，普通会话由后端过滤而非前端扫描', async () => {
    mocks.tasks.mockResolvedValue({
      items: [
        item({ pending_approvals: 2, actions: ACTIONS }),
        item({
          task_id: 'task_2',
          source: 'legacy_goal',
          primary_session_id: 's2',
          session_ids: ['s2'],
          session_id: 's2',
          title: null,
          name: 's2',
          goal_id: null,
          objective: null,
          phase: null,
          task_status: 'no_goal',
          drivable: false,
          round_no: null,
          max_rounds: null,
          rounds_started: 0,
          revision: null,
          pending_approvals: 0,
          running: false,
          driver_inflight: false,
          actions: {
            pause: false,
            resume: false,
            clear: false,
            cancel_turn: false,
            cancel_driver: false,
            confirm: false,
            reverify: false,
            cancel: false,
            archive: false,
            amend: false,
            verify: false,
          },
        }),
      ],
      total: 2,
      scanned: 5,
      truncated: false,
      errors: 0,
      next_cursor: '50',
    })
    const overview = await loadTaskOverview([META], { limit: 50 })
    expect(mocks.tasks).toHaveBeenCalledWith({ limit: 50 })
    expect(overview.source).toBe('api')
    expect(overview.scanned).toBe(5)
    expect(overview.nextCursor).toBe('50')
    expect(overview.tasks).toHaveLength(2)
    const primary = overview.tasks.find((task) => task.taskId === 'task_1')
    expect(primary).toBeDefined()
    expect(primary?.sessionId).toBe('s1')
    // 有待审批时统一显示「等待审批」（需要人处理优先于暂停相位）。
    expect(primary?.status).toBe('waiting_approval')
    expect(primary?.pendingApprovals).toBe(2)
    expect(primary?.canResume).toBe(true)
    expect(primary?.canPause).toBe(false)
    expect(mocks.getSession).not.toHaveBeenCalled()
    expect(mocks.sessionStatus).not.toHaveBeenCalled()
  })

  it('后端报告 errors 时标记 partial，其余任务仍然展示', async () => {
    mocks.tasks.mockResolvedValue({
      items: [item()],
      total: 2,
      scanned: 3,
      truncated: false,
      errors: 1,
      next_cursor: null,
    })
    const overview = await loadTaskOverview([META], { limit: 24 })
    expect(mocks.tasks).toHaveBeenCalledWith({ limit: 50 })
    expect(overview.errors).toBe(1)
    expect(overview.partial).toBe(true)
    expect(overview.tasks).toHaveLength(1)
  })
})

describe('loadTaskView（单任务完整视图）', () => {
  it('合并聚合接口的 actions / recovery / 待审批计数与详情接口的目标', async () => {
    const recovery: RecoveryView = {
      pending_turn: 2,
      needs_repair: true,
      notes: [{ code: 'tool_outcome_unknown', tool: 'shell', arguments: { command: 'ls' } }],
      tool_outcome_unknown: 1,
      tool_not_started: 0,
      can_resume: true,
      can_reverify: false,
      message: '上一轮中断，有 1 个工具调用结果未知（不会自动重放）',
    }
    mocks.getSession.mockResolvedValue(
      detail({ todos: [{ content: '列回忆录提纲', status: 'in_progress' }] }),
    )
    mocks.task.mockResolvedValue(
      item({ pending_approvals: 3, recovery, actions: ACTIONS }),
    )
    const view = await loadTaskView('task_1')
    expect(mocks.task).toHaveBeenCalledWith('task_1')
    expect(view.taskId).toBe('task_1')
    expect(view.sessionId).toBe('s1')
    expect(view.canResume).toBe(true)
    expect(view.canClear).toBe(true)
    expect(view.pendingApprovals).toBe(3)
    expect(view.recovery?.needs_repair).toBe(true)
    expect(view.recovery?.tool_outcome_unknown).toBe(1)
    expect(view.goal?.objective).toBe('整理回忆录')
    expect(view.todos).toHaveLength(1)
  })

  it('会话详情读取失败时仍按聚合记录构建视图（todos 为空，actions 来自后端）', async () => {
    mocks.getSession.mockRejectedValue(new Error('会话读取失败'))
    mocks.task.mockResolvedValue(item({ actions: ACTIONS }))
    const view = await loadTaskView('task_1')
    expect(view.status).toBe('paused')
    expect(view.canResume).toBe(true)
    expect(view.recovery).toBeNull()
    expect(view.todos).toEqual([])
  })

  it('brief 与待确认变更提案透传到详情视图', async () => {
    mocks.getSession.mockResolvedValue(detail())
    mocks.task.mockResolvedValue(
      item({
        brief: {
          objective: '整理回忆录',
          requirements: ['列提纲'],
          constraints: [],
          deliverables: [],
          acceptance: [
            {
              kind: 'file_exists',
              path: 'README.md',
              value: null,
              command: null,
              timeout_s: null,
            },
          ],
        },
        brief_change_proposal: {
          proposal_hash: 'hash-1',
          base_version: 2,
          patch: { requirements: ['补充约束'] },
          reason: '用户调整要求',
          source_event_seq: 9,
          needs_confirm: true,
          at: '2026-12-17T12:10:00.000Z',
        },
      }),
    )
    const view = await loadTaskView('task_1')
    expect(view.brief?.acceptance[0].kind).toBe('file_exists')
    expect(view.briefChangeProposal?.proposal_hash).toBe('hash-1')
    expect(view.briefChangeProposal?.patch).toEqual({ requirements: ['补充约束'] })
  })
})
