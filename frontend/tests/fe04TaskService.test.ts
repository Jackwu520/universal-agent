import { beforeEach, describe, expect, it, vi } from 'vitest'

import type {
  Goal,
  SessionDetail,
  SessionMeta,
  TaskActions,
  TaskAggregateItem,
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
}

function item(overrides: Partial<TaskAggregateItem> = {}): TaskAggregateItem {
  return {
    session_id: 's1',
    title: '会话一',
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
    actions: ACTIONS,
    ...overrides,
  }
}

function goal(overrides: Partial<Goal> = {}): Goal {
  return {
    id: 'g1',
    objective: '整理回忆录',
    phase: 'paused',
    revision: 2,
    rounds_started: 1,
    max_rounds: 3,
    blocker: null,
    verification: null,
    acceptance: null,
    created_at: '2026-12-17T12:00:00.000Z',
    updated_at: '2026-12-17T12:05:00.000Z',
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
      usage: { input_tokens: 0, output_tokens: 0 },
    },
    todos: [],
    goal: goal(),
    task: {
      status: 'paused',
      drivable: false,
      reason: null,
      completion_verified: null,
      actions: undefined,
    },
    ...extra,
  }
}

beforeEach(() => {
  for (const mock of Object.values(mocks)) mock.mockReset()
  mocks.sessionStatus.mockResolvedValue({
    resident: true,
    status: 'idle',
    pending_next_turn: 0,
    pending_next_step: 0,
  })
  mocks.approvals.mockResolvedValue([])
})

describe('loadTaskOverview（优先聚合接口，失败回退旧路径）', () => {
  it('走 /tasks 聚合：过滤普通会话、保留后端 actions 与待审批计数', async () => {
    mocks.tasks.mockResolvedValue({
      items: [
        item({ pending_approvals: 2, actions: ACTIONS }),
        item({
          session_id: 's2',
          title: null,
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
    expect(mocks.tasks).toHaveBeenCalledWith({ limit: 50, cursor: undefined })
    expect(overview.source).toBe('api')
    expect(overview.scanned).toBe(5)
    expect(overview.nextCursor).toBe('50')
    expect(overview.tasks).toHaveLength(1)
    expect(overview.tasks[0].sessionId).toBe('s1')
    // 有待审批时统一显示「等待审批」（需要人处理优先于暂停相位）。
    expect(overview.tasks[0].status).toBe('waiting_approval')
    expect(overview.tasks[0].pendingApprovals).toBe(2)
    expect(overview.tasks[0].canResume).toBe(true)
    expect(overview.tasks[0].canPause).toBe(false)
    expect(mocks.getSession).not.toHaveBeenCalled()
  })

  it('旧后端没有 /tasks：自动回退按会话组合并如实标注 source=legacy', async () => {
    mocks.tasks.mockRejectedValue(new Error('404 Not Found'))
    mocks.getSession.mockResolvedValue(detail())
    const overview = await loadTaskOverview([META], { limit: 24 })
    expect(overview.source).toBe('legacy')
    expect(overview.tasks).toHaveLength(1)
    expect(overview.tasks[0].canResume).toBe(true)
    expect(mocks.getSession.mock.calls[0][0]).toBe('s1')
  })
})

describe('loadTaskView（单会话完整视图）', () => {
  it('合并聚合接口的 actions / recovery / 待审批计数与详情接口的目标', async () => {
    mocks.getSession.mockResolvedValue(detail())
    mocks.task.mockResolvedValue({
      ...item({ pending_approvals: 3 }),
      recovery: {
        pending_turn: 2,
        needs_repair: true,
        notes: [{ code: 'tool_outcome_unknown', tool: 'shell', arguments: { command: 'ls' } }],
        tool_outcome_unknown: 1,
        tool_not_started: 0,
        can_resume: true,
        can_reverify: false,
        message: '上一轮中断，有 1 个工具调用结果未知（不会自动重放）',
      },
    })
    const view = await loadTaskView('s1')
    expect(view.sessionId).toBe('s1')
    expect(view.canResume).toBe(true)
    expect(view.canClear).toBe(true)
    expect(view.pendingApprovals).toBe(3)
    expect(view.recovery?.needs_repair).toBe(true)
    expect(view.recovery?.tool_outcome_unknown).toBe(1)
    expect(view.goal?.objective).toBe('整理回忆录')
  })

  it('旧后端没有 /tasks/{id}：仍可凭 getSession 详情构建视图（按相位保守推导 actions）', async () => {
    mocks.getSession.mockResolvedValue(detail())
    mocks.task.mockRejectedValue(new Error('404'))
    const view = await loadTaskView('s1')
    expect(view.status).toBe('paused')
    expect(view.canResume).toBe(true)
    expect(view.recovery).toBeNull()
  })
})
