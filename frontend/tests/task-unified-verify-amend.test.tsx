import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import type { ProjectTaskInput, SessionMeta, TaskActions, TaskViewRecord } from '../src/core/contracts/types'

const apiMocks = vi.hoisted(() => ({
  createTask: vi.fn(),
  taskPolicy: vi.fn(),
  getSession: vi.fn(),
  sessionStatus: vi.fn(),
  approvals: vi.fn(),
  tasks: vi.fn(),
  task: vi.fn(),
  taskHistory: vi.fn(),
  taskControl: vi.fn(),
  extendTaskBudget: vi.fn(),
  taskVerify: vi.fn(),
  taskReverify: vi.fn(),
  taskAmend: vi.fn(),
  taskBriefChangeConfirm: vi.fn(),
  taskBriefChangeReject: vi.fn(),
  subagents: vi.fn(),
}))

vi.mock('../src/core/api/client', () => {
  class ApiError extends Error {
    readonly status: number
    readonly detail: unknown
    readonly code: string | null
    constructor(status: number, message: string, detail?: unknown) {
      super(message)
      this.name = 'ApiError'
      this.status = status
      this.detail = detail ?? null
      this.code =
        detail && typeof detail === 'object' && 'code' in detail
          ? String((detail as { code?: unknown }).code)
          : null
    }
  }
  return {
    api: apiMocks,
    ApiError,
    errorText: (err: unknown) => (err instanceof Error ? err.message : String(err)),
  }
})

import { ApiError } from '../src/core/api/client'
import { TaskCenter } from '../src/features/tasks/TaskCenter'

const ACTIONS: TaskActions = {
  pause: false,
  resume: false,
  clear: false,
  cancel_turn: false,
  cancel_driver: false,
  confirm: true,
  reverify: true,
  cancel: true,
  archive: false,
  amend: true,
  verify: true,
}

function unifiedRecord(overrides: Partial<TaskViewRecord> = {}): TaskViewRecord {
  return {
    task_id: 'u1',
    source: 'unified',
    primary_session_id: 's1',
    session_ids: ['s1'],
    session_id: 's1',
    title: '统一任务样本',
    name: '统一任务样本',
    description: '',
    cwd: null,
    parent_session: null,
    created_at: '2026-12-17T12:00:00.000Z',
    updated_at: '2026-12-17T12:05:00.000Z',
    goal_id: 'g1',
    objective: '整理交付',
    phase: 'complete',
    task_status: 'active',
    drivable: true,
    reason: null,
    round_no: 1,
    max_rounds: 3,
    rounds_started: 1,
    revision: 7,
    blocker: null,
    completion_verified: false,
    verification_state: 'unverified',
    verification_source: 'program',
    verification_reason: '验收条件未满足：missing.md 不存在',
    pending_approvals: 0,
    running: false,
    driver_inflight: false,
    open_turn: null,
    status: 'active',
    verification: 'unverified',
    run_state: 'wait_verify',
    notify_state: 'none',
    requirements_version: 2,
    actions: ACTIONS,
    brief: {
      objective: '整理交付',
      requirements: ['原要求一', '原要求二'],
      constraints: [],
      deliverables: [],
      acceptance: [],
    },
    ...overrides,
  }
}

function renderCenter(initialTaskId?: string) {
  return render(
    <TaskCenter
      initialTaskId={initialTaskId}
      sessions={[]}
      currentId="s1"
      onOpenSession={() => undefined}
      onChanged={() => undefined}
      refreshToken={0}
    />,
  )
}

beforeEach(() => {
  vi.clearAllMocks()
  apiMocks.taskHistory.mockReset()
  const record = unifiedRecord()
  apiMocks.tasks.mockResolvedValue({
    items: [record],
    total: 1,
    scanned: 1,
    truncated: false,
    errors: 0,
    next_cursor: null,
  })
  apiMocks.task.mockResolvedValue(record)
  apiMocks.getSession.mockRejectedValue(new Error('no session detail'))
  apiMocks.sessionStatus.mockResolvedValue({
    resident: false,
    status: 'idle',
    pending_next_turn: 0,
    pending_next_step: 0,
  })
  apiMocks.approvals.mockResolvedValue([])
  apiMocks.subagents.mockResolvedValue({ parent_session_id: 's1', count: 0, items: [] })
  apiMocks.taskControl.mockResolvedValue({ task: {} })
  apiMocks.taskVerify.mockResolvedValue({ task: {} })
  apiMocks.taskReverify.mockResolvedValue({
    task: { verification: { verified: false, reason: '验收条件未满足：missing.md 不存在' } },
  })
  apiMocks.taskAmend.mockResolvedValue({ task: {} })
})

describe('项目任务创建', () => {
  const session: SessionMeta = {
    session_id: 'project-session', title: '报告', kind: 'chat',
    created: '2026-12-30', cwd: '/project', parent_session: null, format_version: 1,
  }
  const policy = { available: true, project_task_binding: true, project_round_budget: true, project_operation_modes: true, effective_permission_mode: 'ask',
    background_execution_policy: 'confirm-required', background_max_steps: 17, full_auto_no_ask: false }
  const key = 'ua.pending-project-task:local'
  const center = (sessions: SessionMeta[] = [session], initialTaskId?: string) => <TaskCenter sessions={sessions} currentId={session.session_id}
    initialTaskId={initialTaskId} focusVisit={initialTaskId ? 1 : 0} onOpenSession={vi.fn()} onChanged={vi.fn()} refreshToken={0} />
  const brief = (input: ProjectTaskInput) => ({ objective: input.objective, acceptance: input.conditions,
    deliverables: input.deliverables, requirements: [], constraints: [] })
  const receipt = (input: ProjectTaskInput) => ({ task: { source: 'user', id: input.task_id, name: input.name,
    round_budget: { limit: input.round_limit, used: 0 }, operation_mode: input.operation_mode,
    links: { primary_session_id: input.session_id, workspace: input.workspace_root }, brief: brief(input) } })
  const savedTask = (input: ProjectTaskInput) => unifiedRecord({ task_id: input.task_id, primary_session_id: input.session_id,
    round_budget: { limit: input.round_limit, used: 0 }, operation_mode: input.operation_mode,
    session_id: input.session_id, session_ids: [input.session_id], name: input.name, title: input.name,
    cwd: input.workspace_root, objective: input.objective, brief: brief(input) })
  beforeEach(() => {
    apiMocks.createTask.mockReset()
    apiMocks.taskPolicy.mockResolvedValue(policy)
  })
  afterEach(() => { sessionStorage.removeItem(key) })

  async function form() {
    const user = userEvent.setup()
    await user.click(screen.getByRole('button', { name: '新建任务' }))
    const modal = within(screen.getByRole('dialog', { name: '新建项目任务' }))
    await modal.findByText(/每轮最多 17 步/)
    await user.type(modal.getByLabelText('任务名称'), '新建文档')
    await user.type(modal.getByLabelText('执行目标'), '生成报告')
    await user.type(modal.getByLabelText('验收条件 1 路径'), 'out.md')
    expect(modal.queryByRole('option', { name: '命令退出码为 0' })).toBeNull()
    return modal
  }

  it.each(['read_only', 'limited_edit', 'controlled_execution'] as const)('默认只读，显式选择的操作上限原样提交：%s', async mode => {
    const user = userEvent.setup()
    apiMocks.createTask.mockImplementation(async input => receipt(input))
    render(center())
    const modal = await form()
    const select = modal.getByLabelText('允许操作')
    expect(select).toHaveValue('read_only')
    expect(within(select).getAllByRole('option')).toHaveLength(3)
    await user.selectOptions(select, mode)
    await user.click(modal.getByRole('button', { name: '提交任务' }))
    await modal.findByText('任务已登记，执行进度以任务详情为准。')
    expect(apiMocks.createTask).toHaveBeenCalledExactlyOnceWith(expect.objectContaining({ operation_mode: mode }))
    expect(apiMocks.taskControl).not.toHaveBeenCalled()
  })

  it('未声明持久任务操作上限能力的旧服务不可提交', async () => {
    apiMocks.taskPolicy.mockResolvedValueOnce({ ...policy, project_operation_modes: undefined })
    render(center())
    await userEvent.click(screen.getByRole('button', { name: '新建任务' }))
    await screen.findByText('未取得项目绑定与执行策略，不能提交。')
    expect(screen.getByRole('button', { name: '提交任务' })).toBeDisabled()
    expect(apiMocks.createTask).not.toHaveBeenCalled()
  })

  it.each(['read_only', 'limited_edit', 'controlled_execution'] as const)('回执和读回不能偷换所选档位，原编号只读重试：%s', async mode => {
    const user = userEvent.setup()
    const changed = mode === 'controlled_execution' ? 'read_only' : 'controlled_execution'
    apiMocks.createTask.mockImplementation(async (input: ProjectTaskInput) => {
      apiMocks.task.mockResolvedValue({ ...savedTask(input), operation_mode: changed })
      return { task: { ...receipt(input).task, operation_mode: changed } }
    })
    render(center())
    const modal = await form()
    await user.selectOptions(modal.getByLabelText('允许操作'), mode)
    await user.click(modal.getByRole('button', { name: '提交任务' }))
    await modal.findByText(/暂时无法确认提交结果/)
    expect(modal.queryByText('任务已登记，执行进度以任务详情为准。')).toBeNull()
    const input = apiMocks.createTask.mock.calls[0][0] as ProjectTaskInput
    expect(input.operation_mode).toBe(mode)
    expect(sessionStorage.getItem(key)).toBe(input.task_id)
    expect(apiMocks.task).toHaveBeenCalledWith(input.task_id, expect.any(AbortSignal))
    apiMocks.task.mockResolvedValue(savedTask(input))
    await user.click(modal.getByRole('button', { name: '按原编号核对' }))
    await modal.findByText('已查到与本次提交一致的任务。')
    expect(apiMocks.createTask).toHaveBeenCalledTimes(1)
  })

  it.each(['future_unsafe_mode', null])('详情的非法线值%s不猜测成合法档位', async mode => {
    // 故意模拟不遵循当前TypeScript契约的服务端JSON，而不是放宽生产契约。
    const row = { ...unifiedRecord(), operation_mode: mode }
    apiMocks.task.mockResolvedValue(row)
    apiMocks.tasks.mockResolvedValue({ items: [row], next_cursor: null, errors: 0 })
    render(center([session], row.task_id))
    const detail = within(screen.getByLabelText('任务详情'))
    const term = await detail.findByText('允许操作')
    expect(term.nextElementSibling).toHaveTextContent('服务端未提供可核对的操作上限')
    expect(term.nextElementSibling).not.toHaveTextContent('限定编辑')
    expect(term.nextElementSibling).not.toHaveTextContent('受控执行')
    expect(apiMocks.taskControl).not.toHaveBeenCalled()
  })

  it.each([
    ['read_only', '只读'], ['limited_edit', '限定编辑'], ['controlled_execution', '受控执行'],
    [undefined, '服务端未提供可核对的操作上限'],
  ] as const)('详情显示持久操作上限，不用系统权限猜测：%s', async (mode, label) => {
    const row = unifiedRecord({ operation_mode: mode })
    apiMocks.task.mockResolvedValue(row)
    apiMocks.tasks.mockResolvedValue({ items: [row], next_cursor: null, errors: 0 })
    render(center([session], row.task_id))
    const detail = within(screen.getByLabelText('任务详情'))
    const term = await detail.findByText('允许操作')
    expect(term.nextElementSibling).toHaveTextContent(label)
    expect(term.nextElementSibling).toHaveTextContent('实际执行仍受系统权限、审批、后台与隔离策略约束')
  })

  it.each([
    ['read_only', '只读'], ['limited_edit', '限定编辑'], ['controlled_execution', '受控执行'],
  ] as const)('未知业务态仍显示已提供的持久操作上限：%s', async (mode, label) => {
    const row = unifiedRecord({ status: 'unknown', operation_mode: mode,
      actions: Object.fromEntries(Object.keys(ACTIONS).map(key => [key, false])) as unknown as TaskActions })
    apiMocks.tasks.mockResolvedValue({ items: [row], next_cursor: null, errors: 0 })
    apiMocks.task.mockResolvedValue(row)
    render(center([session], row.task_id))
    const detail = within(screen.getByLabelText('任务详情'))
    const term = await detail.findByText('允许操作')
    expect(term.nextElementSibling).toHaveTextContent(label)
    expect(term.nextElementSibling).not.toHaveTextContent('服务端未提供')
    expect(detail.queryByRole('button', { name: /恢复目标|暂停目标|人工确认已完成|停止并取消任务/ })).toBeNull()
    expect(apiMocks.taskControl).not.toHaveBeenCalled()
  })

  it.each([
    ['read_only', '只读'], ['limited_edit', '限定编辑'], ['controlled_execution', '受控执行'],
  ] as const)('追加、恢复保持原档位，随后通知切换的反馈标明原任务：%s', async (mode, label) => {
    const user = userEvent.setup()
    const paused = unifiedRecord({ operation_mode: mode, status: 'paused', task_status: 'paused', run_state: 'idle',
      actions: { ...ACTIONS, resume: false, extend_rounds: true }, round_budget: { used: 2, limit: 2 } })
    const extended = { ...paused, revision: 8, round_budget: { used: 2, limit: 5 }, actions: { ...paused.actions, resume: true } }
    const active: TaskViewRecord = { ...extended, revision: 9, status: 'active', task_status: 'active', actions: { ...extended.actions, resume: false } }
    const other = unifiedRecord({ task_id: 'noticeB', objective: '通知任务 B', brief: undefined,
      operation_mode: mode === 'read_only' ? 'controlled_execution' : 'read_only' })
    let saved = paused
    apiMocks.tasks.mockImplementation(async () => ({ items: [saved, other], next_cursor: null, errors: 0 }))
    apiMocks.task.mockImplementation(async id => id === 'noticeB' ? other : saved)
    apiMocks.extendTaskBudget.mockImplementationOnce(async () => { saved = extended; return { task: { ...extended, id: 'u1' } } })
    apiMocks.taskControl.mockImplementationOnce(async () => { saved = active; return { task: { ...active, id: 'u1' } } })
    const view = render(center([session], 'u1'))
    const detail = within(screen.getByLabelText('任务详情'))
    const term = await detail.findByText('允许操作')
    expect(term.nextElementSibling).toHaveTextContent(label)
    await user.type(detail.getByLabelText('追加轮数'), '3')
    await user.click(detail.getByRole('button', { name: '追加轮数' }))
    await detail.findByText(/已用 2 \/ 5 轮/)
    expect(detail.getByText('允许操作').nextElementSibling).toHaveTextContent(label)
    const resume = detail.getByRole('button', { name: '恢复目标' })
    await waitFor(() => expect(resume).toBeEnabled())
    await user.click(resume)
    await screen.findByText('已恢复任务，执行状态以最新记录为准')
    expect(detail.getByText('允许操作').nextElementSibling).toHaveTextContent(label)
    expect(apiMocks.extendTaskBudget).toHaveBeenCalledExactlyOnceWith('u1', 7, 3)
    expect(apiMocks.taskControl).toHaveBeenCalledExactlyOnceWith('u1', 'resume', undefined)
    view.rerender(center([session], 'noticeB'))
    await detail.findByRole('heading', { name: '通知任务 B' })
    const feedback = screen.getByRole('status')
    expect(feedback).toHaveTextContent('整理交付（u1）：已恢复任务')
    expect(feedback).not.toHaveTextContent('通知任务 B')
    expect(detail.getByText('允许操作').nextElementSibling).toHaveTextContent(mode === 'read_only' ? '受控执行' : '只读')
  })

  it.each(['extend', 'resume'] as const)('已知模式的%s回执不能改档，异常只按原编号核对', async action => {
    const user = userEvent.setup()
    const paused = unifiedRecord({ operation_mode: 'limited_edit', status: 'paused', task_status: 'paused', run_state: 'idle',
      actions: { ...ACTIONS, resume: true, extend_rounds: true }, round_budget: { used: 1, limit: 2 } })
    const receipt = { ...paused, id: 'u1', revision: 8, operation_mode: 'controlled_execution', round_budget: { used: 1, limit: 5 } }
    apiMocks.tasks.mockResolvedValue({ items: [paused], next_cursor: null, errors: 0 })
    apiMocks.task.mockResolvedValue(paused)
    apiMocks.extendTaskBudget.mockResolvedValueOnce({ task: receipt })
    apiMocks.taskControl.mockResolvedValueOnce({ task: receipt })
    render(center([session], 'u1'))
    const detail = within(screen.getByLabelText('任务详情'))
    await detail.findByText('允许操作')
    const reads = apiMocks.task.mock.calls.length
    if (action === 'extend') {
      await user.type(detail.getByLabelText('追加轮数'), '3')
      await user.click(detail.getByRole('button', { name: '追加轮数' }))
      expect(apiMocks.extendTaskBudget).toHaveBeenCalledExactlyOnceWith('u1', 7, 3)
      expect(apiMocks.taskControl).not.toHaveBeenCalled()
    } else {
      await user.click(detail.getByRole('button', { name: '恢复目标' }))
      expect(apiMocks.taskControl).toHaveBeenCalledExactlyOnceWith('u1', 'resume', undefined)
      expect(apiMocks.extendTaskBudget).not.toHaveBeenCalled()
    }
    await screen.findByText(/操作回执与原任务编号或操作上限不符/)
    expect(screen.queryByRole('status')).toBeNull()
    await waitFor(() => expect(apiMocks.task.mock.calls.length).toBeGreaterThan(reads))
    expect(apiMocks.task).toHaveBeenLastCalledWith('u1', expect.any(AbortSignal))
    expect(detail.getByText('允许操作').nextElementSibling).toHaveTextContent('限定编辑')
  })

  it('切到B后A的追加回执迟到，只标明A，不换档、不夺焦、不重发', async () => {
    const user = userEvent.setup()
    const paused = unifiedRecord({ operation_mode: 'limited_edit', status: 'paused', task_status: 'paused', run_state: 'idle',
      actions: { ...ACTIONS, extend_rounds: true }, round_budget: { used: 2, limit: 2 } })
    const other = unifiedRecord({ task_id: 'noticeB', objective: '通知任务 B', brief: undefined, operation_mode: 'read_only' })
    apiMocks.tasks.mockResolvedValue({ items: [paused, other], next_cursor: null, errors: 0 })
    apiMocks.task.mockImplementation(async id => id === 'noticeB' ? other : paused)
    let finish!: (value: unknown) => void
    apiMocks.extendTaskBudget.mockReturnValueOnce(new Promise(resolve => { finish = resolve }))
    const view = render(center([session], 'u1'))
    const detail = within(screen.getByLabelText('任务详情'))
    await detail.findByText(/轮数已用完/)
    await user.type(detail.getByLabelText('追加轮数'), '3')
    await user.click(detail.getByRole('button', { name: '追加轮数' }))
    view.rerender(center([session], 'noticeB'))
    await detail.findByRole('heading', { name: '通知任务 B' })
    await act(async () => { finish({ task: { id: 'u1', status: 'paused', revision: 8,
      operation_mode: 'limited_edit', round_budget: { used: 2, limit: 5 } } }) })
    expect(await screen.findByRole('status')).toHaveTextContent('整理交付（u1）：已追加 3 轮')
    expect(detail.getByRole('heading', { name: '通知任务 B' })).toBeInTheDocument()
    expect(detail.getByText('允许操作').nextElementSibling).toHaveTextContent('只读')
    expect(apiMocks.extendTaskBudget).toHaveBeenCalledExactlyOnceWith('u1', 7, 3)
    expect(apiMocks.taskControl).not.toHaveBeenCalled()
  })

  it('总轮数与服务端单轮步数独立，严格校验，可调整', async () => {
    const user = userEvent.setup()
    apiMocks.createTask.mockImplementation(async input => receipt(input))
    render(center())
    const modal = await form()
    const field = modal.getByLabelText('任务总轮数')
    expect(field).toHaveValue('20')
    for (const value of ['0', '1.5', '1e2', '10001', '100000', '10000.5']) {
      await user.clear(field)
      await user.click(field)
      await user.paste(value)
      expect(field).toHaveValue(value)
      await user.click(modal.getByRole('button', { name: '提交任务' }))
      expect(modal.getByText(/总轮数须为/)).toBeInTheDocument()
      expect(apiMocks.createTask).not.toHaveBeenCalled()
    }
    fireEvent.change(field, { target: { value: '3' } })
    await user.click(modal.getByRole('button', { name: '提交任务' }))
    await modal.findByText('任务已登记，执行进度以任务详情为准。')
    expect(apiMocks.createTask).toHaveBeenCalledWith(expect.objectContaining({ round_limit: 3 }))
  })

  it('未声明持久总轮数能力的旧服务不可提交', async () => {
    apiMocks.taskPolicy.mockResolvedValueOnce({ ...policy, project_round_budget: undefined })
    render(center())
    await userEvent.click(screen.getByRole('button', { name: '新建任务' }))
    await screen.findByText('未取得项目绑定与执行策略，不能提交。')
    expect(screen.getByRole('button', { name: '提交任务' })).toBeDisabled()
  })

  it.each(['ok', 'lost', 'wrong'])('暂停时按修订追加，回执不明只回读：%s', async outcome => {
    const user = userEvent.setup()
    const paused = unifiedRecord({ status: 'paused', task_status: 'paused', run_state: 'idle',
      actions: { ...ACTIONS, extend_rounds: true }, round_budget: { used: 2, limit: 2 },
    })
    const updated = { ...paused, revision: 8, round_budget: { used: 2, limit: 5 }, actions: { ...paused.actions, resume: true } }
    apiMocks.tasks.mockResolvedValue({ items: [paused], next_cursor: null, errors: 0 })
    apiMocks.task.mockResolvedValue(paused)
    apiMocks.extendTaskBudget.mockImplementationOnce(async () => {
      apiMocks.tasks.mockResolvedValue({ items: [updated], next_cursor: null, errors: 0 })
      apiMocks.task.mockResolvedValue(updated)
      if (outcome === 'lost') throw new Error('网络异常')
      return { task: { ...updated, id: outcome === 'wrong' ? 'elsewhere' : paused.task_id } }
    })
    render(center())
    const detail = within(screen.getByLabelText('任务详情'))
    await detail.findByText(/轮数已用完/)
    const button = detail.getByRole('button', { name: '追加轮数' })
    expect(button).toBeDisabled()
    await user.type(detail.getByLabelText('追加轮数'), '3')
    await user.dblClick(button)
    await detail.findByText(/已用 2 \/ 5 轮/)
    expect(apiMocks.extendTaskBudget).toHaveBeenCalledTimes(1)
    expect(apiMocks.extendTaskBudget).toHaveBeenCalledWith('u1', 7, 3)
    expect(apiMocks.taskControl).not.toHaveBeenCalled()
    if (outcome === 'ok') expect(screen.getByText(/已追加 3 轮/)).toBeInTheDocument()
    else {
      expect(screen.queryByText(/已追加 3 轮/)).toBeNull()
      expect(screen.getByText(/请核对任务状态后再操作/)).toBeInTheDocument()
    }
  })

  it('追加轮数不截断粘贴输入，非法值不能授权', async () => {
    const user = userEvent.setup()
    const paused = unifiedRecord({ status: 'paused', task_status: 'paused', run_state: 'idle',
      actions: { ...ACTIONS, extend_rounds: true }, round_budget: { used: 2, limit: 2 } })
    apiMocks.tasks.mockResolvedValue({ items: [paused], next_cursor: null, errors: 0 })
    apiMocks.task.mockResolvedValue(paused)
    render(center())
    const detail = within(screen.getByLabelText('任务详情'))
    await detail.findByText(/轮数已用完/)
    const field = detail.getByLabelText('追加轮数')
    for (const value of ['0', '1.5', '1e2', '10001', '100000', '10000.5']) {
      await user.clear(field)
      await user.click(field)
      await user.paste(value)
      expect(field).toHaveValue(value)
      expect(detail.getByRole('button', { name: '追加轮数' })).toBeDisabled()
      expect(apiMocks.extendTaskBudget).not.toHaveBeenCalled()
    }
    await user.clear(field)
    await user.paste('10000')
    expect(field).toHaveValue('10000')
    expect(detail.getByRole('button', { name: '追加轮数' })).toBeEnabled()
    expect(apiMocks.extendTaskBudget).not.toHaveBeenCalled()
  })

  it('追加丢回执后的核对限时，失败锁住原任务但不永久锁住其它任务', async () => {
    const user = userEvent.setup()
    const paused = unifiedRecord({ status: 'paused', task_status: 'paused', run_state: 'idle',
      actions: { ...ACTIONS, extend_rounds: true }, round_budget: { used: 2, limit: 2 } })
    const updated = { ...paused, revision: 8, round_budget: { used: 2, limit: 5 } }
    const other = { ...paused, task_id: 'u2', title: '另一个预算任务', name: '另一个预算任务', objective: '另一个预算任务',
      brief: { ...paused.brief!, objective: '另一个预算任务' } }
    apiMocks.tasks.mockResolvedValue({ items: [paused, other], next_cursor: null, errors: 0 })
    apiMocks.task.mockImplementation(async (id: string) => id === 'u2' ? other : paused)
    render(center([session], 'u1'))
    const detail = within(screen.getByLabelText('任务详情'))
    await detail.findByText(/轮数已用完/)
    const controller = new AbortController()
    const timeout = vi.spyOn(AbortSignal, 'timeout').mockReturnValueOnce(controller.signal)
    apiMocks.extendTaskBudget.mockRejectedValueOnce(new Error('追加回执丢失'))
    apiMocks.task.mockImplementationOnce((_id: string, signal: AbortSignal) => new Promise((_resolve, reject) => {
      signal.addEventListener('abort', () => reject(signal.reason), { once: true })
    }))
    try {
      await user.type(detail.getByLabelText('追加轮数'), '3')
      await user.click(detail.getByRole('button', { name: '追加轮数' }))
      await waitFor(() => expect(apiMocks.task).toHaveBeenLastCalledWith('u1', controller.signal))
      expect(timeout).toHaveBeenCalledWith(15000)
      await act(async () => { controller.abort(new DOMException('核对读取超时', 'TimeoutError')) })
      await detail.findByText(/核对读取超时/)
      expect(detail.getByRole('button', { name: '追加轮数' })).toBeDisabled()
      expect(apiMocks.extendTaskBudget).toHaveBeenCalledExactlyOnceWith('u1', 7, 3)
      expect(apiMocks.taskControl).not.toHaveBeenCalled()
    } finally {
      timeout.mockRestore()
    }
    apiMocks.task.mockImplementation(async (id: string) => id === 'u2' ? other : updated)
    await user.click(detail.getByRole('button', { name: '重试读取' }))
    await detail.findByText(/已用 2 \/ 5 轮/)
    expect(apiMocks.extendTaskBudget).toHaveBeenCalledTimes(1)
    await user.click(within(screen.getByLabelText('任务列表')).getByRole('button', { name: /另一个预算任务/ }))
    await detail.findByText(/轮数已用完/)
    await user.type(detail.getByLabelText('追加轮数'), '1')
    expect(detail.getByRole('button', { name: '追加轮数' })).toBeEnabled()
    expect(apiMocks.extendTaskBudget).toHaveBeenCalledTimes(1)
  })

  it('旧服务或非本机禁用提交，不试发任务探测权限', async () => {
    const user = userEvent.setup()
    apiMocks.taskPolicy.mockResolvedValueOnce({ ...policy, project_task_binding: false })
    render(center())
    await user.click(screen.getByRole('button', { name: '新建任务' }))
    await screen.findByText('仅本机可创建项目任务。')
    expect(screen.getByRole('button', { name: '提交任务' })).toBeDisabled()
    expect(apiMocks.createTask).not.toHaveBeenCalled()
  })

  it('策略缺字段时必须重读，不用前端默认值授权', async () => {
    const user = userEvent.setup()
    apiMocks.taskPolicy.mockResolvedValueOnce({ ...policy, project_task_binding: undefined })
    render(center())
    await user.click(screen.getByRole('button', { name: '新建任务' }))
    await screen.findByText('未取得项目绑定与执行策略，不能提交。')
    expect(screen.getByRole('button', { name: '提交任务' })).toBeDisabled()
    await user.click(screen.getByRole('button', { name: '重新读取策略' }))
    await screen.findByText(/每轮最多 17 步/)
    expect(screen.getByRole('button', { name: '提交任务' })).toBeEnabled()
    expect(apiMocks.createTask).not.toHaveBeenCalled()
  })

  it('工作区漂移时不自动换选，群聊、外部、个人和子会话不是候选', async () => {
    const others = [{ kind: 'group' }, { agent_id: 'ext' }, { personal: true }, { readonly: true }, { parent_session: 'p' }]
      .map((patch, index) => ({ ...session, ...patch, session_id: `other${index}` }))
    const view = render(center([session, ...others]))
    const modal = await form()
    expect(within(modal.getByLabelText('所属会话')).getAllByRole('option')).toHaveLength(2)
    view.rerender(center([{ ...session, cwd: '/second' }, ...others]))
    expect(modal.getByRole('button', { name: '提交任务' })).toBeDisabled()
    expect(modal.getByText('项目或会话已变化，请重新选择。')).toBeInTheDocument()
    view.rerender(center([]))
    expect(modal.getByRole('button', { name: '提交任务' })).toBeDisabled()
    expect(modal.getByLabelText('执行目标')).toHaveValue('生成报告')
    expect(apiMocks.createTask).not.toHaveBeenCalled()
  })

  it('双击只写一次，丢回执按编号核对，新任务在页外也能主动打开', async () => {
    const user = userEvent.setup()
    apiMocks.createTask.mockImplementation(async (input: ProjectTaskInput) => {
      const saved = unifiedRecord({ task_id: input.task_id, primary_session_id: input.session_id,
        round_budget: { limit: input.round_limit, used: 1 }, operation_mode: input.operation_mode,
        name: input.name, title: input.name, cwd: input.workspace_root, objective: input.objective,
        brief: { objective: input.objective, acceptance: input.conditions, deliverables: input.deliverables, requirements: [], constraints: [] },
      })
      apiMocks.task.mockImplementation(async (id: string) => id === input.task_id ? saved : unifiedRecord())
      throw new Error('网络响应丢失')
    })
    render(center())
    const modal = await form()
    await user.dblClick(modal.getByRole('button', { name: '提交任务' }))
    await modal.findByText('已查到与本次提交一致的任务。')
    expect(screen.getByRole('dialog', { name: '新建项目任务' })).toBeInTheDocument()
    expect(apiMocks.createTask).toHaveBeenCalledTimes(1)
    const input = apiMocks.createTask.mock.calls[0][0] as ProjectTaskInput
    expect(input).toEqual({ task_id: expect.stringMatching(/^project-/), session_id: session.session_id,
      round_limit: 20, operation_mode: 'read_only',
      workspace_root: session.cwd, name: '新建文档', objective: '生成报告',
      conditions: [{ kind: 'file_exists', path: 'out.md' }], deliverables: ['out.md'] })
    expect(sessionStorage.getItem(key)).toBe(input.task_id)
    await user.click(modal.getByRole('button', { name: '查看任务' }))
    expect(sessionStorage.getItem(key)).toBeNull()
    await within(screen.getByLabelText('任务详情')).findByText('/project')
    expect(apiMocks.task).toHaveBeenCalledWith(input.task_id, expect.any(AbortSignal))
    expect(apiMocks.taskControl).not.toHaveBeenCalled()
  })

  it('首次提交悬挂时不再写，后来通知选中的任务不被回执抢走', async () => {
    const user = userEvent.setup()
    let finish!: (result: ReturnType<typeof receipt>) => void
    apiMocks.createTask.mockReturnValueOnce(new Promise(resolve => { finish = resolve }))
    const view = render(center())
    const modal = await form()
    const button = modal.getByRole('button', { name: '提交任务' })
    const formElement = button.closest('form')!
    await user.dblClick(button)
    fireEvent.submit(formElement)
    expect(modal.getByRole('button', { name: '按原编号核对' })).toBeDisabled()
    expect(apiMocks.createTask).toHaveBeenCalledTimes(1)
    const input = apiMocks.createTask.mock.calls[0][0] as ProjectTaskInput
    apiMocks.task.mockImplementation(async id => id === input.task_id ? savedTask(input) :
      unifiedRecord({ task_id: 'noticeB', objective: '通知选中了任务 B', brief: undefined }))
    view.rerender(center([session], 'noticeB'))
    await screen.findByRole('heading', { name: '通知选中了任务 B' })
    await act(async () => { finish(receipt(input)) })
    await screen.findByText('任务已登记，执行进度以任务详情为准。')
    fireEvent.click(modal.getByRole('button', { name: '查看任务' }), { detail: 2 })
    expect(screen.getByRole('dialog', { name: '新建项目任务' })).toBeInTheDocument()
    expect(sessionStorage.getItem(key)).toBe(input.task_id)
    expect(apiMocks.task.mock.calls.map(([id]) => id)).not.toContain(input.task_id)
    expect(screen.getByRole('heading', { name: '通知选中了任务 B' })).toBeInTheDocument()
    await user.click(modal.getByRole('button', { name: '查看任务' }))
    await screen.findByRole('heading', { name: '生成报告' })
    expect(apiMocks.createTask).toHaveBeenCalledTimes(1)
    expect(sessionStorage.getItem(key)).toBeNull()
  })

  it.each([
    [409, 'SESSION_BUSY', '会话正忙'],
    [403, 'TASK_PATH_FORBIDDEN', '文件路径受保护，请修改完成条件。'],
    [403, 'TASK_ROOT_FORBIDDEN', '项目目录不可用，请检查挂载或重新选择会话。'],
  ] as const)('写前拒绝 %s %s 可编辑但连点不重复写', async (status, code, message) => {
    const user = userEvent.setup()
    apiMocks.createTask.mockRejectedValueOnce(new ApiError(status, '会话正忙', { code }))
    render(center())
    const modal = await form()
    await user.dblClick(modal.getByRole('button', { name: '提交任务' }))
    expect(await screen.findByRole('alert')).toHaveTextContent(message)
    expect(sessionStorage.getItem(key)).toBeNull()
    expect(modal.getByLabelText('执行目标')).toHaveValue('生成报告')
    expect(modal.getByLabelText('验收条件 1 路径')).toHaveValue('out.md')
    await user.type(modal.getByLabelText('验收条件 1 路径'), '.txt')
    const retry = modal.getByRole('button', { name: '提交任务' })
    expect(retry).toBeDisabled()
    fireEvent.submit(retry.closest('form')!)
    expect(apiMocks.createTask).toHaveBeenCalledTimes(1)
    await user.click(modal.getByRole('button', { name: '重新确认后允许提交' }))
    expect(retry).toBeEnabled()
    expect(apiMocks.createTask).toHaveBeenCalledTimes(1)
  })

  it('回环资格撤回立即禁写，重读失败或否定仍不能用旧权限', async () => {
    const user = userEvent.setup()
    render(center())
    const modal = await form()
    apiMocks.createTask.mockRejectedValueOnce(new ApiError(403, '拒绝', { code: 'LOCAL_LOOPBACK_ONLY' }))
    await user.click(modal.getByRole('button', { name: '提交任务' }))
    await modal.findByText(/本机创建资格已失效/)
    expect(sessionStorage.getItem(key)).toBeNull()
    const submit = modal.getByRole('button', { name: '提交任务' })
    expect(submit).toBeDisabled()
    apiMocks.taskPolicy.mockRejectedValueOnce(new Error('离线')).mockResolvedValueOnce({ ...policy, project_task_binding: false })
    for (const text of ['离线', '仅本机可创建项目任务。', /每轮最多 17 步/]) {
      await user.click(modal.getByRole('button', { name: '重新读取策略' }))
      await modal.findByText(text)
      if (typeof text === 'string') expect(submit).toBeDisabled()
    }
    expect(submit).toBeEnabled()
    expect(apiMocks.createTask).toHaveBeenCalledTimes(1)
  })

  it('多行比对内容经粘贴、切换类型、提交和只读核对仍保留换行与空格', async () => {
    const user = userEvent.setup()
    const text = ' 首行\n\n尾行 '
    render(center())
    const modal = await form()
    const kind = modal.getByLabelText('验收条件 1 类型')
    await user.selectOptions(kind, 'file_contains')
    const expected = modal.getByLabelText('验收条件 1 期望文本')
    await user.click(expected)
    await user.paste(text)
    await user.selectOptions(kind, 'file_equals')
    expect(expected).toHaveValue(text)
    apiMocks.createTask.mockImplementation(async (input: ProjectTaskInput) => {
      apiMocks.task.mockResolvedValueOnce(savedTask(input))
      throw new ApiError(503, '超时')
    })
    await user.click(modal.getByRole('button', { name: '提交任务' }))
    await screen.findByText('已查到与本次提交一致的任务。')
    const input = apiMocks.createTask.mock.calls[0][0] as ProjectTaskInput
    expect(input.conditions).toEqual([{ kind: 'file_equals', path: 'out.md', value: text }])
    expect(apiMocks.task).toHaveBeenCalledWith(input.task_id, expect.anything())
    expect(apiMocks.createTask).toHaveBeenCalledTimes(1)
  })

  it.each([401, 403])('回执失权 %s 不清原编号，恢复后只读核对', async status => {
    const user = userEvent.setup()
    const view = render(center())
    const modal = await form()
    apiMocks.createTask.mockRejectedValueOnce(new ApiError(status, '设备失效', { code: 'ADMIN_TOKEN_INVALID' }))
    await user.click(modal.getByRole('button', { name: '提交任务' }))
    await screen.findByText(/访问被拒绝/)
    const input = apiMocks.createTask.mock.calls[0][0] as ProjectTaskInput
    expect(sessionStorage.getItem(key)).toBe(input.task_id)
    view.unmount()
    apiMocks.task.mockImplementation(async id => id === input.task_id ? savedTask(input) : unifiedRecord())
    render(center())
    await user.click(screen.getByRole('button', { name: '核对新任务' }))
    await user.click(screen.getByRole('button', { name: '按原编号核对' }))
    await screen.findByText('已找到同号任务，请打开详情核对。')
    expect(apiMocks.task).toHaveBeenCalledWith(input.task_id, expect.anything())
    expect(apiMocks.createTask).toHaveBeenCalledTimes(1)
  })

  it.each(['read_only', 'limited_edit', 'controlled_execution'] as const)('重新挂载后只读原编号，不把同号宣称成原内容已核对：%s', async mode => {
    const user = userEvent.setup()
    apiMocks.createTask.mockRejectedValueOnce(new Error('offline'))
    apiMocks.task.mockRejectedValue(new Error('无法查询'))
    const view = render(center())
    const modal = await form()
    await user.selectOptions(modal.getByLabelText('允许操作'), mode)
    await user.click(modal.getByRole('button', { name: '提交任务' }))
    await modal.findByText(/暂时无法确认提交结果/)
    const input = apiMocks.createTask.mock.calls[0][0] as ProjectTaskInput
    expect(input.operation_mode).toBe(mode)
    expect(sessionStorage.getItem(key)).toBe(input.task_id)
    view.unmount()
    apiMocks.task.mockResolvedValue(savedTask(input))
    render(center())
    await user.click(screen.getByRole('button', { name: '核对新任务' }))
    await user.click(screen.getByRole('button', { name: '按原编号核对' }))
    await screen.findByText('已找到同号任务，请打开详情核对。')
    expect(screen.queryByText('已查到与本次提交一致的任务。')).toBeNull()
    expect(apiMocks.task).toHaveBeenCalledWith(input.task_id, expect.any(AbortSignal))
    expect(apiMocks.createTask).toHaveBeenCalledTimes(1)
    expect(apiMocks.taskControl).not.toHaveBeenCalled()
    expect(screen.queryByRole('button', { name: '提交任务' })).toBeNull()
    expect(sessionStorage.getItem(key)).toBe(input.task_id)
  })

  it('确认不了时重新挂载也只读原编号，不重放目标和文件条件', async () => {
    const user = userEvent.setup()
    const view = render(center())
    const modal = await form()
    apiMocks.createTask.mockRejectedValueOnce(new Error('offline'))
    apiMocks.task.mockRejectedValue(new Error('无法查询'))
    fireEvent.click(modal.getByRole('button', { name: '提交任务' }))
    await modal.findByText(/暂时无法确认提交结果/)
    const id = sessionStorage.getItem(key)
    expect(id).toMatch(/^project-/)
    view.unmount()
    render(center())
    await user.click(screen.getByRole('button', { name: '核对新任务' }))
    await user.click(screen.getByRole('button', { name: '按原编号核对' }))
    expect(apiMocks.task).toHaveBeenCalledWith(id, expect.anything())
    expect(apiMocks.createTask).toHaveBeenCalledTimes(1)
    expect(screen.queryByRole('button', { name: '提交任务' })).toBeNull()
  })
})

describe('任务状态、分页和记录', () => {
  it('主会话记录独立于本机历史，分别标明工具结果、提案、未收尾与截断，换任务不串记录', async () => {
    const user = userEvent.setup()
    const firstRow = unifiedRecord({ round_no: 5, rounds_started: 2 })
    const first = unifiedRecord({ ...firstRow, execution_trace: {
      task_id: 'u1', session_id: 's1', truncated: true, turns: [
        { turn: 3, end_reason: 'error', tools: [
          { step: 1, call_seq: 3, result_seq: 4, tool: 'propose_patch', outcome: 'success', change_id: 'chg_0123456789ab' },
          { step: 2, call_seq: 7, result_seq: 8, tool: 'shell', outcome: 'failed', change_id: null },
        ] },
        { turn: 5, end_reason: null, tools: [
          { step: 1, call_seq: 12, result_seq: 13, tool: 'other', outcome: 'unknown', change_id: null },
          { step: 2, call_seq: 16, result_seq: null, tool: 'read_file', outcome: 'unmatched', change_id: null },
          ...Array.from({ length: 8 }, (_, i) => ({ step: i + 3, call_seq: 17 + 2 * i, result_seq: 18 + 2 * i,
            tool: 'shell' as const, outcome: 'not_executed' as const, change_id: null })),
        ] },
      ],
    } })
    const otherRow = unifiedRecord({ task_id: 'other', objective: '同会话另一项', brief: undefined, round_no: null, rounds_started: 0 })
    const other = unifiedRecord({ ...otherRow,
      execution_trace: { task_id: 'other', session_id: 's1', truncated: false, turns: [] } })
    apiMocks.tasks.mockResolvedValueOnce({ items: [firstRow, otherRow], next_cursor: null, errors: 0 })
    apiMocks.task.mockImplementation(async id => id === 'other' ? other : first)
    apiMocks.taskHistory.mockRejectedValue(new ApiError(403, 'private-history'))
    renderCenter()
    const open = await screen.findByRole('button', { name: '查看执行记录' })
    expect(screen.queryByText('chg_0123456789ab')).toBeNull()
    await user.click(open)
    const list = within(screen.getByRole('list', { name: '主会话执行记录' }))
    expect(screen.getByText('主会话最近关联轮次：5')).toBeInTheDocument()
    expect(list.getAllByRole('listitem')[0]).toHaveTextContent('第 5 轮')
    expect(list.getByText('未见明确收尾')).toBeInTheDocument()
    expect(list.getByText(/读取文件 · 结果无法配对/)).toBeInTheDocument()
    expect(list.getByText(/其他工具 · 结果未知/)).toBeInTheDocument()
    expect(list.getByText(/运行命令 · 工具失败/)).toBeInTheDocument()
    expect(list.getAllByText(/运行命令 · 未执行/)).toHaveLength(8)
    expect(list.getByText(/提交修改提案 · 工具成功/)).toBeInTheDocument()
    expect(list.getByText(/调用 #3 → 结果 #4/)).toHaveTextContent('chg_0123456789ab')
    expect(screen.getByText(/记录已截取/)).toBeInTheDocument()
    expect(apiMocks.taskHistory).not.toHaveBeenCalled()
    await user.click(screen.getByRole('button', { name: '查看任务记录' }))
    expect(await screen.findByText(/无法读取本机任务记录/)).toBeInTheDocument()
    expect(screen.getByText('chg_0123456789ab')).toBeInTheDocument()
    expect(screen.queryByText(/private-history/)).toBeNull()
    await user.click(screen.getByRole('button', { name: /同会话另一项/ }))
    await screen.findByRole('heading', { name: '同会话另一项' })
    expect(screen.queryByText('chg_0123456789ab')).toBeNull()
    expect(screen.getByText(/暂无可明确归属本任务的轮次/)).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: '查看执行记录' })).toBeNull()
  })

  it('A 重读后切到悬挂的 B，切回 A 必须等新记录；重读失败或失权不复活旧变更', async () => {
    const user = userEvent.setup()
    const first = unifiedRecord({ execution_trace: { task_id: 'u1', session_id: 's1', truncated: false,
      turns: [{ turn: 1, end_reason: 'completed', tools: [
        { step: 1, call_seq: 4, result_seq: 6, tool: 'write_file', outcome: 'success', change_id: 'chg_0123456789ab' },
      ] }] } })
    const other = unifiedRecord({ task_id: 'other', objective: '另一项未返回', brief: undefined })
    apiMocks.tasks.mockResolvedValue({ items: [unifiedRecord(), other], next_cursor: null, errors: 0 })
    let late!: (row: TaskViewRecord) => void
    let fresh!: (row: TaskViewRecord) => void
    apiMocks.task.mockResolvedValueOnce(first)
      .mockReturnValueOnce(new Promise<TaskViewRecord>(resolve => { late = resolve }))
      .mockReturnValueOnce(new Promise(() => {}))
      .mockReturnValueOnce(new Promise<TaskViewRecord>(resolve => { fresh = resolve }))
      .mockRejectedValueOnce(new Error('临时不可用'))
      .mockRejectedValueOnce(new ApiError(403, '没有权限'))
    renderCenter()
    await user.click(await screen.findByRole('button', { name: '查看执行记录' }))
    expect(screen.getByText('chg_0123456789ab')).toBeInTheDocument()
    const list = within(screen.getByLabelText('任务列表'))
    const pickA = () => user.click(list.getByRole('button', { name: /整理交付/ }))
    await pickA()
    await user.click(list.getByRole('button', { name: /另一项未返回/ }))
    expect(apiMocks.task).toHaveBeenLastCalledWith('other', expect.any(AbortSignal))
    await act(async () => { late(unifiedRecord()) })
    await pickA()
    expect(apiMocks.task).toHaveBeenCalledTimes(4)
    expect(screen.queryByText('chg_0123456789ab')).toBeNull()
    expect(screen.queryByRole('button', { name: '查看执行记录' })).toBeNull()
    await act(async () => { fresh(first) })
    await user.click(await screen.findByRole('button', { name: '查看执行记录' }))
    expect(screen.getByText('chg_0123456789ab')).toBeInTheDocument()
    await pickA()
    await screen.findByText('临时不可用')
    expect(screen.queryByText('chg_0123456789ab')).toBeNull()
    await user.click(screen.getByRole('button', { name: '重试读取' }))
    await screen.findByText('没有权限')
    expect(screen.queryByRole('heading', { name: '整理交付' })).toBeNull()
  })

  it('通知单读失败后切换状态或重按全部，不能自动选中第一页的可写任务', async () => {
    const user = userEvent.setup()
    apiMocks.task.mockRejectedValueOnce(new Error('指定任务不可读'))
    renderCenter('outside')
    const detail = screen.getByLabelText('任务详情')
    await within(detail).findByText('指定任务不可读')
    await user.click(screen.getByRole('tab', { name: /全部/ }))
    await user.selectOptions(screen.getByLabelText('按任务状态筛选'), 'failed')
    await user.selectOptions(screen.getByLabelText('按任务状态筛选'), 'unverified')
    expect(within(detail).getByText('指定任务不可读')).toBeInTheDocument()
    expect(within(detail).queryByRole('button', { name: '人工确认已完成' })).toBeNull()
    expect(apiMocks.task.mock.calls.map(([id]) => id)).not.toContain('u1')
    await user.click(within(screen.getByLabelText('任务列表')).getByRole('button', { name: /整理交付/ }))
    expect(await within(detail).findByRole('button', { name: '人工确认已完成' })).toBeEnabled()
  })

  it('非选中任务确认成功后，列表悬挂时不重复写、不抢占通知焦点', async () => {
    const user = userEvent.setup()
    const other = unifiedRecord({ task_id: 'other', objective: '另一项', brief: undefined })
    apiMocks.tasks.mockResolvedValueOnce({ items: [other], next_cursor: null, errors: 0 })
      .mockReturnValueOnce(new Promise(() => {}))
    renderCenter('u1')
    await screen.findByLabelText('人工确认备注')
    const quick = await screen.findByRole('button', { name: '确认已完成' })
    await user.click(quick)
    expect(quick).toBeDisabled()
    await user.click(quick)
    expect(apiMocks.taskVerify).toHaveBeenCalledTimes(1)
    expect(apiMocks.task.mock.calls.map(([id]) => id)).not.toContain('other')
    expect(screen.getByRole('heading', { name: '整理交付' })).toBeInTheDocument()
  })

  it('快捷写超时后即使筛选为空、列表悬挂也按原 ID 核对，不重发写请求', async () => {
    const user = userEvent.setup()
    let reject!: (error: Error) => void
    const other = unifiedRecord({ task_id: 'other', objective: '另一个任务', brief: undefined })
    apiMocks.tasks.mockResolvedValueOnce({ items: [unifiedRecord(), other], next_cursor: null, errors: 0 })
      .mockReturnValueOnce(new Promise(() => {}))
    apiMocks.task.mockImplementation(async id => {
      if (id === 'other') throw new Error('需重新核对')
      return unifiedRecord()
    })
    apiMocks.taskVerify.mockReturnValueOnce(new Promise((_, fail) => { reject = fail }))
    renderCenter()
    await screen.findByLabelText('人工确认备注')
    const list = within(screen.getByLabelText('任务列表'))
    const row = list.getByRole('button', { name: /另一个任务/ }).closest('article')!
    await user.click(within(row).getByRole('button', { name: '确认已完成' }))
    const filter = screen.getByLabelText('按任务状态筛选')
    await user.selectOptions(filter, 'failed')
    await act(async () => { reject(new Error('响应丢失')) })
    await waitFor(() => expect(apiMocks.task).toHaveBeenCalledWith('other', expect.any(AbortSignal)))
    await user.selectOptions(filter, 'all')
    const back = list.getByRole('button', { name: /另一个任务/ }).closest('article')!
    expect(within(back).getByRole('button', { name: '确认已完成' })).toBeDisabled()
    expect(apiMocks.taskVerify).toHaveBeenCalledExactlyOnceWith('other', { verified: true, reason: '人工核验通过' })
  })

  it('手动刷新后，较新已核验摘要先锁旧详情，迟到单读不恢复错误操作', async () => {
    const user = userEvent.setup()
    const fresh = unifiedRecord({ revision: 8, status: 'completed', verification: 'verified', run_state: 'done' })
    renderCenter()
    const detail = screen.getByLabelText('任务详情')
    await within(detail).findByRole('button', { name: '人工确认已完成' })
    apiMocks.tasks.mockResolvedValueOnce({ items: [fresh], next_cursor: null, errors: 0 })
    await user.click(screen.getByRole('button', { name: '重新扫描' }))
    expect(await within(detail).findByText(/任务已更新/)).toBeInTheDocument()
    expect(within(detail).queryByRole('button', { name: '人工确认已完成' })).toBeNull()
    expect(screen.queryByRole('button', { name: '确认已完成' })).toBeNull()
    expect(apiMocks.taskVerify).not.toHaveBeenCalled()
  })

  it.each([
    ['active', 'running', '停止并取消任务', 'cancel'],
    ['active', 'idle', '暂停目标', 'pause'],
    ['paused', 'idle', '恢复目标', 'resume'],
  ])('真实操作：%s/%s 点击 %s 仅控制当前任务', async (status, run_state, label, action) => {
    const user = userEvent.setup()
    const task = unifiedRecord({ status, run_state, actions: { ...ACTIONS, pause: true, resume: true } })
    apiMocks.tasks.mockResolvedValue({ items: [task], next_cursor: null, errors: 0 })
    apiMocks.task.mockResolvedValue(task)
    renderCenter()
    const detail = screen.getByLabelText('任务详情')
    await user.click(await within(detail).findByRole('button', { name: label }))
    expect(apiMocks.taskControl).toHaveBeenCalledExactlyOnceWith('u1', action, undefined)
    expect(apiMocks.taskVerify).not.toHaveBeenCalled()
  })

  it('首屏没有命中仍可续页，失败可重读，重扫保留已加载窗口和详情', async () => {
    const user = userEvent.setup()
    const first = unifiedRecord()
    const failed = unifiedRecord({ task_id: 'fail', status: 'blocked', goal_id: null,
      task_status: 'blocked', blocker: '步骤 A', run_state: 'blocked', reason: '步骤 A 未成功',
      objective: '检查清单', brief: undefined, primary_session_id: null, session_id: '', session_ids: [],
      actions: { ...ACTIONS, resume: true, clear: true, amend: false } })
    const page = { total: 2, scanned: 1, errors: 0, truncated: false, next_cursor: null }
    apiMocks.tasks.mockResolvedValueOnce({ ...page, items: [first], next_cursor: '50' })
      .mockRejectedValueOnce(new Error('暂时离线'))
      .mockResolvedValueOnce({ ...page, items: [failed], errors: 1 })
      .mockResolvedValue({ ...page, items: [first, failed] })
    apiMocks.task.mockImplementation(async id => id === 'fail' ? failed : first)
    renderCenter()
    const detail = screen.getByLabelText('任务详情')
    await within(detail).findByRole('button', { name: '人工确认已完成' })
    await user.selectOptions(screen.getByLabelText('按任务状态筛选'), 'failed')
    expect(within(detail).queryByRole('button', { name: '人工确认已完成' })).toBeNull()
    await user.click(screen.getByRole('button', { name: '加载更多任务' }))
    expect(await screen.findByRole('alert')).toHaveTextContent('暂时离线')
    await user.click(screen.getByRole('button', { name: '加载更多任务' }))
    expect(await within(detail).findByRole('heading', { name: '检查清单' })).toBeInTheDocument()
    expect(screen.getByText(/部分会话读取失败/)).toBeInTheDocument()
    expect(within(detail).queryByRole('button', { name: /打开会话|恢复目标|清除目标|人工确认|重新核验/ })).toBeNull()
    await user.click(screen.getByRole('button', { name: '重新扫描' }))
    await waitFor(() => expect(apiMocks.tasks).toHaveBeenLastCalledWith({ limit: 100 }, expect.anything()))
    expect(within(detail).getByText('执行失败')).toBeInTheDocument()
    await user.selectOptions(screen.getByLabelText('按任务状态筛选'), 'unverified')
    expect(await within(detail).findByRole('heading', { name: '整理交付' })).toBeInTheDocument()
  })

  it('切换任务时不接收上一条任务迟到的历史', async () => {
    const user = userEvent.setup()
    let resolve!: (response: unknown) => void
    const other = unifiedRecord({ task_id: 'other', objective: '另一份记录', brief: undefined })
    apiMocks.tasks.mockResolvedValueOnce({ items: [unifiedRecord(), other], next_cursor: null, errors: 0 })
    apiMocks.task.mockImplementation(async id => id === 'other' ? other : unifiedRecord())
    apiMocks.taskHistory.mockReturnValueOnce(new Promise(done => { resolve = done })).mockResolvedValueOnce({ history: [] })
    renderCenter()
    await user.click(await screen.findByRole('button', { name: '查看任务记录' }))
    await user.click(screen.getByRole('button', { name: /另一份记录/ }))
    await screen.findByRole('heading', { name: '另一份记录' })
    await user.click(screen.getByRole('button', { name: '查看任务记录' }))
    await act(async () => { resolve({ history: [{ actor: 'system', action: 'recover', at: '' }] }) })
    expect(await screen.findByText('暂无任务记录。')).toBeInTheDocument()
    expect(screen.queryByText('重启后标记结果未知')).toBeNull()
  })

  it('历史按需读取，失败重查仅展示时间、动作和操作者', async () => {
    const user = userEvent.setup()
    apiMocks.taskHistory.mockRejectedValueOnce(new Error('不展示原始响应')).mockResolvedValueOnce({
      history: [{ actor: { invalid: true }, action: 'recover', at: '2026-12-17T12:00:00Z' }],
    }).mockResolvedValueOnce({
      history: [{ actor: 'system', action: 'recover', at: '2026-12-17T12:00:00Z', detail: '不展示原始参数', reason: '不展示原始原因' }],
    })
    renderCenter()
    const button = await screen.findByRole('button', { name: '查看任务记录' })
    expect(apiMocks.taskHistory).not.toHaveBeenCalled()
    await user.click(button)
    expect(await screen.findByRole('alert')).toHaveTextContent('暂不可读')
    expect(screen.queryByText(/不展示原始响应/)).toBeNull()
    await user.click(screen.getByRole('button', { name: '重试读取记录' }))
    expect(await screen.findByRole('alert')).toHaveTextContent('暂不可读')
    await user.click(screen.getByRole('button', { name: '重试读取记录' }))
    const history = await screen.findByRole('list', { name: '任务记录' })
    expect(history).toHaveTextContent('重启后标记结果未知')
    expect(history).toHaveTextContent('系统')
    expect(history).not.toHaveTextContent('不展示原始')
    expect(apiMocks.taskHistory).toHaveBeenCalledWith('u1', expect.anything())
  })
})

describe('TaskCenter 统一任务重新核验与改要求（B3 / 12-01、12-02）', () => {
  it('重新核验调用后端权威重算端点，不走人工 verified:true', async () => {
    const user = userEvent.setup()
    renderCenter()
    const detail = await screen.findByLabelText('任务详情')
    await user.click(await within(detail).findByRole('button', { name: /重新核验/ }))
    await waitFor(() =>
      expect(apiMocks.taskReverify).toHaveBeenCalledWith('u1', expect.any(String)),
    )
    expect(apiMocks.taskVerify).not.toHaveBeenCalled()
    const notice = await screen.findByRole('status')
    expect(notice).toHaveTextContent('系统重新核验未通过')
    expect(notice).toHaveTextContent('验收条件未满足：missing.md 不存在')
  })

  it('人工确认完成仍走 /verify，并以显式“人工确认”文案区分系统核验', async () => {
    const user = userEvent.setup()
    renderCenter()
    const detail = await screen.findByLabelText('任务详情')
    const note = await within(detail).findByLabelText('人工确认备注')
    await user.type(note, '我已核对')
    await user.click(await within(detail).findByRole('button', { name: /人工确认已完成/ }))
    await waitFor(() =>
      expect(apiMocks.taskVerify).toHaveBeenCalledWith('u1', {
        verified: true,
        reason: '我已核对',
      }),
    )
    expect(apiMocks.taskReverify).not.toHaveBeenCalled()
    expect(await screen.findByText(/人工确认结论/)).toBeInTheDocument()
  })

  it('改要求加载原 requirements 并支持编辑、追加、明确删除后提交完整列表', async () => {
    const user = userEvent.setup()
    renderCenter()
    const detail = await screen.findByLabelText('任务详情')
    const first = await within(detail).findByLabelText('要求 1')
    const second = within(detail).getByLabelText('要求 2')
    expect(first).toHaveValue('原要求一')
    expect(second).toHaveValue('原要求二')

    await user.click(within(detail).getByRole('button', { name: /追加要求/ }))
    const third = within(detail).getByLabelText('要求 3')
    await user.type(third, '新增要求三')
    await user.clear(second)
    await user.type(second, '原要求二（改）')
    await user.click(within(detail).getByRole('button', { name: '删除要求 1' }))

    const note = await within(detail).findByLabelText('人工确认备注')
    await user.type(note, '补充要求')
    await user.click(within(detail).getByRole('button', { name: /提交要求变更/ }))
    await waitFor(() =>
      expect(apiMocks.taskAmend).toHaveBeenCalledWith('u1', {
        requirements: ['原要求二（改）', '新增要求三'],
        expected_revision: 7,
        reason: '补充要求',
      }),
    )
  })

  it('清空原有要求输入后不会静默删除条目，必须明确点删除或填写内容', async () => {
    const user = userEvent.setup()
    renderCenter()
    const detail = await screen.findByLabelText('任务详情')
    const first = await within(detail).findByLabelText('要求 1')
    await user.clear(first)
    await user.click(within(detail).getByRole('button', { name: /提交要求变更/ }))

    expect(apiMocks.taskAmend).not.toHaveBeenCalled()
    const alert = await within(detail).findByRole('alert')
    expect(alert).toHaveTextContent('第 1 条要求内容为空')
    expect(within(detail).getByLabelText('要求 1')).toHaveValue('')

    // 明确点「删除」才允许把原条目从完整列表中移除。
    await user.click(within(detail).getByRole('button', { name: '删除要求 1' }))
    await user.click(within(detail).getByRole('button', { name: /提交要求变更/ }))
    await waitFor(() =>
      expect(apiMocks.taskAmend).toHaveBeenCalledWith('u1', {
        requirements: ['原要求二'],
        expected_revision: 7,
        reason: '用户修改任务要求',
      }),
    )
  })
})
