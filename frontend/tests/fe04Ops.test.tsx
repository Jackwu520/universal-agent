import { render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import type { RuntimeInfo } from '../src/core/contracts/types'

const mocks = vi.hoisted(() => ({
  ApiError: class ApiError extends Error {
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
  },
  api: {
    memories: vi.fn(),
    createMemory: vi.fn(),
    memory: vi.fn(),
    patchMemory: vi.fn(),
    deleteMemory: vi.fn(),
    experiences: vi.fn(),
    createExperience: vi.fn(),
    experience: vi.fn(),
    patchExperience: vi.fn(),
    confirmExperience: vi.fn(),
    rejectExperience: vi.fn(),
    deleteExperience: vi.fn(),
    runtimeInfo: vi.fn(),
    reminders: vi.fn(),
    createReminder: vi.fn(),
    patchReminder: vi.fn(),
    deleteReminder: vi.fn(),
    schedules: vi.fn(),
    schedule: vi.fn(),
    scheduleAction: vi.fn(),
    triggers: vi.fn(),
    scheduleTriggers: vi.fn(),
    eventRules: vi.fn(),
    eventRule: vi.fn(),
    eventRuleAction: vi.fn(),
    eventTriggers: vi.fn(),
    heartbeatStatus: vi.fn(),
    heartbeatTasks: vi.fn(),
    createHeartbeatTask: vi.fn(),
    heartbeatTask: vi.fn(),
    patchHeartbeatTask: vi.fn(),
    heartbeatAction: vi.fn(),
    heartbeatAutonomy: vi.fn(),
    proactiveStatus: vi.fn(),
    proactiveDecisions: vi.fn(),
    proactiveDecision: vi.fn(),
    jobs: vi.fn(),
    cancelJob: vi.fn(),
    sessionContext: vi.fn(),
    sessionTaskMemory: vi.fn(),
  },
}))

vi.mock('../src/core/api/client', () => ({
  api: mocks.api,
  ApiError: mocks.ApiError,
  errorText: (err: unknown) => (err instanceof Error ? err.message : String(err)),
  isFeatureUnavailable: (err: unknown) =>
    err instanceof mocks.ApiError && err.status === 503 && err.code === 'FEATURE_UNAVAILABLE',
}))

import { OpsCenter } from '../src/features/ops/OpsCenter'

const MAIN_RUNTIME: RuntimeInfo = {
  backend: 'main',
  features: {
    tasks: true,
    approvals: true,
    notices_push: true,
    notices_history: true,
    reminders: true,
    memories: true,
    jobs: true,
    managed_jobs: false,
    attachments: true,
    multimodal_send: false,
    subagents: true,
    task_recovery: true,
    event_replay: true,
    heartbeat: false,
    scheduler: false,
    event_rules: false,
    proactive: false,
    task_memory: true,
    context_2_0: true,
    runtime_lifecycle: true,
  },
  llm_budget: {
    context_window: 128000,
    max_output_tokens: 4096,
    safety_margin_tokens: 2048,
    source: 'model',
    enabled: true,
    reason: null,
    effective_input_budget: 120000,
    output_reserve: 4096,
  },
  workspace: '/repo',
  notice_bus: true,
  generated_at: '2026-12-17T10:00:00.000Z',
}

const MEMORY = {
  id: 'm1',
  text: '用户偏好中文回答',
  tags: ['偏好'],
  created: '2026-12-17T10:00:00.000Z',
  updated_at: '2026-12-17T10:05:00.000Z',
  kind: 'preference',
  scope: 'global',
  source: 'user',
  active: true,
}

beforeEach(() => {
  for (const mock of Object.values(mocks.api)) mock.mockReset()
  mocks.api.memories.mockResolvedValue({
    items: [MEMORY],
    total: 1,
    limit: 100,
    next_cursor: null,
    scopes: ['global', 'workspace'],
    persistent: true,
    storage: 'memory_file',
    include_inactive_applies: false,
  })
  mocks.api.experiences.mockResolvedValue({
    items: [],
    total: 0,
    limit: 100,
    next_cursor: null,
    scopes: ['workspace'],
  })
  mocks.api.runtimeInfo.mockResolvedValue(MAIN_RUNTIME)
  mocks.api.reminders.mockResolvedValue({
    items: [
      {
        id: 'r1',
        text: '每晚复盘',
        kind: 'recurring',
        due_at: '2026-12-18T13:00:00.000Z',
        created_at: '2026-12-17T10:00:00.000Z',
        interval_seconds: 86400,
        done: false,
        fire_count: 2,
      },
    ],
    count: 1,
    now: '2026-12-17T10:00:00.000Z',
    persistent: true,
  })
  mocks.api.jobs.mockResolvedValue({
    items: [],
    count: 0,
    available: true,
    persistent: false,
    managed_jobs_available: false,
    note: '只读执行注册表',
  })
  mocks.api.sessionContext.mockResolvedValue({
    session_id: 's1',
    context_2_0: true,
    context_dynamic: true,
    context_recall: true,
    budgets: {
      task_state_core_chars: 1000,
      task_state_dynamic_chars: 1000,
      lightweight_task_ttl_turns: 3,
      conservative_window_tokens: 32000,
    },
    token_guard: { enabled: true, context_window: 128000 },
    compactions: [],
    trims: [],
    diagnostics: [],
  })
  mocks.api.sessionTaskMemory.mockResolvedValue({
    session_id: 's1',
    context_2_0: true,
    current_task_id: null,
    active: [],
    records: [],
    lifecycle: [],
  })
})

describe('OpsCenter（统一操作台）', () => {
  it('默认展示记忆列表（只读/受限写入来自后端），可筛选与查看详情', async () => {
    const user = userEvent.setup()
    render(<OpsCenter sessions={[]} currentId={null} />)
    expect(await screen.findByText('用户偏好中文回答')).toBeInTheDocument()
    expect(mocks.api.memories).toHaveBeenCalledWith({
      kind: undefined,
      scope: undefined,
      q: undefined,
      limit: 100,
      cursor: undefined,
    })
    const scopeSelect = screen.getByLabelText('记忆作用域筛选')
    expect(within(scopeSelect).getByRole('option', { name: 'workspace' })).toBeInTheDocument()
    await user.selectOptions(scopeSelect, 'workspace')
    await waitFor(() =>
      expect(mocks.api.memories).toHaveBeenLastCalledWith(
        expect.objectContaining({ scope: 'workspace' }),
      ),
    )
  })

  it('作用域越权（403 MEMORY_SCOPE_FORBIDDEN）如实提示可见作用域，不伪造数据', async () => {
    mocks.api.memories.mockRejectedValue(
      new mocks.ApiError(403, '作用域越权', {
        code: 'MEMORY_SCOPE_FORBIDDEN',
        message: '作用域越权',
        visible_scopes: ['global', 'workspace'],
      }),
    )
    render(<OpsCenter sessions={[]} currentId={null} />)
    expect(await screen.findByText(/作用域不在当前可见范围/)).toBeInTheDocument()
    expect(screen.getByText(/global, workspace/)).toBeInTheDocument()
  })

  it('调度与提醒：旧后端（main）缺失 UA-2 能力时如实降级显示不可用，提醒仍可用', async () => {
    const user = userEvent.setup()
    render(<OpsCenter sessions={[]} currentId={null} />)
    await screen.findByText('用户偏好中文回答')
    await user.click(screen.getByRole('tab', { name: '调度与提醒' }))
    expect(await screen.findByText('每晚复盘')).toBeInTheDocument()
    expect((await screen.findAllByText(/统一调度引擎/)).length).toBeGreaterThan(0)
    expect(screen.getByText(/事件触发规则/)).toBeInTheDocument()
    expect((await screen.findAllByText(/心跳长期任务/)).length).toBeGreaterThan(0)
    expect((await screen.findAllByText(/主动服务/)).length).toBeGreaterThan(0)
    // 旧后端不请求 UA-2 专属端点（不伪造、不探测失败）
    expect(mocks.api.schedules).not.toHaveBeenCalled()
    expect(mocks.api.heartbeatStatus).not.toHaveBeenCalled()
    expect(mocks.api.proactiveStatus).not.toHaveBeenCalled()
  })

  it('后台作业：显示只读执行注册表与 JobManager 未装配的如实说明', async () => {
    const user = userEvent.setup()
    render(<OpsCenter sessions={[]} currentId={null} />)
    await screen.findByText('用户偏好中文回答')
    await user.click(screen.getByRole('tab', { name: '后台作业' }))
    expect(await screen.findByText(/共 0 个作业/)).toBeInTheDocument()
    expect(screen.getByText(/JobManager 托管任务队列尚未装配/)).toBeInTheDocument()
    expect(screen.getByText(/作业句柄不持久化/)).toBeInTheDocument()
  })

  it('运行与上下文：展示后端能力矩阵、LLM 预算与会话上下文', async () => {
    const user = userEvent.setup()
    render(<OpsCenter sessions={[]} currentId="s1" />)
    await screen.findByText('用户偏好中文回答')
    await user.click(screen.getByRole('tab', { name: '运行与上下文' }))
    expect(
      await screen.findByText(
        (_content, node) => node?.tagName === 'SPAN' && node.textContent === '后端 main',
      ),
    ).toBeInTheDocument()
    expect((await screen.findAllByText(/120000/)).length).toBeGreaterThan(0)
    await waitFor(() => expect(mocks.api.sessionContext).toHaveBeenCalledWith('s1'))
    expect((await screen.findAllByText(/会话上下文/)).length).toBeGreaterThan(0)
    expect(mocks.api.sessionTaskMemory).toHaveBeenCalledWith('s1')
  })
})
