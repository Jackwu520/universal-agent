import { beforeEach, describe, expect, it, vi } from 'vitest'

import type {
  ApprovalRequest,
  SessionDetail,
  SessionMeta,
  SessionStatus,
  TaskActions,
  TaskViewRecord,
} from '../src/core/contracts/types'

const mocks = vi.hoisted(() => ({
  tasks: vi.fn(),
  task: vi.fn(),
  getSession: vi.fn(),
  sessionStatus: vi.fn(),
  approvals: vi.fn(),
}))

vi.mock('../src/core/api/client', () => ({
  api: {
    tasks: mocks.tasks,
    task: mocks.task,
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

import {
  aggregateToView,
  loadTaskOverview,
  loadTaskView,
} from '../src/features/tasks/taskService'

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

function actions(overrides: Partial<TaskActions> = {}): TaskActions {
  return {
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
    ...overrides,
  }
}

/** `/task-views` 的一条任务中心记录：身份与四态来自后端，前端只做映射。 */
function record(overrides: Partial<TaskViewRecord> = {}): TaskViewRecord {
  return {
    task_id: 'task_run',
    source: 'unified',
    primary_session_id: 's_run',
    session_ids: ['s_run'],
    session_id: 's_run',
    title: '前端联调',
    name: '前端联调',
    description: '',
    cwd: null,
    parent_session: null,
    created_at: '2026-12-17T12:00:00.000Z',
    updated_at: '2026-12-17T12:05:00.000Z',
    goal_id: 'g_run',
    objective: '整理前端联调清单',
    phase: 'active',
    task_status: 'active',
    drivable: true,
    reason: null,
    round_no: 1,
    max_rounds: 2,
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
    actions: actions(),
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

const IDLE: SessionStatus = {
  resident: true,
  status: 'idle',
  pending_next_turn: 0,
  pending_next_step: 0,
}
const RUNNING: SessionStatus = {
  resident: true,
  status: 'running',
  pending_next_turn: 0,
  pending_next_step: 0,
}
const APPROVAL: ApprovalRequest = {
  tool_call_id: 'call_1',
  tool: 'shell',
  danger: 'exec',
  reason: 'mode=ask',
  arguments: { command: 'ls' },
}
const S_RUN = meta('s_run', '2026-12-17T12:00:00.000Z', '前端联调')
const S_DONE = meta('s_done', '2026-12-16T12:00:00.000Z', '核验样本')

beforeEach(() => {
  for (const mock of Object.values(mocks)) mock.mockReset()
})

describe('loadTaskOverview（唯一事实来源是后端 /task-views）', () => {
  function page(items: TaskViewRecord[], extra: Record<string, unknown> = {}) {
    return {
      items,
      total: items.length,
      scanned: 2,
      truncated: false,
      errors: 0,
      next_cursor: null,
      ...extra,
    }
  }

  it('直接映射后端聚合：运行中待审批 / 待核验，按关注度排序且不再自己扫描会话', async () => {
    const first = record({
      task_id: 'task_run',
      status: 'active',
      run_state: 'wait_approval',
      pending_approvals: 2,
      running: true,
      actions: actions({ pause: true, cancel: true }),
    })
    const second = record({
      task_id: 'task_done',
      source: 'legacy_goal',
      primary_session_id: 's_done',
      session_ids: ['s_done'],
      session_id: 's_done',
      title: '核验样本',
      name: '核验样本',
      goal_id: 'g_done',
      objective: '核对 README 存在',
      phase: 'complete',
      task_status: 'unverified',
      drivable: false,
      revision: 5,
      verification_state: 'unverified',
      verification_source: 'program',
      verification_reason: '目标没有可信、可自动判断的验收条件，等待人工确认',
      status: 'unknown',
      verification: 'unverified',
      actions: actions({ clear: true, confirm: true, reverify: true }),
    })
    mocks.tasks.mockResolvedValue(page([first, second]))

    const overview = await loadTaskOverview([S_DONE, S_RUN], { limit: 24 })
    expect(mocks.tasks).toHaveBeenCalledWith({ limit: 50 })
    expect(mocks.getSession).not.toHaveBeenCalled()
    expect(mocks.sessionStatus).not.toHaveBeenCalled()
    expect(overview.source).toBe('api')
    expect(overview.scanned).toBe(2)
    expect(overview.errors).toBe(0)
    expect(overview.partial).toBe(false)
    // 有待审批/待核验的关注度优先于普通项。
    expect(overview.tasks.map((task) => task.taskId)).toEqual(['task_run', 'task_done'])

    const running = overview.tasks[0]
    expect(running.taskId).toBe('task_run')
    expect(running.sessionId).toBe('s_run')
    expect(running.status).toBe('waiting_approval')
    expect(running.label).toBe('等待审批')
    expect(running.pendingApprovals).toBe(2)
    expect(running.canStop).toBe(true)
    expect(running.canPause).toBe(true)

    const unverified = overview.tasks[1]
    expect(unverified.status).toBe('unverified')
    expect(unverified.label).toBe('待核验')
    expect(unverified.source).toBe('legacy_goal')
    expect(unverified.canStop).toBe(false)
    expect(unverified.canConfirm).toBe(true)
  })

  it('后端 limit 下限经前端提升到 50，返回分页字段原样透传', async () => {
    mocks.tasks.mockResolvedValue(
      page([record({ task_id: 'task_1' })], {
        scanned: 9,
        truncated: true,
        next_cursor: '50',
      }),
    )
    const overview = await loadTaskOverview([], { limit: 2 })
    expect(mocks.tasks).toHaveBeenCalledWith({ limit: 50 })
    expect(overview.scanned).toBe(9)
    expect(overview.truncated).toBe(true)
    expect(overview.nextCursor).toBe('50')
    expect(overview.tasks).toHaveLength(1)
  })

  it('后端报告读取错误时标记 partial，已返回的任务仍保留', async () => {
    mocks.tasks.mockResolvedValue(
      page([record({ task_id: 'task_1' })], { errors: 1 }),
    )
    const overview = await loadTaskOverview([])
    expect(overview.errors).toBe(1)
    expect(overview.partial).toBe(true)
    expect(overview.tasks).toHaveLength(1)
  })

  it('请求期间被中止时抛 AbortError，不返回半截结果', async () => {
    const controller = new AbortController()
    mocks.tasks.mockImplementation(async () => {
      controller.abort()
      return page([record()])
    })
    await expect(
      loadTaskOverview([], { signal: controller.signal }),
    ).rejects.toMatchObject({ name: 'AbortError' })
  })
})

describe('loadTaskView', () => {
  it('读取聚合记录并补全会话详情、运行状态与待审批项', async () => {
    mocks.task.mockResolvedValue(record({ task_id: 'task_run' }))
    mocks.getSession.mockResolvedValue(
      detail(S_RUN, {
        todos: [{ content: '列清单', status: 'in_progress' }],
      }),
    )
    mocks.sessionStatus.mockResolvedValue(RUNNING)
    mocks.approvals.mockResolvedValue([])

    const view = await loadTaskView('task_run')
    expect(mocks.task).toHaveBeenCalledWith('task_run')
    expect(mocks.getSession).toHaveBeenCalledWith('s_run', undefined)
    expect(view.taskId).toBe('task_run')
    expect(view.status).toBe('running')
    expect(view.todos).toHaveLength(1)
    expect(view.canStop).toBe(true)
    expect(view.meta.session_id).toBe('s_run')
    expect(view.goal?.objective).toBe('整理前端联调清单')
  })

  it('空闲会话不查审批列表；运行中的会话才拉待审批项', async () => {
    mocks.task.mockResolvedValue(record())
    mocks.getSession.mockResolvedValue(detail(S_RUN))
    mocks.sessionStatus.mockResolvedValue(IDLE)
    await loadTaskView('task_run')
    expect(mocks.approvals).not.toHaveBeenCalled()

    mocks.sessionStatus.mockResolvedValue(RUNNING)
    mocks.approvals.mockResolvedValue([APPROVAL])
    const view = await loadTaskView('task_run')
    expect(mocks.approvals).toHaveBeenCalledWith('s_run')
    expect(view.approvals).toHaveLength(1)
    expect(view.status).toBe('waiting_approval')
  })

  it('会话详情读取失败时仍返回聚合视图（todos 退化为空）', async () => {
    mocks.task.mockResolvedValue(record({ pending_approvals: 3 }))
    mocks.getSession.mockRejectedValue(new Error('会话文件损坏'))
    mocks.sessionStatus.mockResolvedValue(IDLE)

    const view = await loadTaskView('task_run')
    expect(view.taskId).toBe('task_run')
    expect(view.todos).toEqual([])
    expect(view.pendingApprovals).toBe(3)
    expect(view.goal?.objective).toBe('整理前端联调清单')
  })

  it('聚合记录没有主会话时不读取会话详情与状态', async () => {
    mocks.task.mockResolvedValue(
      record({
        task_id: 'task_solo',
        primary_session_id: null,
        session_id: '',
        session_ids: [],
        title: null,
        name: '',
        objective: null,
        goal_id: null,
        phase: null,
        task_status: 'unknown',
        drivable: false,
        status: 'pending',
        run_state: 'idle',
      }),
    )
    const view = await loadTaskView('task_solo')
    expect(mocks.getSession).not.toHaveBeenCalled()
    expect(mocks.sessionStatus).not.toHaveBeenCalled()
    expect(view.taskId).toBe('task_solo')
  })

  it('recovery 从聚合记录透传，recovery 缺失时回落到会话详情', async () => {
    const recovery = {
      pending_turn: 2,
      needs_repair: true,
      notes: [{ code: 'tool_outcome_unknown', tool: 'shell', arguments: { command: 'ls' } }],
      tool_outcome_unknown: 1,
      tool_not_started: 0,
      can_resume: true,
      can_reverify: false,
      message: '上一轮中断，有 1 个工具调用结果未知（不会自动重放）',
    }
    mocks.task.mockResolvedValue(record({ recovery }))
    mocks.getSession.mockResolvedValue(detail(S_RUN))
    mocks.sessionStatus.mockResolvedValue(IDLE)
    const view = await loadTaskView('task_run')
    expect(view.recovery?.needs_repair).toBe(true)
    expect(view.recovery?.tool_outcome_unknown).toBe(1)
  })
})

describe('aggregateToView', () => {
  it('映射任务书 brief / 待确认提案 / 要求版本，不变更后端裁决的四态', () => {
    const proposal = {
      proposal_hash: 'hash-1',
      base_version: 2,
      patch: { requirements: ['补充约束'] },
      reason: '用户调整要求',
      source_event_seq: 7,
      needs_confirm: true,
      at: '2026-12-17T12:10:00.000Z',
    }
    const view = aggregateToView(
      record({
        task_id: 'task_brief',
        status: 'completed',
        verification: 'unverified',
        verification_state: 'unverified',
        verification_reason: '等待人工确认',
        phase: 'complete',
        task_status: 'unverified',
        requirements_version: 3,
        revision: 4,
        brief: {
          objective: '整理前端联调清单',
          requirements: ['列清单'],
          constraints: [],
          deliverables: [],
          acceptance: [{ kind: 'file_exists', path: 'README.md', value: null }],
        },
        brief_change_proposal: proposal,
        actions: actions({ verify: true, amend: true }),
      }),
    )
    expect(view.taskId).toBe('task_brief')
    expect(view.taskStatus).toBe('completed')
    expect(view.verificationState).toBe('unverified')
    expect(view.requirementsVersion).toBe(3)
    expect(view.revision).toBe(4)
    expect(view.brief?.acceptance[0].kind).toBe('file_exists')
    expect(view.briefChangeProposal?.proposal_hash).toBe('hash-1')
    expect(view.canVerify).toBe(true)
    expect(view.canAmend).toBe(true)
    expect(view.status).toBe('unverified')
  })

  it('legacy_goal 投影保持只读语义：不开放 unified 专属动作', () => {
    const view = aggregateToView(
      record({
        task_id: 'goal:s_done',
        source: 'legacy_goal',
        primary_session_id: 's_done',
        session_ids: ['s_done'],
        session_id: 's_done',
        phase: 'complete',
        task_status: 'unverified',
        completion_verified: null,
        status: 'unknown',
        verification: 'unverified',
        actions: actions({ clear: true, confirm: true, reverify: true }),
      }),
    )
    expect(view.source).toBe('legacy_goal')
    expect(view.canConfirm).toBe(true)
    expect(view.canVerify).toBe(false)
    expect(view.canAmend).toBe(false)
    expect(view.canArchive).toBe(false)
    expect(view.canCancel).toBe(false)
  })
})
