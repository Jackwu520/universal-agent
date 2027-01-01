import { fireEvent, render, screen, waitFor, within } from '@testing-library/react'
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
    tools: vi.fn(),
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
  isEndpointUnavailable: (err: unknown) => err instanceof mocks.ApiError && err.status === 404,
  // 诊断面板用到的工具态只读辅助（与真实模块同一口径：缺字段显示 unknown）
  TOOL_STATE_KEYS: ['installed', 'allowed', 'started', 'discoverable', 'declared', 'invoked'],
  TOOL_STATE_LABELS: {
    installed: '已安装',
    allowed: '已允许',
    started: '已启动',
    discoverable: '可发现',
    declared: '本请求已声明',
    invoked: '实际调用',
  },
  readToolState: (tool: Record<string, unknown>, key: string) => {
    const fields: Record<string, string[]> = {
      installed: ['installed'],
      allowed: ['allowed'],
      started: ['started'],
      discoverable: ['discoverable'],
      declared: ['declared_in_request', 'declared'],
      invoked: ['invoked', 'called'],
    }
    const value = (fields[key] ?? [])
      .map((field) => tool[field])
      .find((item) => item !== undefined && item !== null)
    if (typeof value === 'boolean') return value ? 'yes' : 'no'
    return value === undefined || value === null ? 'unknown' : String(value)
  },
}))

import { DiagnosticsPanel } from '../src/features/ops/DiagnosticsPanel'
import { OpsCenter } from '../src/features/ops/OpsCenter'
import { SchedulePanel } from '../src/features/ops/SchedulePanel'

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

  it('按计划时区展示，历史接口失败不丢卡片，也不把仅排队或旧记录当执行成功', async () => {
    mocks.api.runtimeInfo.mockResolvedValue({ ...MAIN_RUNTIME, features: { ...MAIN_RUNTIME.features, scheduler: true } })
    mocks.api.triggers.mockRejectedValue(new Error('离线'))
    mocks.api.schedules.mockResolvedValue({ items: [
      { id: 's1', kind: 'schedule', execution_bound: true, payload: { name: '定时报表' }, status: 'active', timezone: 'Asia/Shanghai',
        next_fire_at: '2026-12-18T01:15:00Z', missed_policy: 'catch_up', catch_up_limit: 3,
        last_trigger: { id: 'r', delivery: 'unconfirmed', status: 'pending' } },
      { id: 's2', kind: 'schedule', execution_bound: true, payload: { name: '另一项' }, status: 'paused', timezone: 'UTC',
        next_fire_at: '2026-12-18T12:00:00Z', missed_policy: 'skip', missed_grace_seconds: 15,
        last_trigger: { id: 'q', status: 'processed', detail: 'prompt_queued' } },
      { id: 's3', kind: 'schedule', status: 'completed', history_unavailable: true, last_trigger: null },
    ], total: 3 })
    render(<SchedulePanel />)
    const region = await screen.findByRole('region', { name: '调度' })
    expect(await within(region).findByText('定时报表')).toBeInTheDocument()
    expect(within(region).getByText(/Asia\/Shanghai · 下次 .*09:15:00/)).toBeInTheDocument()
    expect(within(region).getByText(/按顺序补跑最近 3 次/)).toBeInTheDocument()
    expect(within(region).getByText(/已认领，结果待核实，不自动重投/)).toBeInTheDocument()
    expect(within(region).getByText(/UTC · 已暂停，恢复后/)).toBeInTheDocument()
    expect(within(region).getByText(/延迟超过 15 秒则跳过/)).toBeInTheDocument()
    expect(within(region).getByText(/仅已排队，执行结果未知/)).toBeInTheDocument()
    expect(within(region).getByText(/上次回执不可用/)).toBeInTheDocument()
    expect(screen.getByText(/调度历史暂不可用：离线/)).toBeInTheDocument()
  })

  it('定时计划显示待批实例、部分失败与无执行根的历史计划，不提供假恢复', async () => {
    mocks.api.runtimeInfo.mockResolvedValue({ ...MAIN_RUNTIME, features: { ...MAIN_RUNTIME.features, scheduler: true } })
    mocks.api.triggers.mockResolvedValue({ items: [
      { id: 'fire-01', status: 'pending', delivery: 'waiting_approval', fired_at: '2026-06-01T00:00:00Z' },
    ] })
    mocks.api.schedules.mockResolvedValue({ items: [
      { id: 'bound', kind: 'schedule', status: 'active', execution_bound: true,
        last_trigger: { id: 'fire-01', status: 'pending', delivery: 'waiting_approval', delivery_session_id: 's-output' } },
      { id: 'legacy', kind: 'schedule', status: 'paused', execution_bound: false, payload: { name: '旧计划' } },
      { id: 'unknown', kind: 'schedule', status: 'paused', payload: { name: '旧服务计划' } },
      { id: 'partial', kind: 'schedule', status: 'completed',
        last_trigger: { id: 'fire-02', status: 'failed', delivery: 'settled', detail: 'turn_tools_failed' } },
    ], total: 4 })
    render(<SchedulePanel />)
    const region = within(await screen.findByRole('region', { name: '调度' }))
    expect(await region.findByText(/等待本次审批.*fire-01/)).toBeInTheDocument()
    const recent = within(await screen.findByRole('region', { name: '最近发生' }))
    expect(recent.getByText(/等待本次审批.*fire-01/)).toBeInTheDocument()
    expect(region.getByText(/不沿用会话授权/)).toBeInTheDocument()
    expect(region.getByText(/有工具未成功/)).toBeInTheDocument()
    const legacy = within(region.getByText('旧计划').closest('article')!)
    expect(legacy.getByText(/执行目录未绑定/)).toBeInTheDocument()
    expect(legacy.getByRole('button', { name: '恢复' })).toBeDisabled()
    expect(legacy.getByRole('button', { name: '取消' })).toBeEnabled()
    const old = within(region.getByText('旧服务计划').closest('article')!)
    expect(old.getByText(/旧服务未提供目录绑定/)).toBeInTheDocument()
    expect(old.getByText(/已暂停，请检查服务版本/)).toBeInTheDocument()
    const resume = old.getByRole('button', { name: '恢复' })
    expect(resume).toBeDisabled()
    await userEvent.setup().click(resume)
    expect(mocks.api.scheduleAction).not.toHaveBeenCalled()
  })

  it('暂停响应丢失只回查一次，不重发；失权撤下旧计划', async () => {
    const user = userEvent.setup()
    mocks.api.runtimeInfo.mockResolvedValue({ ...MAIN_RUNTIME, features: { ...MAIN_RUNTIME.features, scheduler: true } })
    mocks.api.triggers.mockResolvedValue({ items: [] })
    const plan = { id: 'p', kind: 'schedule', execution_bound: true, payload: { name: '日报' }, status: 'active',
      last_trigger: { id: 't', status: 'processed', detail: 'turn_completed' } }
    mocks.api.schedules.mockResolvedValueOnce({ items: [plan] }).mockResolvedValue({ items: [{ ...plan, status: 'paused' }] })
    mocks.api.scheduleAction.mockRejectedValue(new Error('回执丢失'))
    render(<SchedulePanel />)
    await screen.findByText('日报')
    const region = within(screen.getByRole('region', { name: '调度' }))
    await user.click(region.getByRole('button', { name: '暂停' }))
    await waitFor(() => expect(region.getByRole('button', { name: '恢复' })).toBeEnabled())
    expect(screen.getByText(/操作未确认/)).toBeInTheDocument()
    expect(region.getByText(/会话轮次已完成/)).toBeInTheDocument()
    expect(mocks.api.scheduleAction).toHaveBeenCalledTimes(1)
    expect(mocks.api.schedules).toHaveBeenCalledTimes(2)
    mocks.api.schedules.mockRejectedValue(new mocks.ApiError(403, '设备已撤销'))
    mocks.api.triggers.mockReturnValueOnce(new Promise(() => {}))
    await user.click(screen.getByRole('button', { name: '刷新自动化' }))
    await waitFor(() => expect(screen.queryByText('日报')).not.toBeInTheDocument())
    expect(mocks.api.scheduleAction).toHaveBeenCalledTimes(1)
  })

  it('runtime 接口缺失仍展示独立提醒', async () => {
    mocks.api.runtimeInfo.mockRejectedValue(new mocks.ApiError(404, '旧服务'))
    render(<SchedulePanel />)
    expect(await screen.findByText('每晚复盘')).toBeInTheDocument()
    expect(mocks.api.schedules).not.toHaveBeenCalled()
  })

  it('错号回执不报成功，复查期间筛选和重复写保持锁定', async () => {
    const user = userEvent.setup()
    mocks.api.runtimeInfo.mockResolvedValue({ ...MAIN_RUNTIME, features: { ...MAIN_RUNTIME.features, scheduler: true } })
    mocks.api.triggers.mockResolvedValue({ items: [] })
    const plan = { id: 'p', execution_bound: true, payload: { name: '待核对' }, status: 'active' }
    let finish!: (result: unknown) => void
    mocks.api.schedules.mockResolvedValueOnce({ items: [plan] }).mockReturnValueOnce(new Promise(resolve => { finish = resolve }))
    mocks.api.scheduleAction.mockResolvedValueOnce({ schedule: { id: 'other', status: 'paused' } })
    render(<SchedulePanel />)
    await screen.findByText('待核对')
    const region = within(screen.getByRole('region', { name: '调度' }))
    await user.click(region.getByRole('button', { name: '暂停' }))
    expect(await screen.findByText(/调度编号或状态与回执不符/)).toBeInTheDocument()
    expect(screen.queryByText('调度已暂停')).toBeNull()
    expect(region.getByRole('button', { name: '暂停' })).toBeDisabled()
    expect(screen.getByLabelText('显示已完成')).toBeDisabled()
    finish({ items: [{ ...plan, status: 'paused' }] })
    await waitFor(() => expect(region.getByRole('button', { name: '恢复' })).toBeEnabled())
    expect(mocks.api.scheduleAction).toHaveBeenCalledTimes(1)
  })

  it('焦点和页面恢复同时刷新时合并在途读取，不能吞掉拒权', async () => {
    mocks.api.runtimeInfo.mockResolvedValue({ ...MAIN_RUNTIME, features: { ...MAIN_RUNTIME.features, scheduler: true } })
    mocks.api.triggers.mockResolvedValue({ items: [] })
    let denied!: (reason: unknown) => void
    mocks.api.schedules.mockResolvedValueOnce({ items: [{ id: 'p', payload: { name: '需授权' } }] })
      .mockReturnValueOnce(new Promise((_, reject) => { denied = reject }))
      .mockReturnValue(new Promise(() => {}))
    render(<SchedulePanel />)
    await screen.findByText('需授权')
    fireEvent.focus(window)
    await waitFor(() => expect(mocks.api.schedules).toHaveBeenCalledTimes(2))
    fireEvent(window, new Event('focus'))
    denied(new mocks.ApiError(403, '授权已撤销'))
    expect(await screen.findByText('授权已撤销')).toBeInTheDocument()
    expect(screen.queryByText('需授权')).toBeNull()
    expect(mocks.api.schedules).toHaveBeenCalledTimes(2)
  })

  it('调度对象不可见时先撤卡，核对读取悬挂也不再展示旧名称', async () => {
    const user = userEvent.setup()
    mocks.api.runtimeInfo.mockResolvedValue({ ...MAIN_RUNTIME, features: { ...MAIN_RUNTIME.features, scheduler: true } })
    mocks.api.triggers.mockResolvedValue({ items: [] })
    mocks.api.schedules.mockResolvedValueOnce({ items: [{ id: 'p', status: 'active', payload: { name: '可撤销' } }] })
      .mockReturnValue(new Promise(() => {}))
    mocks.api.scheduleAction.mockRejectedValueOnce(new mocks.ApiError(404, '对象已不可见', { code: 'schedule_not_found' }))
    render(<SchedulePanel />)
    await screen.findByText('可撤销')
    await user.click(within(screen.getByRole('region', { name: '调度' })).getByRole('button', { name: '暂停' }))
    expect(await screen.findByText(/对象已不可见/)).toBeInTheDocument()
    expect(screen.queryByText('可撤销')).toBeNull()
    expect(mocks.api.scheduleAction).toHaveBeenCalledTimes(1)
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

  it('运行与上下文：只留两张卡——运行状态（能力计数与缺项）与当前会话上下文（预算条）', async () => {
    const user = userEvent.setup()
    render(<OpsCenter sessions={[]} currentId="s1" />)
    await screen.findByText('用户偏好中文回答')
    await user.click(screen.getByRole('tab', { name: '运行与上下文' }))
    expect(
      await screen.findByText(
        (_content, node) => node?.tagName === 'SPAN' && node.textContent === '后端 main',
      ),
    ).toBeInTheDocument()
    // 能力计数：MAIN_RUNTIME 20 项里 14 项可用，缺项只列不可用的
    expect(
      await screen.findByText(
        (_content, node) =>
          node?.tagName === 'SPAN' && /14\s*\/\s*20 项能力可用/.test(node.textContent ?? ''),
      ),
    ).toBeInTheDocument()
    expect(screen.getByText('托管作业队列')).toBeInTheDocument()
    expect(screen.queryByText(/工具态/)).not.toBeInTheDocument()
    await waitFor(() => expect(mocks.api.sessionContext).toHaveBeenCalledWith('s1'))
    // 预算细节与会话上下文卡都在
    expect((await screen.findAllByText(/120000/)).length).toBeGreaterThan(0)
    expect(screen.getByRole('region', { name: '当前会话上下文' })).toBeInTheDocument()
    expect(screen.getByText(/有效输入 120k/)).toBeInTheDocument()
    // 工具态六栏 / 任务记忆台账已搬去诊断，运行观测不再请求任务记忆
    expect(mocks.api.tools).not.toHaveBeenCalled()
    expect(mocks.api.sessionTaskMemory).not.toHaveBeenCalled()
  })

  it('诊断：工具态六栏、LLM 预算原始与会话任务记忆明细在诊断面板里', async () => {
    mocks.api.tools.mockResolvedValue([
      {
        name: 'mobile_observe',
        danger: 'low',
        description: '看手机屏幕',
        source: 'mobile',
        installed: true,
        allowed: true,
        started: true,
        discoverable: true,
        declared_in_request: true,
        invoked: true,
      },
    ])
    render(<DiagnosticsPanel sessions={[]} currentId="s1" />)
    expect(await screen.findByText('mobile_observe')).toBeInTheDocument()
    expect(screen.getByText('已安装：yes')).toBeInTheDocument()
    expect(screen.getByText('实际调用：yes')).toBeInTheDocument()
    expect(screen.getByRole('heading', { name: /LLM 预算（原始）/ })).toBeInTheDocument()
    expect((await screen.findAllByText(/上下文窗口 128000/)).length).toBeGreaterThan(0)
    expect((await screen.findAllByText(/任务记忆/)).length).toBeGreaterThan(0)
    await waitFor(() => expect(mocks.api.tools).toHaveBeenCalledWith('s1'))
    await waitFor(() => expect(mocks.api.sessionTaskMemory).toHaveBeenCalledWith('s1'))
    expect(mocks.api.sessionContext).toHaveBeenCalledWith('s1')
  })
})
