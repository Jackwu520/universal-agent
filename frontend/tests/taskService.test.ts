import { beforeEach, describe, expect, it, vi } from 'vitest'

import type {
  ApprovalRequest,
  Goal,
  SessionDetail,
  SessionMeta,
  SessionStatus,
} from '../src/core/contracts/types'

const mocks = vi.hoisted(() => ({
  getSession: vi.fn(),
  sessionStatus: vi.fn(),
  approvals: vi.fn(),
}))

vi.mock('../src/core/api/client', () => ({
  api: {
    getSession: mocks.getSession,
    sessionStatus: mocks.sessionStatus,
    approvals: mocks.approvals,
  },
  ApiError: class ApiError extends Error {
    status = 0
    code: string | null = null
  },
  errorText: (err: unknown) => (err instanceof Error ? err.message : String(err)),
}))

import { loadTaskOverview, loadTaskView } from '../src/features/tasks/taskService'

function meta(id: string, created: string, title = '会话'): SessionMeta {
  return {
    session_id: id,
    title,
    created,
    cwd: null,
    parent_session: null,
    format_version: 1,
  }
}

function goal(overrides: Partial<Goal> = {}): Goal {
  return {
    id: 'g_1',
    objective: '整理前端联调清单',
    phase: 'active',
    revision: 2,
    rounds_started: 1,
    max_rounds: 2,
    blocker: null,
    created_at: '2026-12-17T12:00:00.000Z',
    updated_at: '2026-12-17T12:05:00.000Z',
    ...overrides,
  }
}

function detail(sessionMeta: SessionMeta, extra: Partial<SessionDetail> = {}): SessionDetail {
  return {
    meta: sessionMeta,
    events: [],
    metrics: {
      turns_started: 0,
      turns_completed: 0,
      turns_aborted: 0,
      turns_failed: 0,
      steps: 0,
      assistant_messages: 0,
      tool_calls: 0,
      tool_errors: 0,
      approvals_asked: 0,
      approvals_denied: 0,
      retries: 0,
      usage: { input_tokens: 0, output_tokens: 0 },
    },
    todos: [],
    goal: null,
    task: { status: 'no_goal', drivable: false, reason: null, completion_verified: null },
    ...extra,
  }
}

const IDLE: SessionStatus = { resident: true, status: 'idle', pending_next_turn: 0, pending_next_step: 0 }
const RUNNING: SessionStatus = { resident: true, status: 'running', pending_next_turn: 0, pending_next_step: 0 }
const APPROVAL: ApprovalRequest = {
  tool_call_id: 'call_1',
  tool: 'shell',
  danger: 'exec',
  reason: 'mode=ask',
  arguments: { command: 'ls' },
}

const S_NEW = meta('s_new', '2026-12-17T12:00:00.000Z', '前端联调')
const S_MID = meta('s_mid', '2026-12-16T12:00:00.000Z', '核验样本')
const S_OLD = meta('s_old', '2026-12-01T12:00:00.000Z', '普通对话')

beforeEach(() => {
  mocks.getSession.mockReset()
  mocks.sessionStatus.mockReset()
  mocks.approvals.mockReset()
})

describe('loadTaskOverview', () => {
  beforeEach(() => {
    mocks.getSession.mockImplementation(async (id: string) => {
      if (id === 's_new') {
        return detail(S_NEW, {
          goal: goal(),
          task: { status: 'needs_repair', drivable: true, reason: null, completion_verified: null },
        })
      }
      if (id === 's_mid') {
        return detail(S_MID, {
          goal: goal({
            id: 'g_2',
            phase: 'complete',
            verification: {
              state: 'unverified',
              reason: '目标没有可信、可自动判断的验收条件，等待人工确认',
              checked_at: '2026-12-16T12:30:00.000Z',
              evidence: [],
              source: 'program',
            },
          }),
          task: {
            status: 'unverified',
            drivable: false,
            reason: '目标没有可信、可自动判断的验收条件，等待人工确认',
            completion_verified: null,
          },
        })
      }
      return detail(S_OLD)
    })
    mocks.sessionStatus.mockImplementation(async (id: string) =>
      id === 's_new' ? RUNNING : IDLE,
    )
    mocks.approvals.mockResolvedValue([APPROVAL])
  })

  it('只保留候选任务并映射真实状态：运行中待审批 / 待核验，普通会话被过滤', async () => {
    const overview = await loadTaskOverview([S_OLD, S_NEW, S_MID])
    expect(overview.scanned).toBe(3)
    expect(overview.errors).toBe(0)
    expect(overview.partial).toBe(false)
    expect(overview.tasks.map((task) => task.sessionId)).toEqual(['s_new', 's_mid'])

    const running = overview.tasks[0]
    expect(running.status).toBe('waiting_approval')
    expect(running.label).toBe('等待审批')
    expect(running.canStop).toBe(true)
    expect(running.approvals).toHaveLength(1)
    expect(running.canConfirm).toBe(false)

    const unverified = overview.tasks[1]
    expect(unverified.status).toBe('unverified')
    expect(unverified.label).toBe('待核验')
    expect(unverified.canStop).toBe(false)
    expect(unverified.canConfirm).toBe(true)

    // 普通会话不查 status / approvals
    expect(mocks.sessionStatus).not.toHaveBeenCalledWith('s_old', expect.anything())
  })

  it('空闲的候选会话不查审批列表', async () => {
    mocks.sessionStatus.mockResolvedValue(IDLE)
    await loadTaskOverview([S_NEW])
    expect(mocks.approvals).not.toHaveBeenCalled()
  })

  it('单个会话读取失败时其余任务仍展示，并标记 partial', async () => {
    mocks.getSession.mockImplementation(async (id: string) => {
      if (id === 's_new') throw new Error('读取超时')
      if (id === 's_mid') {
        return detail(S_MID, {
          goal: goal({ id: 'g_2', phase: 'complete' }),
          task: { status: 'unverified', drivable: false, reason: null, completion_verified: null },
        })
      }
      return detail(S_OLD)
    })
    const overview = await loadTaskOverview([S_MID, S_NEW])
    expect(overview.errors).toBe(1)
    expect(overview.partial).toBe(true)
    expect(overview.tasks.map((task) => task.sessionId)).toEqual(['s_mid'])
  })

  it('limit 只扫描最近的 N 个会话（按创建时间倒序）', async () => {
    const sessions = [S_OLD, S_NEW, S_MID]
    const overview = await loadTaskOverview(sessions, { limit: 2 })
    expect(overview.scanned).toBe(2)
    const requested = mocks.getSession.mock.calls.map((call) => call[0] as string)
    expect(requested).toEqual(['s_new', 's_mid'])
  })

  it('status 查询失败不让整条任务丢失（退化为按投影判断）', async () => {
    mocks.sessionStatus.mockRejectedValue(new Error('status 挂了'))
    const overview = await loadTaskOverview([S_NEW])
    expect(overview.tasks).toHaveLength(1)
    expect(overview.tasks[0].status).toBe('interrupted')
    expect(overview.tasks[0].canStop).toBe(false)
  })
})

describe('loadTaskView', () => {
  it('读取单个会话并补全运行状态与待审批项', async () => {
    mocks.getSession.mockResolvedValue(
      detail(S_NEW, {
        goal: goal(),
        todos: [{ content: '列清单', status: 'in_progress' }],
        task: { status: 'active', drivable: true, reason: null, completion_verified: null },
      }),
    )
    mocks.sessionStatus.mockResolvedValue(RUNNING)
    mocks.approvals.mockResolvedValue([])
    const view = await loadTaskView('s_new')
    expect(view.status).toBe('running')
    expect(view.todos).toHaveLength(1)
    expect(view.canStop).toBe(true)
    expect(view.meta.session_id).toBe('s_new')
  })
})
