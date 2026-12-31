import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import type { ApprovalRequest, SessionDetail, SessionMeta } from '../src/core/contracts/types'

const apiMocks = vi.hoisted(() => ({
  health: vi.fn(),
  listSessions: vi.fn(),
  createSession: vi.fn(),
  getSession: vi.fn(),
  sessionStatus: vi.fn(),
  steer: vi.fn(),
  inject: vi.fn(),
  confirmCompletion: vi.fn(),
  renameSession: vi.fn(),
  deleteSession: vi.fn(),
  cancel: vi.fn(),
  approvals: vi.fn(),
  approvalRecords: vi.fn(),
  decideRecord: vi.fn(),
  decide: vi.fn(),
  questions: vi.fn(),
  answerQuestion: vi.fn(),
  tools: vi.fn(),
  worlds: vi.fn(),
  settings: vi.fn(),
  patchSettings: vi.fn(),
  usage: vi.fn(),
  setWorld: vi.fn(),
  skills: vi.fn(),
  skillErrors: vi.fn(),
  extensions: vi.fn(),
  workspaces: vi.fn(),
  switchWorkspace: vi.fn(),
  tree: vi.fn(),
  file: vi.fn(),
  runtimeInfo: vi.fn(),
  noticesHistory: vi.fn(),
  ackNotices: vi.fn(),
  tasks: vi.fn(),
  task: vi.fn(),
  subagents: vi.fn(),
  memories: vi.fn(),
  sessionContext: vi.fn(),
  sessionTaskMemory: vi.fn(),
}))

const streamMocks = vi.hoisted(() => ({
  streamTurn: vi.fn(),
  streamNotices: vi.fn(),
  streamSessionEvents: vi.fn(),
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
    OFFLINE_HINT: '连不上后端',
    errorText: (err: unknown) => (err instanceof Error ? err.message : String(err)),
    toApiError: vi.fn(),
  }
})

vi.mock('../src/core/api/stream', () => ({
  streamTurn: streamMocks.streamTurn,
  streamNotices: streamMocks.streamNotices,
  streamSessionEvents: streamMocks.streamSessionEvents,
  sendMessage: vi.fn(),
  readSSE: vi.fn(),
}))

import { ApiError } from '../src/core/api/client'
import App from '../src/app/App'

const TS = '2026-12-17T10:00:00.000Z'

const META: SessionMeta = {
  session_id: 's1',
  title: '前端联调',
  created: '2026-12-17T12:00:00.000Z',
  cwd: null,
  parent_session: null,
  format_version: 1,
}

function emptyDetail(): SessionDetail {
  return {
    meta: META,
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
  }
}

function approval(overrides: Partial<ApprovalRequest> = {}): ApprovalRequest {
  return {
    tool_call_id: 'call_1',
    tool: 'shell',
    danger: 'exec',
    reason: 'mode=ask exec tool needs approval',
    arguments: { command: 'ls' },
    must_confirm: false,
    rememberable: true,
    rememberable_known: true,
    ...overrides,
  }
}

function stubMedia(): void {
  vi.stubGlobal(
    'matchMedia',
    vi.fn((query: string) => ({
      matches: false,
      media: query,
      addEventListener: vi.fn(),
      removeEventListener: vi.fn(),
      addListener: vi.fn(),
      removeListener: vi.fn(),
    })),
  )
}

function expectAskPermission(): void {
  // 工作台输入台里的权限档位是紧凑下拉（slim select），不再是一排单选按钮。
  expect(screen.getByRole('combobox', { name: '操作权限' })).toHaveValue('ask')
}

beforeEach(() => {
  for (const mock of Object.values(apiMocks)) mock.mockReset()
  streamMocks.streamTurn.mockReset()
  streamMocks.streamNotices.mockReset()
  streamMocks.streamSessionEvents.mockReset()
  localStorage.clear()

  stubMedia()
  apiMocks.listSessions.mockResolvedValue([META])
  apiMocks.getSession.mockResolvedValue(emptyDetail())
  apiMocks.approvals.mockResolvedValue([])
  apiMocks.questions.mockResolvedValue([])
  apiMocks.settings.mockResolvedValue({
    base_url: 'http://127.0.0.1:1/v1',
    api_key_masked: 'sk-***',
    api_key_set: true,
    api_key_len: 10,
    model: 'deepseek-v4.1-flash',
    provider: 'opencode-go',
    session_header: '',
    usage_schema: 'openai',
    timeout: 60,
    max_tokens: 4096,
    images: false,
    media_max_image_bytes: 5 * 1024 * 1024,
    media_max_video_bytes: 100 * 1024 * 1024,
    media_max_video_frames: 6,
    config_path: '/tmp/settings.json',
  })
  apiMocks.workspaces.mockResolvedValue({
    current: '/repo',
    options: [{ path: '/repo', name: 'repo', current: true, exists: true }],
  })
  apiMocks.tree.mockResolvedValue({ path: '.', entries: [] })
  apiMocks.runtimeInfo.mockResolvedValue({
    backend: 'main',
    workspace: '/repo',
    notice_bus: true,
    generated_at: TS,
    llm_budget: null,
    features: {},
  })
  apiMocks.noticesHistory.mockResolvedValue({
    items: [],
    last_id: 0,
    ack_id: 0,
    unread: 0,
    persistent: false,
  })
  apiMocks.ackNotices.mockResolvedValue({ acked: 0, last_id: 0, unread: 0 })
  apiMocks.skills.mockResolvedValue([])
  apiMocks.skillErrors.mockResolvedValue([])
  apiMocks.extensions.mockResolvedValue({
    external_tools_enabled: false,
    admin_gate: false,
    skills: [],
    mcp_servers: [],
  })
  apiMocks.worlds.mockResolvedValue([])
  apiMocks.tasks.mockResolvedValue({
    items: [],
    total: 0,
    scanned: 1,
    truncated: false,
    errors: 0,
    next_cursor: null,
  })
  apiMocks.memories.mockResolvedValue({
    items: [],
    total: 0,
    limit: 100,
    next_cursor: null,
    scopes: ['global', 'workspace'],
    persistent: true,
  })
  streamMocks.streamNotices.mockImplementation(() => new Promise(() => undefined))
  vi.stubGlobal(
    'fetch',
    vi.fn(async (url: string) => {
      if (url === '/api/home/status') {
        return { ok: true, status: 200, json: async () => ({ home_world: { enabled: false } }) }
      }
      return { ok: false, status: 404, statusText: 'Not Found', text: async () => '' }
    }),
  )
})

describe('T07 共享决定与精确重查', () => {
  const item = approval({ id: 'apr_1', session_id: 's1', version: 7, status: 'pending',
    requested_at: TS, server_now: TS, timeout_at: '2026-12-17T10:03:00.000Z',
    risk: 'high', source_member: '本机助手', execution_root: '/repo', task_id: 't1' })

  beforeEach(() => {
    window.history.replaceState({}, '', '/?session=s1&permission=ask')
    apiMocks.approvals.mockResolvedValue([item])
  })

  it('慢会话读取期间合并多个轮询，不因新 tick 丢弃待办或拒权', async () => {
    const intervals = vi.spyOn(window, 'setInterval')
    let first!: (rows: ApprovalRequest[]) => void
    let reject!: (error: Error) => void
    apiMocks.approvals.mockReturnValueOnce(new Promise(resolve => { first = resolve }))
      .mockReturnValueOnce(new Promise((_, fail) => { reject = fail }))
    try {
      render(<App />)
      await waitFor(() => expect(apiMocks.approvals).toHaveBeenCalledTimes(1))
      const ticks = intervals.mock.calls.filter(([, delay]) => delay === 3000).map(([callback]) => callback)
      expect(ticks.length).toBeGreaterThan(0)
      const tick = () => { for (const fn of ticks) if (typeof fn === 'function') fn() }
      await act(async () => { tick(); tick() })
      expect(apiMocks.approvals).toHaveBeenCalledTimes(1)
      await act(async () => first([item]))
      expect(await screen.findByText('/repo', { selector: 'code' })).toBeInTheDocument()
      await act(async () => { tick(); tick(); tick() })
      expect(apiMocks.approvals).toHaveBeenCalledTimes(2)
      await act(async () => reject(new ApiError(403, '不可见')))
      expect(screen.queryByRole('dialog')).toBeNull()
      expect(apiMocks.decideRecord).not.toHaveBeenCalled()
    } finally {
      intervals.mockRestore()
    }
  })

  it('审批中心失权撤销会话旧快照，拒绝前发起的迟到轮询也不能重新打开', async () => {
    let stale!: (rows: ApprovalRequest[]) => void
    apiMocks.approvals.mockResolvedValueOnce([item]).mockReturnValueOnce(new Promise(resolve => { stale = resolve }))
    apiMocks.approvalRecords.mockRejectedValueOnce(new ApiError(403, '受限'))
    render(<App />)
    const browse = await screen.findByText('查看全部审批')
    act(() => streamMocks.streamNotices.mock.calls[0][0].onFrame({
      type: 'task/approval-requested', data: { session_id: 's1', tool_call_id: 'call_1' },
    }))
    await waitFor(() => expect(apiMocks.approvals).toHaveBeenCalledTimes(2))
    fireEvent.click(browse)
    await screen.findByText(/此入口需要本机管理权限/)
    fireEvent.click(within(screen.getByRole('dialog')).getByText('关闭'))
    await act(async () => stale([item]))
    expect(screen.queryByRole('dialog')).toBeNull()
    expect(screen.queryByText('本机助手')).toBeNull()
    expect(apiMocks.decideRecord).not.toHaveBeenCalled()
  })

  it('关闭审批中心不能屏蔽已经发出的读取返回的 403', async () => {
    let reject!: (error: Error) => void
    apiMocks.approvalRecords.mockReturnValueOnce(new Promise((_, fail) => { reject = fail }))
    render(<App />)
    fireEvent.click(await screen.findByText('查看全部审批'))
    await waitFor(() => expect(apiMocks.approvalRecords).toHaveBeenCalledTimes(1))
    fireEvent.click(within(screen.getByRole('dialog')).getByText('关闭'))
    expect(screen.getByText('本机助手')).toBeInTheDocument()
    await act(async () => reject(new ApiError(403, '已失权')))
    expect(screen.queryByRole('dialog')).toBeNull()
    expect(screen.queryByText('本机助手')).toBeNull()
    expect(apiMocks.decideRecord).not.toHaveBeenCalled()
  })

  it('精确核对对象不再可见时撤掉两处参数且不允许旧协议同号重发', async () => {
    apiMocks.decideRecord.mockRejectedValueOnce(new ApiError(0, '丢包'))
    apiMocks.approvalRecords.mockRejectedValueOnce(new ApiError(404, '不可见')).mockResolvedValue([item])
    render(<App />)
    fireEvent.click(await screen.findByText('允许'))
    await screen.findByText(/尚未确认 apr_1/)
    expect(screen.queryByRole('dialog')).toBeNull()
    apiMocks.approvals.mockResolvedValue([approval({ id: 'apr_1' })])
    act(() => streamMocks.streamNotices.mock.calls[0][0].onFrame({
      type: 'task/approval-requested', data: { session_id: 's1', tool_call_id: 'call_1' },
    }))
    await waitFor(() => expect(apiMocks.approvals).toHaveBeenCalledTimes(2))
    fireEvent.click(screen.getByRole('button', { name: '审批中心' }))
    await screen.findByText('当前没有待审批请求。')
    expect(screen.getByText('重新核对')).toBeEnabled()
    expect(screen.queryByText('本机助手')).toBeNull()
    expect(apiMocks.decideRecord).toHaveBeenCalledTimes(1)
    expect(apiMocks.decide).not.toHaveBeenCalled()
  })

  it('旧协议主键错号不升级；回查悬挂和失败都不能补写，唯一原对象确认后可人工决定', async () => {
    const legacy = approval({ id: 'legacy' })
    let reject!: (error: Error) => void
    apiMocks.approvals.mockResolvedValueOnce([legacy])
      .mockReturnValueOnce(new Promise((_, fail) => { reject = fail })).mockResolvedValue([legacy])
    apiMocks.decide.mockResolvedValueOnce({ resolved: true, approval_id: 'other' }).mockResolvedValueOnce({ resolved: true })
    render(<App />)
    fireEvent.click(await screen.findByText('本会话全部允许'))
    await screen.findByText(/正在核对审批结果/)
    expect(screen.getByText('允许')).toBeDisabled()
    await act(async () => reject(new ApiError(503, '不可用')))
    expect(screen.getByText('拒绝')).toBeDisabled()
    expectAskPermission()
    fireEvent.click(screen.getByText('重新核对'))
    await waitFor(() => expect(screen.getByText('拒绝')).toBeEnabled())
    expect(apiMocks.decide).toHaveBeenCalledTimes(1)
    fireEvent.click(screen.getByText('拒绝'))
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull())
    expect(apiMocks.decide).toHaveBeenNthCalledWith(2, 's1', 'legacy', false, undefined)
    expectAskPermission()
  })

  it('旧协议过期项直接退队，展示中到期时也不等待下一轮 GET', async () => {
    apiMocks.approvals.mockImplementationOnce(async () => [
      approval({ id: 'old', reason: '已经失效', timeout_at: new Date(Date.now() - 1000).toISOString() }),
      approval({ id: 'soon', reason: '马上过期', timeout_at: new Date(Date.now() + 400).toISOString() }),
      approval({ id: 'next', reason: '下一项' }),
    ]).mockReturnValue(new Promise(() => undefined))
    render(<App />)
    await screen.findByText('马上过期')
    expect(screen.queryByText('已经失效')).toBeNull()
    act(() => streamMocks.streamNotices.mock.calls[0][0].onFrame({
      type: 'task/approval-requested', data: { session_id: 's1', tool_call_id: 'call_1' },
    }))
    await waitFor(() => expect(apiMocks.approvals).toHaveBeenCalledTimes(2))
    await screen.findByText('下一项')
    expect(screen.getByText('允许')).toBeEnabled()
    expect(apiMocks.decide).not.toHaveBeenCalled()
  })

  it('当前会话和中心同一记录共享在途锁，自动档不代为决定', async () => {
    window.history.replaceState({}, '', '/?session=s1&permission=allow')
    let finish!: (value: unknown) => void
    apiMocks.decideRecord.mockReturnValue(new Promise(resolve => { finish = resolve }))
    apiMocks.approvalRecords.mockResolvedValue([item])
    render(<App />)
    const dialog = within(await screen.findByRole('dialog'))
    expect(apiMocks.decideRecord).not.toHaveBeenCalled()
    const allow = dialog.getByText('允许')
    fireEvent.click(allow)
    fireEvent.click(allow)
    fireEvent.click(dialog.getByText('查看全部审批'))
    fireEvent.click(await screen.findByRole('button', { name: /本机助手/ }))
    expect(screen.getByText('允许')).toBeDisabled()
    expect(screen.getByText('拒绝')).toBeDisabled()
    fireEvent.click(screen.getByText('拒绝'))
    await act(async () => finish({ resolved: true, approval_id: 'apr_1' }))
    await screen.findByText(/服务器已记录：已批准/)
    expect(apiMocks.decideRecord).toHaveBeenCalledTimes(1)
    expect(apiMocks.decideRecord).toHaveBeenCalledWith('apr_1', 7, true)
    expect(apiMocks.decide).not.toHaveBeenCalled()
  })

  it.each([new ApiError(409, '已处理'), new ApiError(200, '不是 JSON'), new ApiError(0, '丢包'),
    { resolved: true, approval_id: 'wrong' }, { resolved: false, approval_id: 'apr_1' },
  ])('非同号成功回执只查原记录，呈现另一端的真实决定，权限不提升 %o', async response => {
    if (response instanceof Error) apiMocks.decideRecord.mockRejectedValueOnce(response)
    else apiMocks.decideRecord.mockResolvedValueOnce(response)
    apiMocks.approvalRecords.mockResolvedValue([{ ...item, status: 'rejected' }])
    render(<App />)
    fireEvent.click(await screen.findByText('本会话全部允许'))
    expect(await screen.findByText(/回查结果：已拒绝/)).toBeInTheDocument()
    expect(screen.queryByRole('dialog')).toBeNull()
    expect(apiMocks.approvalRecords).toHaveBeenCalledWith('apr_1')
    expect(apiMocks.decideRecord).toHaveBeenCalledTimes(1)
    expect(apiMocks.decide).not.toHaveBeenCalled()
    expectAskPermission()
  })

  it.each([[], [{ ...item, version: 8 }], [{ ...item, id: 'apr_2' }], [{ ...item, session_id: 's2' }],
    [{ ...item, server_now: item.timeout_at }], [item, item],
  ].map(rows => ({ rows })))('回查歧义时锁定，仅同号同版本仍有效才可再次人工决定 $rows', async ({ rows }) => {
    apiMocks.decideRecord.mockRejectedValueOnce(new ApiError(0, '超时')).mockResolvedValueOnce({ resolved: true, approval_id: 'apr_1' })
    apiMocks.approvalRecords.mockResolvedValueOnce(rows).mockResolvedValueOnce([item])
    render(<App />)
    fireEvent.click(await screen.findByText('允许'))
    const retry = await screen.findByText('重新核对')
    expect(screen.getByText('允许')).toBeDisabled()
    expect(screen.getByText('拒绝')).toBeDisabled()
    fireEvent.click(retry)
    await screen.findByText(/仍待审批，请重新核对后手动决定/)
    expect(apiMocks.decideRecord).toHaveBeenCalledTimes(1)
    expect(apiMocks.approvalRecords.mock.calls).toEqual([['apr_1'], ['apr_1']])
    fireEvent.click(screen.getByText('拒绝'))
    await screen.findByText(/服务器已记录：已拒绝/)
    expect(apiMocks.decideRecord).toHaveBeenNthCalledWith(2, 'apr_1', 7, false)
    expectAskPermission()
  })
})

describe('B4 审批 decide 失败恢复、权威重查与防重复（12-03）', () => {
  it('明确提交失败时保留审批项与权限档位，并展示错误', async () => {
    window.history.replaceState({}, '', '/?session=s1&permission=ask')
    apiMocks.approvals.mockResolvedValue([approval()])
    apiMocks.decide.mockRejectedValue(new ApiError(400, '审批提交失败'))

    render(<App />)
    const dialog = await screen.findByRole('dialog')
    fireEvent.click(within(dialog).getByRole('button', { name: '本会话全部允许' }))

    await waitFor(() =>
      expect(apiMocks.decide).toHaveBeenCalledWith(
        's1',
        'call_1',
        true,
        'allowed for session',
      ),
    )
    const alert = await screen.findByRole('alert')
    expect(alert).toHaveTextContent('审批提交失败')
    // 提交失败：审批项仍在弹窗里，权限档位不得被放宽
    expect(screen.getByRole('dialog')).toBeInTheDocument()
    expect(within(screen.getByRole('dialog')).getByText('需要确认工具调用')).toBeInTheDocument()
    expectAskPermission()
    expect(apiMocks.decide).toHaveBeenCalledTimes(1)
  })

  it('提交成功后才移除审批并应用本会话允许档位', async () => {
    window.history.replaceState({}, '', '/?session=s1&permission=ask')
    apiMocks.approvals.mockResolvedValue([approval()])
    apiMocks.decide.mockResolvedValue({ resolved: true })

    render(<App />)
    const dialog = await screen.findByRole('dialog')
    fireEvent.click(within(dialog).getByRole('button', { name: '本会话全部允许' }))

    await waitFor(() =>
      expect(apiMocks.decide).toHaveBeenCalledWith(
        's1',
        'call_1',
        true,
        'allowed for session',
      ),
    )
    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument())
    expect(screen.getByRole('combobox', { name: '操作权限' })).toHaveValue('allow')
  })

  it('单次允许成功但不放宽权限档位', async () => {
    window.history.replaceState({}, '', '/?session=s1&permission=ask')
    apiMocks.approvals.mockResolvedValue([approval()])
    apiMocks.decide.mockResolvedValue({ resolved: true })

    render(<App />)
    const dialog = await screen.findByRole('dialog')
    fireEvent.click(within(dialog).getByRole('button', { name: '允许' }))

    await waitFor(() =>
      expect(apiMocks.decide).toHaveBeenCalledWith('s1', 'call_1', true, undefined),
    )
    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument())
    expectAskPermission()
  })

  it('stale 409 失败时状态不前进且保留审批与错误提示', async () => {
    window.history.replaceState({}, '', '/?session=s1&permission=ask')
    apiMocks.approvals.mockResolvedValue([approval()])
    apiMocks.decide.mockRejectedValue(new ApiError(409, '审批已过期或已被处理'))

    render(<App />)
    const dialog = await screen.findByRole('dialog')
    fireEvent.click(within(dialog).getByRole('button', { name: '本会话全部允许' }))

    await waitFor(() =>
      expect(apiMocks.decide).toHaveBeenCalledWith(
        's1',
        'call_1',
        true,
        'allowed for session',
      ),
    )
    const alert = await screen.findByRole('alert')
    expect(alert).toHaveTextContent('审批已过期或已被处理')
    expect(screen.getByRole('dialog')).toBeInTheDocument()
    expectAskPermission()
  })

  it('返回 resolved=false 时不静默生效，也不放宽权限档位', async () => {
    window.history.replaceState({}, '', '/?session=s1&permission=ask')
    apiMocks.approvals.mockResolvedValue([approval()])
    apiMocks.decide.mockResolvedValue({ resolved: false })

    render(<App />)
    const dialog = await screen.findByRole('dialog')
    fireEvent.click(within(dialog).getByRole('button', { name: '本会话全部允许' }))

    await waitFor(() =>
      expect(apiMocks.decide).toHaveBeenCalledWith(
        's1',
        'call_1',
        true,
        'allowed for session',
      ),
    )
    const alert = await screen.findByRole('alert')
    expect(alert).toHaveTextContent('审批未生效')
    // 后端未确认：不放宽档位；权威列表重新查询后仍未解决则保留审批项
    expect(screen.getByRole('dialog')).toBeInTheDocument()
    expectAskPermission()
    expect(apiMocks.approvals.mock.calls.length).toBeGreaterThanOrEqual(2)
  })

  it('超时/断网等结果不确定时重新查询权威状态，不盲目放宽权限', async () => {
    window.history.replaceState({}, '', '/?session=s1&permission=ask')
    let pending = [approval()]
    apiMocks.approvals.mockImplementation(async () => pending)
    apiMocks.decide.mockImplementation(async () => {
      // 响应丢失但服务端实际已处理：权威列表不再包含该审批
      pending = []
      throw new ApiError(0, '连不上后端')
    })

    render(<App />)
    const dialog = await screen.findByRole('dialog')
    fireEvent.click(within(dialog).getByRole('button', { name: '本会话全部允许' }))

    await waitFor(() =>
      expect(apiMocks.decide).toHaveBeenCalledWith(
        's1',
        'call_1',
        true,
        'allowed for session',
      ),
    )
    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument())
    // 重新查询了权威审批列表（初始轮询 1 次 + 失败后重查）
    expect(apiMocks.approvals.mock.calls.length).toBeGreaterThanOrEqual(2)
    expect(await screen.findByRole('alert')).toHaveTextContent('连不上后端')
    expectAskPermission()
  })

  it('超时重查失败时保留原审批项，允许用户重试', async () => {
    window.history.replaceState({}, '', '/?session=s1&permission=ask')
    apiMocks.approvals.mockResolvedValue([approval()])
    apiMocks.decide.mockRejectedValueOnce(new ApiError(504, '网关超时'))
    apiMocks.decide.mockResolvedValueOnce({ resolved: true })

    render(<App />)
    const firstDialog = await screen.findByRole('dialog')
    fireEvent.click(within(firstDialog).getByRole('button', { name: '允许' }))

    await waitFor(() =>
      expect(apiMocks.decide).toHaveBeenCalledWith('s1', 'call_1', true, undefined),
    )
    expect(await screen.findByRole('alert')).toHaveTextContent('网关超时')
    const retryDialog = screen.getByRole('dialog')
    expect(retryDialog).toBeInTheDocument()
    expectAskPermission()

    fireEvent.click(within(retryDialog).getByRole('button', { name: '允许' }))
    await waitFor(() => expect(apiMocks.decide).toHaveBeenCalledTimes(2))
    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument())
  })

  it('连续重复点击只发出一次审批请求', async () => {
    window.history.replaceState({}, '', '/?session=s1&permission=ask')
    apiMocks.approvals.mockResolvedValue([approval()])
    let resolveDecide: ((value: { resolved: boolean }) => void) | null = null
    apiMocks.decide.mockImplementation(
      () =>
        new Promise<{ resolved: boolean }>((resolve) => {
          resolveDecide = resolve
        }),
    )

    render(<App />)
    const dialog = await screen.findByRole('dialog')
    const allow = within(dialog).getByRole('button', { name: '允许' })
    fireEvent.click(allow)
    fireEvent.click(allow)

    await waitFor(() => expect(apiMocks.decide).toHaveBeenCalledTimes(1))
    expect(screen.getByRole('dialog')).toBeInTheDocument()

    resolveDecide!({ resolved: true })
    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument())
    expect(apiMocks.decide).toHaveBeenCalledTimes(1)
  })

  it.each([
    ['undefined（如 204 空响应）', undefined],
    ['null', null],
    ['空对象', {}],
  ])('不确定响应 %s 不视为审批成功：保留审批与权限档位并重新查询', async (_label, payload) => {
    window.history.replaceState({}, '', '/?session=s1&permission=ask')
    apiMocks.approvals.mockResolvedValue([approval()])
    apiMocks.decide.mockResolvedValue(payload)

    render(<App />)
    const dialog = await screen.findByRole('dialog')
    fireEvent.click(within(dialog).getByRole('button', { name: '本会话全部允许' }))

    await waitFor(() =>
      expect(apiMocks.decide).toHaveBeenCalledWith(
        's1',
        'call_1',
        true,
        'allowed for session',
      ),
    )
    const alert = await screen.findByRole('alert')
    expect(alert).toHaveTextContent('审批未生效')
    // 后端未明确 resolved===true：审批项保留、权限档位不放宽，并已重查权威列表
    expect(screen.getByRole('dialog')).toBeInTheDocument()
    expect(within(screen.getByRole('dialog')).getByText('需要确认工具调用')).toBeInTheDocument()
    expectAskPermission()
    expect(apiMocks.approvals.mock.calls.length).toBeGreaterThanOrEqual(2)
  })

  it('旧轮询快照迟到返回时不会把已处理的审批重新写回', async () => {
    window.history.replaceState({}, '', '/?session=s1&permission=ask')
    let onFrame: ((frame: { type: string; data?: Record<string, unknown> }) => void) | null = null
    streamMocks.streamNotices.mockImplementation(
      (opts: { onFrame?: (frame: { type: string; data?: Record<string, unknown> }) => void }) => {
        onFrame = opts.onFrame ?? null
        return new Promise(() => undefined)
      },
    )
    let poll = 0
    let resolveStale: ((value: ApprovalRequest[]) => void) | null = null
    apiMocks.approvals.mockImplementation(() => {
      poll += 1
      if (poll === 1) return Promise.resolve([approval()])
      return new Promise<ApprovalRequest[]>((resolve) => {
        resolveStale = resolve
      })
    })
    apiMocks.decide.mockResolvedValue({ resolved: true })

    render(<App />)
    const dialog = await screen.findByRole('dialog')
    await waitFor(() => expect(onFrame).not.toBeNull())

    // 审批推送触发下一轮轮询；该轮拿到的仍是包含此审批的旧快照（响应被挂起）
    act(() => {
      onFrame!({
        type: 'task/approval-requested',
        data: { session_id: 's1', tool_call_id: 'call_1', tool: 'shell' },
      })
    })
    await waitFor(() => expect(resolveStale).not.toBeNull())

    // 用户已处理该审批且后端明确确认成功
    fireEvent.click(within(dialog).getByRole('button', { name: '允许' }))
    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument())

    // 旧轮询快照迟到返回：不得把已经处理掉的审批重新写回界面
    await act(async () => {
      resolveStale!([approval()])
    })
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument()
  })

  it('自动批准只有 resolved===true 才移除审批项，不确定响应保留审批项', async () => {
    window.history.replaceState({}, '', '/?session=s1&permission=allow')
    apiMocks.approvals.mockResolvedValue([approval()])
    let resolveDecide: ((value: unknown) => void) | null = null
    apiMocks.decide.mockImplementation(
      () =>
        new Promise<unknown>((resolve) => {
          resolveDecide = resolve
        }),
    )

    render(<App />)
    await waitFor(() =>
      expect(apiMocks.decide).toHaveBeenCalledWith(
        's1',
        'call_1',
        true,
        'allowed by permission=allow',
      ),
    )
    await act(async () => {
      resolveDecide!({})
    })
    // 响应缺少 resolved===true：不得本地删除审批项，界面保留等待重新查询
    const dialog = screen.getByRole('dialog')
    expect(within(dialog).getByText('需要确认工具调用')).toBeInTheDocument()
  })
})
