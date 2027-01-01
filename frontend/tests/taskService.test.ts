import { beforeEach, describe, expect, it, vi } from 'vitest'

import type {
  ApprovalRequest,
  ProjectTaskInput,
  SessionDetail,
  SessionMeta,
  SessionStatus,
  TaskActions,
  TaskExecutionTrace,
  TaskViewRecord,
} from '../src/core/contracts/types'

const mocks = vi.hoisted(() => ({
  tasks: vi.fn(),
  task: vi.fn(),
  getSession: vi.fn(),
  sessionStatus: vi.fn(),
  approvals: vi.fn(),
  subagents: vi.fn(),
}))

vi.mock('../src/core/api/client', () => ({
  api: {
    tasks: mocks.tasks,
    task: mocks.task,
    getSession: mocks.getSession,
    sessionStatus: mocks.sessionStatus,
    approvals: mocks.approvals,
    subagents: mocks.subagents,
  },
  ApiError: class ApiError extends Error {
    status: number
    constructor(status: number, message: string) {
      super(message)
      this.status = status
    }
    code: string | null = null
  },
  errorText: (err: unknown) => (err instanceof Error ? err.message : String(err)),
}))

import {
  aggregateToView,
  checkSubmission,
  detailOutdated,
  loadTaskDetail,
  loadTaskOverview,
  loadTaskView,
  matchesSubmission,
  receiveDetail,
  receivePage,
  taskScopeKey,
  taskSummary,
  verifyTaskOperationReceipt,
  type TaskReads,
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
      usage: { input_tokens: 0, output_tokens: 0, cache_read_tokens: 0, cache_write_tokens: 0 },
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

  it('按加载窗口重扫，续页去重并保留部分失败和截断事实', async () => {
    const first = record({ revision: 3, status: 'active', run_state: 'running' })
    const other = record({ task_id: 'second', status: 'cancelled' })
    mocks.tasks.mockResolvedValueOnce(page([first], { next_cursor: '200', truncated: true }))
      .mockResolvedValueOnce(page([{ ...first, revision: 2 }, other, other], { errors: 1 }))
    const result = await loadTaskOverview([], { limit: 250 })
    expect(mocks.tasks).toHaveBeenNthCalledWith(1, { limit: 200 })
    expect(mocks.tasks).toHaveBeenNthCalledWith(2, { cursor: '200', limit: 50 })
    expect(result.tasks.map(task => task.taskId)).toEqual(['task_run', 'second'])
    expect(result.tasks[0].revision).toBe(3)
    expect(result.partial).toBe(true)
    expect(result.truncated).toBe(true)
  })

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

describe('正式任务回执', () => {
  const input: ProjectTaskInput = {
    task_id: 'task_run', session_id: 's_run', workspace_root: '/project', name: '前端联调',
    round_limit: 20, operation_mode: 'limited_edit',
    objective: '写文档', conditions: [{ kind: 'file_contains', path: 'out.md', value: ' 完成 ' }],
    deliverables: ['out.md'],
  }
  const brief = { objective: input.objective, acceptance: input.conditions, deliverables: input.deliverables, requirements: [], constraints: [] }
  const round_budget = { limit: 20, used: 0 }
  const reply = { operation_mode: input.operation_mode, id: input.task_id, name: input.name, source: 'user', links: { primary_session_id: 's_run', workspace: '/project' }, brief, round_budget }

  it('检查返回的来源、编号、主会话、项目、原文和比对文本空白', () => {
    expect(matchesSubmission(input, reply)).toBe(true)
    expect(matchesSubmission(input, { ...reply, round_budget: { limit: 21, used: 0 } })).toBe(false)
    expect(matchesSubmission(input, { ...reply, round_budget: { limit: 20, used: 1 } })).toBe(false)
    expect(matchesSubmission(input, { ...reply, operation_mode: 'read_only' })).toBe(false)
    expect(matchesSubmission(input, { ...reply, operation_mode: 'controlled_execution' })).toBe(false)
    expect(matchesSubmission(input, { ...reply, source: 'model' })).toBe(false)
    expect(matchesSubmission(input, { ...reply, id: 'other' })).toBe(false)
    expect(matchesSubmission(input, { ...reply, links: { ...reply.links, primary_session_id: 'second' } })).toBe(false)
    expect(matchesSubmission(input, { ...reply, links: { ...reply.links, workspace: '/elsewhere' } })).toBe(false)
    expect(matchesSubmission(input, { ...reply, brief: { ...brief, objective: '新目标' } })).toBe(false)
    expect(matchesSubmission(input, { ...reply, brief: { ...brief, acceptance: [{ ...input.conditions[0], value: '完成' }] } })).toBe(false)
  })

  it('异常只按原编号读，不接受会话兼容回退、错号、同号异项目', async () => {
    const saved = record({ operation_mode: input.operation_mode, cwd: '/project', brief, status: 'active', round_budget: { limit: 20, used: 1 } })
    for (const budget of [undefined, { limit: 20, used: -1 }, { limit: 2, used: 1 }]) {
      mocks.task.mockResolvedValueOnce({ ...saved, round_budget: budget })
      await expect(checkSubmission(input.task_id, input)).rejects.toThrow()
    }
    for (const patch of [{ operation_mode: undefined }, { operation_mode: 'read_only' }, { operation_mode: 'controlled_execution' }, { operation_mode: 'unsafe_future_mode' }, { source: 'legacy_goal' }, { task_id: 'other' }, { cwd: '/second' }, { brief: undefined }]) {
      mocks.task.mockResolvedValueOnce({ ...saved, ...patch })
      await expect(checkSubmission(input.task_id, input)).rejects.toThrow()
    }
    mocks.task.mockResolvedValueOnce(saved)
    expect(await checkSubmission(input.task_id, input)).toEqual(saved)
    mocks.task.mockResolvedValueOnce({ ...saved, operation_mode: 'unsafe_future_mode' })
    await expect(checkSubmission(input.task_id)).rejects.toThrow('未找到可核对的正式项目任务')
    expect(mocks.tasks).not.toHaveBeenCalled()
    expect(mocks.getSession).not.toHaveBeenCalled()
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
    expect(view.pendingApprovals).toBe(1)
  })

  it('兼容字段缺失不拒绝旧审批，但明确归属冲突、过期记录不得混入', async () => {
    mocks.task.mockResolvedValue(record())
    mocks.getSession.mockResolvedValue(detail(S_RUN))
    mocks.sessionStatus.mockResolvedValue(RUNNING)
    mocks.approvals.mockResolvedValue([APPROVAL, { ...APPROVAL, task_id: 'other' },
      { ...APPROVAL, output_session: 'other' }, { ...APPROVAL, timeout_at: '2020-01-01T00:00:00Z' }])
    expect((await loadTaskView('task_run')).approvals).toEqual([APPROVAL])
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

describe('主会话执行记录', () => {
  it('详情回读把同一取消信号传到任务读取，超时不返回旧记录', async () => {
    const controller = new AbortController()
    mocks.task.mockImplementationOnce((_id: string, signal: AbortSignal) => new Promise((_resolve, reject) => {
      signal.addEventListener('abort', () => reject(signal.reason), { once: true })
    }))
    const pending = loadTaskDetail('task_run', controller.signal)
    expect(mocks.task).toHaveBeenCalledExactlyOnceWith('task_run', controller.signal)
    controller.abort(new DOMException('核对超时', 'TimeoutError'))
    await expect(pending).rejects.toMatchObject({ name: 'TimeoutError' })
    expect(mocks.getSession).not.toHaveBeenCalled()
    expect(mocks.subagents).not.toHaveBeenCalled()
  })

  const trace: TaskExecutionTrace = {
    task_id: 'task_run', session_id: 's_run', truncated: false, turns: [{
      turn: 1, end_reason: 'completed', tools: [
        { step: 1, tool: 'write_file', call_seq: 4, result_seq: 7, outcome: 'success', change_id: 'chg_0123456789ab' },
        { step: 1, tool: 'read_file', call_seq: 5, result_seq: 6, outcome: 'failed', change_id: null },
      ],
    }],
  }

  it('只接收详情白名单，并行结果可倒序，同修订刷新不把调用同步到列表', async () => {
    const row = record({ status: 'active' })
    const extra = { ...trace, secret: 'private', turns: trace.turns.map(turn => ({ ...turn,
      tools: turn.tools.map(call => ({ ...call, arguments: 'private', message: 'private' })),
    })) }
    mocks.task.mockResolvedValueOnce({ ...row, execution_trace: extra })
    const bundle = await loadTaskDetail(row.task_id)
    expect(bundle.executionTrace).toEqual(trace)
    expect(JSON.stringify(bundle)).not.toContain('private')
    expect(mocks.task).toHaveBeenCalledTimes(1)
    expect(mocks.getSession).not.toHaveBeenCalled()
    expect(mocks.subagents).not.toHaveBeenCalled()
    expect(mocks.approvals).not.toHaveBeenCalled()
    const initial: TaskReads = { checks: new Map(), windowSize: 50 }
    const page = { tasks: [aggregateToView(row)], source: 'api' as const, truncated: false, partial: false, errors: 0, scanned: 1, nextCursor: null }
    const first = receiveDetail(receivePage(initial, page, 1, 50), bundle, 2, true)
    expect(first.snapshot?.executionTrace).toEqual(trace)
    expect(JSON.stringify(first.overview)).not.toContain('chg_')
    mocks.task.mockResolvedValueOnce({ ...row, rounds_started: 0, round_no: null, execution_trace: { ...trace, turns: [] } })
    const fresh = receiveDetail(first, await loadTaskDetail(row.task_id), 3, true)
    expect(fresh.snapshot?.executionTrace?.turns).toEqual([])
    mocks.task.mockResolvedValueOnce(row)
    expect(receiveDetail(fresh, await loadTaskDetail(row.task_id), 4, true).snapshot?.executionTrace).toBeUndefined()
  })

  it('同修订的后续轮次使旧详情失效；仅同轮新增结果、切离清理不依赖修订变化', async () => {
    const summary = (round_no: number) => record({ status: 'active', round_no, rounds_started: 1 })
    const old = { ...trace, turns: [{ ...trace.turns[0], turn: 3 }] }
    const next = { ...trace, turns: [{ ...trace.turns[0], turn: 5 }] }
    mocks.task.mockResolvedValueOnce({ ...summary(3), execution_trace: old })
    const bundle = await loadTaskDetail('task_run')
    expect(bundle.executionTrace).toEqual(old)
    const initial: TaskReads = { checks: new Map(), windowSize: 50 }
    const first = receiveDetail(initial, bundle, 1, true)
    const page = { tasks: [aggregateToView(summary(5))], source: 'api' as const, truncated: false, partial: false, errors: 0, scanned: 1, nextCursor: null }
    const scanned = receivePage(first, page, 3, 50)
    expect(scanned.overview?.tasks[0].projection?.round_no).toBe(5)
    expect(scanned.snapshot?.executionTrace).toBeUndefined()
    const outside = receivePage(scanned, { ...page, tasks: [] }, 4, 50)
    expect(outside.overview?.tasks).toEqual([])
    expect(outside.snapshot?.executionTrace).toBeUndefined()
    expect(detailOutdated(outside.snapshot!.view, taskSummary(outside, 'task_run'))).toBe(true)
    const delayed = receiveDetail(outside, bundle, 2, true)
    expect(delayed.checks.has('task_run')).toBe(true)
    expect(delayed.snapshot?.executionTrace).toBeUndefined()
    mocks.task.mockResolvedValueOnce({ ...summary(5), execution_trace: next })
    const recovered = receiveDetail(delayed, await loadTaskDetail('task_run'), 5, true)
    expect(recovered.checks.size).toBe(0)
    expect(recovered.snapshot?.executionTrace).toEqual(next)
    expect(recovered.overview?.tasks).toEqual([])
    expect(taskSummary(recovered, 'task_run')).toBeUndefined()
    const late = receiveDetail(scanned, bundle, 2, true)
    expect(late.checks.has('task_run')).toBe(true)
    expect(late.snapshot?.executionTrace).toBeUndefined()
    mocks.task.mockResolvedValueOnce({ ...summary(5), execution_trace: next })
    const latest = receiveDetail(late, await loadTaskDetail('task_run'), 4, true)
    expect(latest.snapshot?.executionTrace).toEqual(next)
    const more = { ...next, turns: [{ ...next.turns[0], tools: [...next.turns[0].tools,
      { step: 2, call_seq: 8, result_seq: 9, tool: 'shell', outcome: 'partial', change_id: null }] }] }
    mocks.task.mockResolvedValueOnce({ ...summary(5), execution_trace: more })
    const updated = receiveDetail(latest, await loadTaskDetail('task_run'), 5, true)
    expect(updated.snapshot?.executionTrace).toEqual(more)
    mocks.task.mockResolvedValueOnce(summary(5))
    expect(receiveDetail(updated, await loadTaskDetail('task_run'), 6, false).snapshot?.executionTrace).toBeUndefined()
  })

  it('错号、越界、未知类型、重复位置或伪造变更整块丢弃，不影响正式任务摘要', async () => {
    const row = trace.turns[0]
    const call = row.tools[0]
    const bad = [
      { task_id: 'other' }, { session_id: 'other' }, { turns: null }, { turns: [null] },
      { turns: [] }, { turns: [{ ...row, turn: 2 }] }, { truncated: true },
      { turns: [{ ...row, tools: Array.from({ length: 11 }, (_, n) => ({ ...call, call_seq: n * 2, result_seq: n * 2 + 1 })) }] },
      { turns: Array(11).fill(row) }, { turns: [{ ...row, end_reason: 'private' }] },
      { turns: [{ ...row, tools: [...row.tools, call] }] },
      ...[{ tool: 'toString' }, { step: true }, { result_seq: 3 }, { result_seq: null }, { outcome: 'error' },
        { change_id: '../private' }, { tool: 'shell' }, { outcome: 'failed' }]
        .map(fields => ({ turns: [{ ...row, tools: [{ ...call, ...fields }] }] })),
    ]
    for (const fields of bad) {
      mocks.task.mockResolvedValueOnce({ ...record({ status: 'active' }), execution_trace: { ...trace, ...fields } })
      const bundle = await loadTaskDetail('task_run')
      expect(bundle.executionTrace).toBeUndefined()
      expect(bundle.view.taskId).toBe('task_run')
    }
    mocks.task.mockResolvedValueOnce(record({ source: 'legacy_goal', primary_session_id: null, session_id: '', execution_trace: trace }))
    expect((await loadTaskDetail('task_run')).executionTrace).toBeUndefined()
  })
})

describe('aggregateToView', () => {
  it('错号拒绝在前，不读取其他任务的会话、审批或子代理', async () => {
    mocks.task.mockResolvedValue(record({ task_id: 'wrong', pending_approvals: 1 }))
    await expect(loadTaskDetail('task_run')).rejects.toMatchObject({ status: 409, message: '返回的任务与所选任务不一致，请重新打开。' })
    expect(mocks.getSession).not.toHaveBeenCalled()
    expect(mocks.sessionStatus).not.toHaveBeenCalled()
    expect(mocks.subagents).not.toHaveBeenCalled()
    expect(mocks.approvals).not.toHaveBeenCalled()
  })

  it('摘要和单读乱序均不能恢复旧的确认按钮或解锁拒绝', () => {
    const stale = aggregateToView(record({ revision: 7, status: 'completed', verification: 'unverified', actions: actions({ confirm: true }) }))
    const fresh = aggregateToView(record({ revision: 8, status: 'completed', verification: 'verified' }))
    const initial: TaskReads = { checks: new Map([['task_run', '不可用']]), windowSize: 50 }
    const page = { tasks: [fresh], source: 'api' as const, truncated: false, partial: false, errors: 0, scanned: 1, nextCursor: null }
    const fromList = receivePage(initial, page, 2, 50)
    expect(fromList.checks.get('task_run')).toBe('不可用')
    const delayed = receiveDetail(fromList, { view: stale, subagents: [] }, 1, true)
    expect(delayed.checks.has('task_run')).toBe(true)
    expect(delayed.snapshot).toBeUndefined()
    const fromDetail = receiveDetail(initial, { view: fresh, subagents: [] }, 2, true)
    const olderPage = receivePage(fromDetail, { ...page, tasks: [stale] }, 1, 50)
    expect(olderPage.overview?.tasks[0].canConfirm).toBe(false)
    expect(olderPage.overview?.tasks[0].revision).toBe(8)
    expect(olderPage.checks.size).toBe(0)
  })

  it('旧 Goal 换代使用读取顺序，不用前目标高修订压制新目标；等价轮询不阻塞慢单读', () => {
    const initial: TaskReads = { checks: new Map(), windowSize: 50 }
    const old = aggregateToView(record({ source: 'legacy_goal', goal_id: 'a', revision: 7 }))
    const fresh = aggregateToView(record({ source: 'legacy_goal', goal_id: 'b', revision: 1 }))
    const page = { tasks: [fresh], source: 'api' as const, truncated: false, partial: false, errors: 0, scanned: 1, nextCursor: null }
    const first = receiveDetail(initial, { view: old, subagents: [] }, 1, true)
    const replaced = receivePage(first, page, 3, 50)
    expect(replaced.overview?.tasks[0].goal?.id).toBe('b')
    expect(taskScopeKey(old)).not.toBe(taskScopeKey(fresh))
    const late = receiveDetail(replaced, { view: old, subagents: [] }, 2, true)
    expect(late.checks.has('task_run')).toBe(true)
    const polled = receivePage(receivePage(late, page, 5, 50), page, 6, 50)
    const slow = receiveDetail(polled, { view: fresh, subagents: [] }, 4, true)
    expect(slow.checks.has('task_run')).toBe(false)
    expect(slow.snapshot?.view.goal?.id).toBe('b')
  })

  it('旧会话补齐运行和审批后跨两轮等价摘要仍能显示；真正撤回能力则锁写', () => {
    const initial: TaskReads = { checks: new Map(), windowSize: 50 }
    const raw = record({ actions: actions({ pause: true, cancel_turn: true }) })
    const { cancel_turn, ...rest } = raw.actions
    const reordered = record({ actions: { cancel_turn, ...rest } })
    const hydrated = aggregateToView(raw, S_RUN, RUNNING, [APPROVAL])
    const page = { tasks: [aggregateToView(reordered)], source: 'api' as const, truncated: false, partial: false, errors: 0, scanned: 1, nextCursor: null }
    const polled = receivePage(receivePage(initial, page, 2, 50), page, 3, 50)
    const slow = receiveDetail(polled, { view: hydrated, subagents: [] }, 1, true)
    expect(slow.snapshot?.view.pendingApprovals).toBe(1)
    expect(slow.overview?.tasks[0].status).toBe('waiting_approval')
    expect(slow.checks.size).toBe(0)
    const again = receivePage(slow, page, 4, 50)
    expect(again.overview?.tasks[0].running).toBe(true)
    const revoked = receivePage(again, { ...page, tasks: [aggregateToView(record())] }, 6, 50)
    expect(revoked.overview?.tasks[0].canPause).toBe(false)
    expect(receiveDetail(revoked, { view: hydrated, subagents: [] }, 5, true).checks.has('task_run')).toBe(true)
  })

  it('正式任务只读取归属本任务和主会话的审批，不采用会话 Goal 与运行信号', async () => {
    mocks.task.mockResolvedValue(record({ status: 'active', run_state: 'wait_approval', pending_approvals: 1 }))
    const valid = { ...APPROVAL, task_id: 'task_run', session_id: 's_run' }
    mocks.approvals.mockResolvedValue([valid, { ...valid, task_id: 'other' }, APPROVAL,
      { ...valid, output_session: 'other' }, { ...valid, timeout_at: '2020-01-01T00:00:00Z' }])
    const { view, subagents } = await loadTaskDetail('task_run')
    expect(view.approvals).toEqual([valid])
    expect(view.goal).toBeNull()
    expect(view.status).toBe('waiting_approval')
    expect(view.running).toBe(false)
    expect(subagents).toEqual([])
    expect(mocks.getSession).not.toHaveBeenCalled()
    expect(mocks.sessionStatus).not.toHaveBeenCalled()
  })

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


describe('T09B 持久操作上限独立映射与回执', () => {
  it.each([
    ['read_only', 'limited_edit'], ['controlled_execution', 'read_only'], ['limited_edit', undefined],
  ] as const)('同修订模式从%s变成%s时，迟到详情和旧摘要都不能复原旧模式', (before, after) => {
    const old = aggregateToView(record({ operation_mode: before, revision: 7 }))
    const fresh = aggregateToView(record({ operation_mode: after, revision: 7 }))
    const initial: TaskReads = { checks: new Map(), windowSize: 50 }
    const page = { tasks: [fresh], source: 'api' as const, truncated: false, partial: false, errors: 0, scanned: 1, nextCursor: null }
    const first = receiveDetail(initial, { view: old, subagents: [] }, 1, true)
    const replaced = receivePage(first, page, 3, 50)
    expect(taskSummary(replaced, 'task_run')?.operationMode).toBe(after)
    expect(detailOutdated(replaced.snapshot!.view, taskSummary(replaced, 'task_run'))).toBe(true)
    const late = receiveDetail(replaced, { view: old, subagents: [] }, 2, true)
    expect(late.checks.has('task_run')).toBe(true)
    expect(taskSummary(late, 'task_run')?.operationMode).toBe(after)
    const checked = receiveDetail(late, { view: fresh, subagents: [] }, 4, true)
    expect(checked.checks.has('task_run')).toBe(false)
    expect(checked.snapshot?.view.operationMode).toBe(after)
    const olderPage = receivePage(checked, { ...page, tasks: [old] }, 2, 50)
    expect(taskSummary(olderPage, 'task_run')?.operationMode).toBe(after)
    expect(olderPage.snapshot?.view.operationMode).toBe(after)
  })

  it.each(['read_only', 'limited_edit', 'controlled_execution'] as const)('同号同档回执保持可用：%s', mode => {
    const view = aggregateToView(record({ operation_mode: mode }))
    expect(() => verifyTaskOperationReceipt(view, { id: view.taskId, operation_mode: mode })).not.toThrow()
  })

  it('缺模式旧视图保持原状态控制兼容，不冒充回执身份或模式已核对', () => {
    const view = aggregateToView(record({ operation_mode: undefined }))
    expect(view.operationMode).toBeUndefined()
    for (const receipt of [undefined, null, {}, { id: 'wrong', operation_mode: 'controlled_execution' }]) {
      expect(() => verifyTaskOperationReceipt(view, receipt)).not.toThrow()
    }
  })

  it.each(['read_only', 'limited_edit', 'controlled_execution'] as const)('未知业务态不丢弃已识别的正式任务模式：%s', mode => {
    const view = aggregateToView(record({ status: 'unknown', operation_mode: mode, actions: actions() }))
    expect(view.operationMode).toBe(mode)
    expect(view.taskStatus).toBe('unknown')
    expect(view.canResume).toBe(false)
    expect(view.canPause).toBe(false)
    expect(view.canCancel).toBe(false)
    expect(view.canAmend).toBe(false)
    expect(view.canVerify).toBe(false)
  })

  it('不从旧Goal投影借用正式任务的操作上限', () => {
    expect(aggregateToView(record({ source: 'legacy_goal', operation_mode: 'controlled_execution' })).operationMode).toBeUndefined()
  })

  it.each([
    null, {}, { id: 'elsewhere', operation_mode: 'limited_edit' },
    { id: 'task_run' }, { id: 'task_run', operation_mode: 'read_only' },
    { id: 'task_run', operation_mode: 'controlled_execution' }, { id: 'task_run', operation_mode: '__proto__' },
  ])('缺失、错号、缩权、扩权或非法模式的回执都不假称一致：%j', receipt => {
    const view = aggregateToView(record({ operation_mode: 'limited_edit' }))
    expect(() => verifyTaskOperationReceipt(view, receipt)).toThrow('原任务编号或操作上限不符')
  })
})
