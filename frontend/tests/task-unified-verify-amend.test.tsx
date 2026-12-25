import { render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import type { TaskActions, TaskViewRecord } from '../src/core/contracts/types'

const apiMocks = vi.hoisted(() => ({
  getSession: vi.fn(),
  sessionStatus: vi.fn(),
  approvals: vi.fn(),
  tasks: vi.fn(),
  task: vi.fn(),
  taskControl: vi.fn(),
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

function renderCenter() {
  return render(
    <TaskCenter
      sessions={[]}
      currentId="s1"
      onOpenSession={() => undefined}
      onChanged={() => undefined}
      refreshToken={0}
    />,
  )
}

beforeEach(() => {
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
