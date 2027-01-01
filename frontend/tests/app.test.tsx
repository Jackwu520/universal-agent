import { useEffect } from 'react'
import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import type {
  ApprovalRequest,
  InboxNotification,
  SessionDetail,
  SessionEvent,
  SessionMeta,
  SettingsView,
  StreamFrame,
  TaskViewRecord,
} from '../src/core/contracts/types'

const apiMocks = vi.hoisted(() => ({
  health: vi.fn(),
  identity: vi.fn(),
  pairDevice: vi.fn(),
  groupResources: vi.fn().mockRejectedValue(new Error('监控样本暂不可用')),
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
  setSessionWorkspace: vi.fn(),
  switchWorkspace: vi.fn(),
  setSessionWorkspace: vi.fn(),
  tree: vi.fn(),
  file: vi.fn(),
  // FE-04 新增产品接口层方法（App 挂载/任务中心/操作台/通知中心会用到）
  runtimeInfo: vi.fn(),
  noticesHistory: vi.fn(),
  notifications: vi.fn(),
  markNotificationRead: vi.fn(),
  ackNotices: vi.fn(),
  tasks: vi.fn(),
  schedules: vi.fn(),
  scheduleAction: vi.fn(),
  updateStatus: vi.fn(),
  task: vi.fn(),
  taskVerify: vi.fn(),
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

const RUNTIME_INFO = {
  backend: 'main',
  workspace: '/repo',
  notice_bus: true,
  generated_at: '2026-12-17T10:00:00.000Z',
  llm_budget: null,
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
    multimodal_send: true,
    subagents: true,
    task_recovery: true,
    event_replay: true,
    heartbeat: false,
    scheduler: false,
    event_rules: false,
    proactive: false,
    task_memory: false,
    context_2_0: false,
    runtime_lifecycle: false,
  },
}

const EMPTY_TASKS_PAGE = {
  items: [],
  total: 0,
  scanned: 1,
  truncated: false,
  errors: 0,
  next_cursor: null,
}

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
    isEndpointUnavailable: (err: unknown) => err instanceof ApiError && err.status === 404,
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

// App lifecycle is tested at the PTY boundary; real socket disposal/frames live in components.test.
const terminalLifecycle = vi.hoisted(() => ({ opened: vi.fn(), closed: vi.fn() }))
vi.mock('../src/features/workspace/TerminalDock', () => ({
  TerminalDock: function TerminalProbe({ workspace, onToggle }: { workspace: string | null; onToggle: () => void }) {
    useEffect(() => {
      terminalLifecycle.opened()
      return () => { terminalLifecycle.closed() }
    }, [])
    return <section data-testid="terminal-boundary"><span>{workspace}</span><button onClick={onToggle}>关闭测试终端</button></section>
  },
}))

import App from '../src/app/App'
import { ApiError } from '../src/core/api/client'
import { requestAuthCheck } from '../src/core/api/request'
import { AuthBoundary } from '../src/features/auth/AuthPanel'
import { APPEARANCE_KEY } from '../src/core/state/theme'

const TS = '2026-12-17T10:00:00.000Z'

function ev(seq: number, type: string, data: Record<string, unknown>): SessionEvent {
  return { seq, ts: TS, type, data: data as SessionEvent['data'] }
}

const META: SessionMeta = {
  session_id: 's1',
  title: '前端联调',
  created: '2026-12-17T12:00:00.000Z',
  cwd: null,
  parent_session: null,
  format_version: 1,
}

const SETTINGS: SettingsView = {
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
}

function detailWith(events: SessionEvent[], extra: Partial<SessionDetail> = {}): SessionDetail {
  return {
    meta: META,
    events,
    metrics: {
      turns_started: 1,
      turns_completed: 1,
      turns_aborted: 0,
      turns_failed: 0,
      steps: 1,
      assistant_messages: 1,
      tool_calls: 1,
      tool_errors: 0,
      approvals_asked: 0,
      approvals_denied: 0,
      retries: 0,
      usage: { input_tokens: 120, output_tokens: 30, cache_read_tokens: 0, cache_write_tokens: 0 },
    },
    todos: [],
    goal: null,
    task: { status: 'no_goal', drivable: false, reason: null, completion_verified: null },
    ...extra,
  }
}

const HISTORY_EVENTS: SessionEvent[] = [
  ev(1, 'user/message', {
    message: { role: 'user', content: [{ type: 'text', text: '帮我看看 README' }] },
  }),
  ev(2, 'turn/start', { turn: 1, permission: 'ask' }),
  ev(3, 'step/start', { turn: 1, step: 1 }),
  ev(4, 'assistant/message', {
    message: {
      role: 'assistant',
      content: [
        { type: 'reasoning', text: '先想一想' },
        { type: 'text', text: '好，我来查。' },
      ],
    },
  }),
  ev(5, 'tool/call', { tool_call_id: 'c1', name: 'read_file', arguments: { path: 'README.md' } }),
  ev(6, 'tool/result', {
    message: { role: 'tool', tool_call_id: 'c1', content: [{ type: 'text', text: '# Demo' }] },
    duration_ms: 12,
  }),
  ev(7, 'turn/end', { turn: 1, reason: 'completed' }),
]

const PARTIAL_EVENTS: SessionEvent[] = [
  ev(1, 'user/message', {
    message: { role: 'user', content: [{ type: 'text', text: '查一下目录' }] },
  }),
  ev(2, 'turn/start', { turn: 1, permission: 'ask' }),
  ev(3, 'assistant/message', {
    message: { role: 'assistant', content: [{ type: 'text', text: '实时输出中' }] },
  }),
]

const APPROVAL: ApprovalRequest = {
  tool_call_id: 'call_1',
  tool: 'shell',
  danger: 'exec',
  reason: 'mode=ask exec tool needs approval',
  arguments: { command: 'ls' },
}

const RECORD: ApprovalRequest = {
  ...APPROVAL, id: 'apr_local', session_id: 's1', task_id: 'task-one', version: 2, status: 'pending',
  source_member: '校对成员', execution_root: '/real/workdir', risk: 'high', must_confirm: false, rememberable: true,
  requested_at: '2025-01-01T11:58:00Z', timeout_at: '2025-01-01T12:04:00Z', server_now: '2025-01-01T12:00:00Z',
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

beforeEach(() => {
  for (const mock of Object.values(apiMocks)) mock.mockReset()
  streamMocks.streamTurn.mockReset()
  streamMocks.streamNotices.mockReset()
  streamMocks.streamSessionEvents.mockReset()

  stubMedia()
  terminalLifecycle.opened.mockClear()
  terminalLifecycle.closed.mockClear()
  apiMocks.listSessions.mockResolvedValue([META])
  apiMocks.getSession.mockResolvedValue(detailWith(HISTORY_EVENTS))
  apiMocks.approvals.mockResolvedValue([])
  apiMocks.questions.mockResolvedValue([])
  apiMocks.settings.mockResolvedValue(SETTINGS)
  apiMocks.workspaces.mockResolvedValue({
    current: '/repo',
    options: [{ path: '/repo', name: 'repo', current: true, exists: true }],
  })
  apiMocks.tree.mockResolvedValue({
    path: '.',
    entries: [{ name: 'README.md', path: 'README.md', isDir: false, size: 42 }],
  })
  // FE-04：后端能力探测 / 通知历史 / 任务聚合 / 操作台数据
  apiMocks.runtimeInfo.mockResolvedValue(RUNTIME_INFO)
  apiMocks.notifications.mockRejectedValue(new ApiError(404, '旧版后端'))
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
  apiMocks.tasks.mockResolvedValue(EMPTY_TASKS_PAGE)
  apiMocks.schedules.mockResolvedValue({ items: [], total: 0 })
  apiMocks.updateStatus.mockResolvedValue({ current: 'test', available: false })
  apiMocks.memories.mockResolvedValue({
    items: [],
    total: 0,
    limit: 100,
    next_cursor: null,
    scopes: ['global', 'workspace'],
    persistent: true,
  })
  // 通知长连接挂起不返回：测试只关注会话与对话流。
  streamMocks.streamNotices.mockImplementation(() => new Promise(() => undefined))

  // App 挂载时会探测 home world 是否启用（唯一一处裸 fetch）。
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

describe('App 集成（历史回放 / 实时流 / 审批 / 恢复 / 主题 / 抽屉 / 任务中心）', () => {
  it('定时审批能核对实例，按审批主键决定一次，不记忆授权', async () => {
    window.history.replaceState({}, '', '/')
    apiMocks.listSessions.mockResolvedValue([])
    const item = { ...RECORD, task_id: null, source_member: '定时任务', schedule_trigger_id: 'fire-01',
      must_confirm: true, rememberable: false }
    apiMocks.approvalRecords.mockResolvedValue([item])
    apiMocks.decideRecord.mockResolvedValue({ resolved: true, approval_id: item.id })
    render(<App />)
    fireEvent.click(await screen.findByRole('button', { name: '审批中心' }))
    const inbox = within(await screen.findByRole('dialog', { name: '审批中心' }))
    fireEvent.click(await inbox.findByRole('button', { name: /fire-01/ }))
    const dialog = within(await screen.findByRole('dialog', { name: '需要确认工具调用' }))
    expect(dialog.getByText('fire-01')).toBeInTheDocument()
    expect(dialog.getByText(/下次触发仍需确认/)).toBeInTheDocument()
    expect(dialog.queryByText('本会话全部允许')).toBeNull()
    fireEvent.click(dialog.getByRole('button', { name: '允许' }))
    await waitFor(() => expect(apiMocks.decideRecord).toHaveBeenCalledWith('apr_local', 2, true))
    expect(apiMocks.decideRecord).toHaveBeenCalledTimes(1)
    expect(apiMocks.decide).not.toHaveBeenCalled()
  })

  it.each([
    { trigger: 'fire-B', status: 'pending' },
    { trigger: undefined, status: 'approved' },
  ])('定时审批丢回执后不接受错实例的 $status 回查，只能继续核对原实例', async ({ trigger, status }) => {
    window.history.replaceState({}, '', '/')
    apiMocks.listSessions.mockResolvedValue([])
    const item = { ...RECORD, task_id: null, source_member: '定时任务', schedule_trigger_id: 'fire-A',
      must_confirm: true, rememberable: false }
    const exact = vi.fn()
      .mockResolvedValueOnce([{ ...item, schedule_trigger_id: trigger, status }])
      .mockResolvedValue([{ ...item, status: 'rejected' }])
    apiMocks.approvalRecords.mockImplementation(async id => id ? exact(id) : [item])
    apiMocks.decideRecord.mockRejectedValue(new ApiError(0, '断线'))
    render(<App />)
    fireEvent.click(await screen.findByRole('button', { name: '审批中心' }))
    fireEvent.click(await screen.findByRole('button', { name: /fire-A/ }))
    const dialog = within(await screen.findByRole('dialog', { name: '需要确认工具调用' }))
    fireEvent.click(dialog.getByRole('button', { name: '允许' }))
    const retry = await dialog.findByRole('button', { name: '重新核对' })
    expect(dialog.getByRole('button', { name: '允许' })).toBeDisabled()
    expect(dialog.getByRole('button', { name: '拒绝' })).toBeDisabled()
    expect(dialog.getByText(/尚未确认 apr_local 的决定/)).toBeInTheDocument()
    expect(exact.mock.calls).toEqual([['apr_local']])
    fireEvent.click(retry)
    expect(await screen.findByText(/回查结果：已拒绝/)).toBeInTheDocument()
    expect(exact.mock.calls).toEqual([['apr_local'], ['apr_local']])
    expect(apiMocks.decideRecord.mock.calls).toEqual([['apr_local', 2, true]])
    expect(apiMocks.decide).not.toHaveBeenCalled()
  })

  it('定时审批若声称可免审，不得回退成旧工具调用号', async () => {
    window.history.replaceState({}, '', '/')
    apiMocks.listSessions.mockResolvedValue([])
    apiMocks.approvalRecords.mockResolvedValue([{ ...RECORD, task_id: null, schedule_trigger_id: 'fire-corrupt' }])
    render(<App />)
    fireEvent.click(await screen.findByRole('button', { name: '审批中心' }))
    expect(await screen.findByText(/审批记录不完整/)).toBeInTheDocument()
    expect(apiMocks.decideRecord).not.toHaveBeenCalled()
    expect(apiMocks.decide).not.toHaveBeenCalled()
  })

  it('未打开会话也可从审批中心拒绝指定来源，不切换会话；迟到的列表不能复活决定', async () => {
    window.history.replaceState({}, '', '/')
    apiMocks.listSessions.mockResolvedValue([])
    let stale!: (rows: ApprovalRequest[]) => void
    apiMocks.approvalRecords.mockResolvedValueOnce([RECORD]).mockReturnValueOnce(new Promise(resolve => { stale = resolve }))
    apiMocks.decideRecord.mockResolvedValue({ resolved: true, approval_id: RECORD.id })
    render(<App />)
    fireEvent.click(await screen.findByRole('button', { name: '审批中心' }))
    const inbox = within(await screen.findByRole('dialog', { name: '审批中心' }))
    const row = await inbox.findByRole('button', { name: /校对成员/ })
    fireEvent.click(inbox.getByText('刷新'))
    fireEvent.click(row)
    const dialog = within(await screen.findByRole('dialog', { name: '需要确认工具调用' }))
    expect(dialog.getByText('/real/workdir')).toBeInTheDocument()
    expect(dialog.getByText('task-one')).toBeInTheDocument()
    expect(dialog.queryByText('本会话全部允许')).toBeNull()
    fireEvent.click(dialog.getByText('拒绝'))
    expect(await screen.findByText(/服务器已记录：已拒绝/)).toBeInTheDocument()
    await act(async () => stale([RECORD]))
    expect(screen.queryByText('校对成员')).toBeNull()
    expect(apiMocks.decideRecord).toHaveBeenCalledWith('apr_local', 2, false)
    expect(apiMocks.decideRecord).toHaveBeenCalledTimes(1)
    expect(apiMocks.decide).not.toHaveBeenCalled()
    expect(apiMocks.getSession).not.toHaveBeenCalled()
  })

  it('中心失权不是空列表，恢复时仅刷新读取，服务器剩余时间决定队首是否有效', async () => {
    window.history.replaceState({}, '', '/')
    apiMocks.listSessions.mockResolvedValue([])
    apiMocks.approvalRecords.mockRejectedValueOnce(new ApiError(403, '需要本机授权')).mockResolvedValueOnce([
      { ...RECORD, id: 'apr_expired', server_now: RECORD.timeout_at }, RECORD,
    ])
    render(<App />)
    fireEvent.click(await screen.findByRole('button', { name: '审批中心' }))
    const inbox = within(await screen.findByRole('dialog', { name: '审批中心' }))
    expect(await inbox.findByRole('alert')).toHaveTextContent('本机管理权限')
    expect(inbox.queryByText('当前没有待审批请求。')).toBeNull()
    fireEvent.click(inbox.getByText('刷新'))
    expect(await inbox.findByRole('button', { name: /apr_local/ })).toBeEnabled()
    expect(inbox.queryByText(/apr_expired/)).toBeNull()
    expect(apiMocks.decideRecord).not.toHaveBeenCalled()
  })

  it('跨会话迟到的现代决定只更新该记录，不带入本会话权限', async () => {
    window.history.replaceState({}, '', '/?session=s1&permission=ask')
    const other = { ...META, session_id: 's2', title: '第二项目', cwd: '/other' }
    apiMocks.listSessions.mockResolvedValue([META, other])
    apiMocks.getSession.mockImplementation(async id => detailWith([], { meta: id === 's2' ? other : META }))
    apiMocks.approvals.mockImplementation(async id => id === 's1' ? [RECORD] : [])
    let finish!: (value: unknown) => void
    apiMocks.decideRecord.mockReturnValueOnce(new Promise(resolve => { finish = resolve }))
    render(<App />)
    fireEvent.click(await screen.findByText('本会话全部允许'))
    fireEvent.click(await within(screen.getByRole('complementary', { name: '会话' })).findByText('第二项目'))
    await waitFor(() => expect(apiMocks.approvals).toHaveBeenCalledWith('s2'))
    await act(async () => finish({ resolved: true, approval_id: RECORD.id }))
    expect(screen.getByRole('combobox', { name: '操作权限' })).toHaveValue('ask')
    expect(apiMocks.decideRecord).toHaveBeenCalledTimes(1)
  })

  it('从工作台打开五组设置，关闭后仍是原文件和原草稿', async () => {
    window.history.replaceState({}, '', '/?session=s1&file=README.md')
    apiMocks.listSessions.mockResolvedValue([{ ...META, cwd: '/repo' }])
    apiMocks.file.mockResolvedValue({
      kind: 'text', content: 'hello', size: 5, lines: 1, mime: 'text/markdown', truncated: false,
    })
    render(<App />)
    await waitFor(() => expect(apiMocks.getSession).toHaveBeenCalled())
    const input = screen.getByLabelText('输入消息')
    fireEvent.change(input, { target: { value: '根据这份文档整理提纲' } })
    expect(screen.queryByRole('button', { name: '运行观测' })).toBeNull()
    fireEvent.click(screen.getByRole('button', { name: '设置' }))
    const groups = screen.getByRole('navigation', { name: '设置分组' })
    expect(within(groups).getAllByRole('button').map(button => button.textContent))
      .toEqual(['常规', '模型', '文件与权限', '阿墨', '帮助与诊断'])
    fireEvent.click(within(groups).getByText('帮助与诊断'))
    expect(screen.getByText('运行记录与模型请求')).toBeInTheDocument()
    fireEvent.keyDown(document, { key: 'Escape' })
    expect(screen.queryByRole('navigation', { name: '设置分组' })).toBeNull()
    expect(screen.getByLabelText('输入消息')).toBe(input)
    expect(input).toHaveValue('根据这份文档整理提纲')
    expect(screen.getByRole('region', { name: '代码工作区' })).toBeInTheDocument()
    expect(await screen.findByLabelText('编辑代码')).toHaveValue('hello')
    expect(apiMocks.file).toHaveBeenCalledWith('README.md', '/repo')
    expect(new URL(location.href).searchParams.get('file')).toBe('README.md')
  })

  it('首页建议只填写草稿，选定工作区后继续编辑，不自动发送', async () => {
    window.history.replaceState({}, '', '/')
    const created = { ...META, title: '新任务', personal: false, cwd: '/repo' }
    apiMocks.createSession.mockResolvedValue(created)
    apiMocks.listSessions.mockResolvedValue([created])
    apiMocks.getSession.mockResolvedValue({ ...detailWith([]), meta: created })
    render(<App />)
    fireEvent.click(screen.getByRole('button', { name: '检查代码' }))
    const draft = screen.getByLabelText<HTMLTextAreaElement>('输入消息').value
    expect(draft).toContain('代码')
    expect(apiMocks.createSession).not.toHaveBeenCalled()
    fireEvent.click(screen.getByRole('button', { name: '选择工作区' }))
    fireEvent.click(await screen.findByRole('radio', { name: /repo/ }))
    fireEvent.click(screen.getByRole('button', { name: '在此新建任务' }))
    await waitFor(() => expect(apiMocks.getSession).toHaveBeenCalled())
    expect(apiMocks.createSession).toHaveBeenCalledWith({ title: '新任务', personal: false, workspaceRoot: '/repo' })
    expect(screen.getByLabelText('输入消息')).toHaveValue(draft)
    expect(screen.getByRole('button', { name: '检查代码' })).toBeInTheDocument()
    expect(streamMocks.streamTurn).not.toHaveBeenCalled()
  })

  it('切换会话隔离草稿，返回原任务时恢复原有文字', async () => {
    window.history.replaceState({}, '', '/?session=s1')
    const other = { ...META, session_id: 's2', title: '另一个项目', cwd: '/other' }
    apiMocks.listSessions.mockResolvedValue([META, other])
    apiMocks.getSession.mockImplementation(async id => ({
      ...detailWith([]), meta: id === 's2' ? other : META,
    }))
    render(<App />)
    const sidebar = within(screen.getByRole('complementary', { name: '会话' }))
    await sidebar.findByText('另一个项目')
    await waitFor(() => expect(sidebar.getByText('前端联调').closest('[aria-current]')).toHaveAttribute('aria-current', 'page'))
    fireEvent.change(screen.getByLabelText('输入消息'), { target: { value: '项目一的草稿' } })
    fireEvent.click(sidebar.getByText('另一个项目'))
    expect(screen.getByLabelText('输入消息')).toHaveValue('')
    fireEvent.change(screen.getByLabelText('输入消息'), { target: { value: '项目二的草稿' } })
    fireEvent.click(sidebar.getByText('前端联调'))
    expect(screen.getByLabelText('输入消息')).toHaveValue('项目一的草稿')
  })

  it('删除当前会话后，即使列表还没刷新也不再按旧链接打开它', async () => {
    window.history.replaceState({}, '', '/?session=s1')
    vi.stubGlobal('confirm', vi.fn(() => true))
    apiMocks.deleteSession.mockResolvedValue({})
    render(<App />)
    await screen.findByText('帮我看看 README')
    const calls = apiMocks.getSession.mock.calls.length
    apiMocks.listSessions.mockImplementation(() => new Promise(() => undefined))
    fireEvent.click(screen.getByRole('button', { name: '删除 前端联调' }))
    await waitFor(() => expect(apiMocks.deleteSession).toHaveBeenCalledWith('s1'))
    await screen.findByRole('button', { name: '检查代码' })
    expect(new URL(location.href).searchParams.has('session')).toBe(false)
    expect(apiMocks.getSession.mock.calls.length).toBe(calls)
  })

  it('侧栏展示待确认任务并打开所属会话，定时计划复用暂停操作', async () => {
    window.history.replaceState({}, '', '/')
    apiMocks.tasks.mockResolvedValue({
      ...EMPTY_TASKS_PAGE, total: 1, items: [{
        task_id: 'task1', source: 'unified', primary_session_id: 's1', session_ids: ['s1'],
        session_id: 's1', goal_id: 'g1', objective: '核对周报', pending_approvals: 1,
        task_status: 'running', phase: 'active', status: 'unknown', created_at: TS, updated_at: TS,
      }],
    })
    apiMocks.schedules.mockResolvedValue({
      items: [{ id: 'p1', name: '早间简报', status: 'active' }, { id: 'p2', name: '旧计划', status: 'cancelled' }],
    })
    apiMocks.scheduleAction.mockResolvedValue({})
    render(<App />)
    fireEvent.click(await screen.findByText('早间简报'))
    expect(screen.queryByText('旧计划')).toBeNull()
    fireEvent.click(screen.getByRole('button', { name: '暂停' }))
    expect(apiMocks.scheduleAction).toHaveBeenCalledWith('p1', 'pause')
    fireEvent.click(await screen.findByRole('button', { name: /核对周报.*待确认/ }))
    await waitFor(() => expect(apiMocks.getSession).toHaveBeenCalledWith('s1', expect.anything()))
  })

  it('侧栏没有普通任务也能回查定时操作，失败不重发、不保留已失权的计划', async () => {
    window.history.replaceState({}, '', '/')
    apiMocks.tasks.mockResolvedValue(EMPTY_TASKS_PAGE)
    apiMocks.schedules.mockResolvedValue({ items: [{ id: 'p1', kind: 'schedule', payload: { name: '开盘提醒' },
      status: 'active', timezone: 'UTC', last_trigger: { id: 't', delivery: 'legacy_unknown' } }] })
    apiMocks.scheduleAction.mockRejectedValueOnce(new Error('断线'))
    render(<App />)
    fireEvent.click(await screen.findByText('开盘提醒'))
    expect(screen.getByText(/旧记录待核实/)).toBeInTheDocument()
    apiMocks.schedules.mockRejectedValue(new Error('无访问权限'))
    fireEvent.click(screen.getByRole('button', { name: '暂停' }))
    expect(await screen.findByText(/定时任务暂时无法更新/)).toBeInTheDocument()
    expect(screen.queryByText('开盘提醒')).toBeNull()
    expect(apiMocks.scheduleAction).toHaveBeenCalledTimes(1)
  })

  it('运行时收起过程后即使有新推理并重新挂载也保持收起', async () => {
    window.history.replaceState({}, '', '/?session=s1')
    apiMocks.getSession.mockResolvedValue(detailWith([]))
    let sendFrame!: (frame: StreamFrame) => void
    let finishStream!: () => void
    streamMocks.streamTurn.mockImplementation(
      (_id: string, _text: string, { onFrame }: { onFrame: (frame: StreamFrame) => void }) =>
        new Promise<void>((resolve) => {
          sendFrame = onFrame
          finishStream = resolve
          onFrame({ type: 'agent/turn-start', data: { turn: 1, permission: 'ask' } })
          onFrame({
            type: 'agent/chunk',
            data: { turn: 1, step: 1, chunk: { type: 'reasoning-delta', text: '第一段推理' } },
          })
        }),
    )
    render(<App />)
    await waitFor(() => expect(apiMocks.getSession).toHaveBeenCalled())
    await userEvent.setup().type(screen.getByLabelText('输入消息'), '继续{Enter}')
    const openButton = await screen.findByRole('button', { name: /收起过程/ })
    expect(screen.getByText('第一段推理')).toBeInTheDocument()
    fireEvent.click(openButton)
    fireEvent.click(screen.getByRole('button', { name: '任务' }))
    act(() => sendFrame({
      type: 'agent/chunk',
      data: { turn: 1, step: 1, chunk: { type: 'reasoning-delta', text: '第二段推理' } },
    }))
    fireEvent.click(screen.getByRole('button', { name: '对话 对话运行中' }))

    const closedButton = screen.getByRole('button', { name: /展开过程/ })
    expect(closedButton).toHaveAttribute('aria-expanded', 'false')
    expect(screen.queryByText(/第二段推理/)).not.toBeInTheDocument()
    fireEvent.click(closedButton)
    expect(screen.getByText('第一段推理第二段推理')).toBeInTheDocument()
    await act(async () => {
      sendFrame({ type: 'agent/turn-end', data: { turn: 1, reason: 'completed', steps: 1 } })
      finishStream()
    })
  })

  it('旧 ?view=device 链接：进入 系统设置 › 设备与语音，未启用设备接入时如实提示且不请求设备流', async () => {
    window.history.replaceState({}, '', '/?view=device')
    const eventSource = vi.fn()
    vi.stubGlobal('EventSource', eventSource)
    render(<App />)
    expect(screen.getByRole('heading', { level: 2, name: '系统设置' })).toBeInTheDocument()
    expect(screen.getByRole('tab', { name: '设备与语音' })).toHaveAttribute('aria-selected', 'true')
    expect(await screen.findByText('设备接入尚未启用。')).toBeInTheDocument()
    expect(eventSource).not.toHaveBeenCalled()
    expect(fetch).not.toHaveBeenCalledWith('/api/home/entities', expect.anything())
  })

  it('按 ?session= 恢复历史会话：回放用户消息、回答与折叠的过程摘要', async () => {
    window.history.replaceState({}, '', '/?session=s1')
    render(<App />)
    expect(await screen.findByText('帮我看看 README')).toBeInTheDocument()
    expect(screen.getByText('好，我来查。')).toBeInTheDocument()
    expect(screen.getByText(/1 步 · 1 个工具/)).toBeInTheDocument()
    expect(apiMocks.getSession).toHaveBeenCalledWith('s1', expect.anything())

    // 点击过程摘要可展开历史里的思考与工具卡（过程自动折叠）
    fireEvent.click(screen.getByRole('button', { name: /展开过程/ }))
    expect(await screen.findByText('read_file')).toBeInTheDocument()
  })

  it('默认进入对话视图（带会话目录），但不自动打开任何会话；?view=tasks 进入任务中心', async () => {
    window.history.replaceState({}, '', '/')
    const first = render(<App />)
    // 新外壳：默认落在对话视图——左侧会话目录 + 对话空屏 + 输入框，不自动打开任何会话
    expect(screen.getByRole('complementary', { name: '会话' })).toBeInTheDocument()
    expect(screen.getByLabelText('搜索会话')).toBeInTheDocument()
    expect(screen.getByRole('heading', { level: 2, name: '要做什么？' })).toBeInTheDocument()
    expect(screen.getByLabelText('输入消息')).toBeInTheDocument()
    expect(apiMocks.getSession).not.toHaveBeenCalled()
    // 顶栏不再重复放工作区切换（已收进设置 → 工作区 / 新建会话弹层）
    expect(document.querySelector('.topbar .ws')).toBeNull()
    first.unmount()

    window.history.replaceState({}, '', '/?view=tasks')
    render(<App />)
    expect(screen.getByRole('heading', { level: 2, name: '任务中心' })).toBeInTheDocument()
    expect(await screen.findByText('还没有带目标的任务')).toBeInTheDocument()
    // FE-04：优先走 /tasks 聚合接口（旧后端没有该端点时由 taskService 回退为按会话组合）
    await waitFor(() => expect(apiMocks.tasks).toHaveBeenCalled())
    expect(screen.getByText(/聚合接口 · 已扫描 1 个会话/)).toBeInTheDocument()
    // 任务视图不自动打开会话：不会把任何会话详情当作「当前会话」加载
    expect(apiMocks.getSession).not.toHaveBeenCalled()

    // 从左侧主导航切回「对话」：没有当前会话时回到对话视图（会话目录仍在）
    fireEvent.click(screen.getByRole('button', { name: '对话' }))
    expect(screen.getByRole('complementary', { name: '会话' })).toBeInTheDocument()
    expect(screen.getByRole('heading', { level: 2, name: '要做什么？' })).toBeInTheDocument()
  })

  it('不再有阿墨立绘会话页：?companion=1 也直接落在对话工作台', () => {
    window.history.replaceState({}, '', '/?companion=1')
    render(<App />)
    // 旧链接不再切到角色页：仍是标准对话工作台
    expect(screen.queryByRole('button', { name: /完整对话/ })).toBeNull()
    expect(screen.queryByRole('region', { name: '阿墨' })).toBeNull()
    expect(screen.getByRole('complementary', { name: '会话' })).toBeInTheDocument()
    expect(screen.getByRole('heading', { level: 2, name: '要做什么？' })).toBeInTheDocument()
    expect(screen.getByLabelText('输入消息')).toBeInTheDocument()
    // 侧栏底部的阿墨状态只是状态展示，不再是进入按钮
    expect(screen.queryByRole('button', { name: '阿墨会话' })).toBeNull()
    expect(screen.getByLabelText(/阿墨当前状态/)).toBeInTheDocument()
  })

  it('审批与拒绝：待审批弹出对话框，拒绝回传 approved=false 并关闭', async () => {
    window.history.replaceState({}, '', '/?session=s1')
    let pending: ApprovalRequest[] = [APPROVAL]
    apiMocks.approvals.mockImplementation(async () => pending)
    apiMocks.decide.mockImplementation(async () => {
      pending = []
      return { resolved: true }
    })
    render(<App />)
    const dialog = await screen.findByRole('dialog')
    expect(within(dialog).getByText('需要确认工具调用')).toBeInTheDocument()
    expect(within(dialog).getAllByText('shell').length).toBeGreaterThanOrEqual(1)
    fireEvent.click(within(dialog).getByRole('button', { name: '拒绝' }))
    await waitFor(() =>
      expect(apiMocks.decide).toHaveBeenCalledWith('s1', 'call_1', false, undefined),
    )
    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument())
  })

  it('SSE 实时渲染；流在 turn-end 前中断时不视为完成，按落盘事实重同步', async () => {
    const user = userEvent.setup()
    window.history.replaceState({}, '', '/?session=s1')
    let detailCalls = 0
    apiMocks.getSession.mockImplementation(async () => {
      detailCalls += 1
      // 首次打开是空会话；流中断后的重同步返回「有开始、无结束」的落盘事件
      return detailCalls === 1 ? detailWith([]) : detailWith(PARTIAL_EVENTS)
    })
    streamMocks.streamTurn.mockImplementation(
      async ({
        onFrame,
      }: {
        onFrame: (frame: StreamFrame) => void
      }) => {
        const frames: StreamFrame[] = [
          { type: 'agent/turn-start', data: { turn: 1, permission: 'ask' } } as unknown as StreamFrame,
          {
            type: 'agent/step-start',
            data: { turn: 1, step: 1 },
          } as unknown as StreamFrame,
          {
            type: 'agent/chunk',
            data: { turn: 1, step: 1, chunk: { type: 'text-delta', text: '实时输出中' } },
          } as unknown as StreamFrame,
        ]
        for (const frame of frames) onFrame(frame)
        // 没有 agent/turn-end：模拟连接中断
      },
    )
    render(<App />)
    await waitFor(() => expect(apiMocks.getSession).toHaveBeenCalledTimes(1))

    const input = screen.getByLabelText('输入消息')
    await user.type(input, '查一下目录{Enter}')

    expect(await screen.findByText(/对话流在收到 turn-end 前中断/)).toBeInTheDocument()
    expect(screen.getByText(/不视为完成/)).toBeInTheDocument()
    await waitFor(() => expect(apiMocks.getSession.mock.calls.length).toBeGreaterThanOrEqual(2))
    // 重同步后以落盘事件为准：这一轮没有 turn/end → 显示「未完成」而不是「已完成」
    expect(await screen.findByText('未完成')).toBeInTheDocument()
    expect(screen.queryByText('已完成')).not.toBeInTheDocument()
    expect(screen.getByText('实时输出中')).toBeInTheDocument()
  })

  it('默认外观：专业工作台 + 浅色，顶栏按钮切到深色并持久化，默认不挂载阿墨', async () => {
    render(<App />)
    expect(screen.queryByRole('button', { name: /喂阿墨一口白米饭/ })).not.toBeInTheDocument()
    expect(document.documentElement.dataset.skin).toBe('professional')
    expect(document.documentElement.dataset.theme).toBe('light')

    fireEvent.click(screen.getByRole('button', { name: '切换到深色' }))
    await waitFor(() => expect(document.documentElement.dataset.theme).toBe('dark'))
    expect(document.documentElement.dataset.skin).toBe('professional')
    const saved = JSON.parse(localStorage.getItem(APPEARANCE_KEY) ?? '{}') as {
      colorMode?: string
      themeId?: string
      avatarEnabled?: boolean
    }
    expect(saved.colorMode).toBe('dark')
    expect(saved.themeId).toBe('professional')
    expect(saved.avatarEnabled).toBe(false)
  })

  it('快捷键：Ctrl+K 聚焦侧栏搜索，Ctrl+\\ 收起或展开右侧检视面板', async () => {
    window.history.replaceState({}, '', '/?session=s1')
    render(<App />)
    await screen.findByText('帮我看看 README')

    fireEvent.keyDown(window, { key: 'k', ctrlKey: true })
    expect(screen.getByLabelText('搜索会话')).toHaveFocus()

    const toggle = () =>
      screen
        .getAllByRole('button', { name: /(收起|展开)检视面板/ })
        .find((button) => button.hasAttribute('aria-pressed'))
        ?.getAttribute('aria-pressed')
    const before = toggle()
    fireEvent.keyDown(window, { key: '\\', ctrlKey: true })
    await waitFor(() => expect(toggle()).not.toBe(before))
  })

  it('可选鲸鱼工坊皮肤：?skin=whale&theme=dark&avatar=on 仍保留阿墨角色', async () => {
    window.history.replaceState({}, '', '/?skin=whale&theme=dark&avatar=on')
    render(<App />)
    expect(document.documentElement.dataset.skin).toBe('whale')
    expect(document.documentElement.dataset.theme).toBe('dark')
    expect(screen.getByRole('button', { name: /喂阿墨一口白米饭/ })).toBeInTheDocument()
  })

  it('?skin=professional&theme=light&avatar=off&motion=off：首屏即专业皮肤且不挂载角色', async () => {
    window.history.replaceState({}, '', '/?skin=professional&theme=light&avatar=off&motion=off')
    render(<App />)
    expect(document.documentElement.dataset.skin).toBe('professional')
    expect(document.documentElement.dataset.theme).toBe('light')
    expect(document.documentElement.dataset.motion).toBe('off')
    expect(screen.queryByRole('button', { name: /喂阿墨一口白米饭/ })).not.toBeInTheDocument()
    expect(screen.getByLabelText('输入消息')).toBeInTheDocument()
  })

  it('新建会话弹层：从侧栏打开，默认创建个人会话并进入新会话', async () => {
    window.history.replaceState({}, '', '/?view=chat')
    apiMocks.createSession.mockResolvedValue({ ...META, session_id: 's2', title: '个人会话' })
    apiMocks.getSession.mockResolvedValue(detailWith([]))
    render(<App />)
    fireEvent.click(screen.getByRole('button', { name: /新建会话/ }))
    const dialog = await screen.findByRole('dialog', { name: '新建会话' })
    fireEvent.click(within(dialog).getByRole('button', { name: '创建会话' }))
    await waitFor(() =>
      expect(apiMocks.createSession).toHaveBeenCalledWith({ title: '个人会话', personal: true }),
    )
    await waitFor(() =>
      expect(screen.queryByRole('dialog', { name: '新建会话' })).not.toBeInTheDocument(),
    )
  })

  it('拖动会话到另一个工作区分组：切换到目标工作区并提示', async () => {
    window.history.replaceState({}, '', '/?session=s1')
    apiMocks.listSessions.mockResolvedValue([
      { ...META, cwd: '/repo' },
      { ...META, session_id: 's2', title: '另一个项目', cwd: '/other' },
    ])
    apiMocks.setSessionWorkspace.mockResolvedValue({ ...META, cwd: '/other' })
    render(<App />)
    await screen.findByText('另一个项目')
    const sidebar = screen.getByRole('complementary', { name: '会话' })
    const store: Record<string, string> = {}
    const transfer = {
      effectAllowed: '',
      dropEffect: '',
      setData: (type: string, value: string) => {
        store[type] = value
      },
      getData: (type: string) => store[type] ?? '',
    }
    fireEvent.dragStart(within(sidebar).getByText('前端联调'), { dataTransfer: transfer })
    const target = screen.getByTitle('项目：other')
    fireEvent.dragOver(target, { dataTransfer: transfer })
    fireEvent.drop(target, { dataTransfer: transfer })
    await waitFor(() =>
      expect(apiMocks.setSessionWorkspace).toHaveBeenCalledWith('s1', { path: '/other' }),
    )
    expect(await screen.findByText('已把会话移到所选工作区')).toBeInTheDocument()
  })

  it('群聊只读输出子会话不出现在会话列表与首页「继续工作」', async () => {
    window.history.replaceState({}, '', '/?session=s1')
    apiMocks.listSessions.mockResolvedValue([
      { ...META, session_id: 'c1', title: '测试群 · 阿墨', parent_session: 'g1', readonly: true },
      { ...META, session_id: 'g1', title: '测试群', kind: 'group' },
      META,
    ])
    render(<App />)
    await screen.findAllByText('前端联调')
    expect(screen.queryByText('测试群 · 阿墨')).not.toBeInTheDocument()
    expect(screen.queryByText('测试群')).not.toBeInTheDocument()
  })

  it('代码工作区：默认不显示，右键工作区分组「查看文件」才展开；分隔条可调宽，关闭后收起', async () => {
    window.history.replaceState({}, '', '/?session=s1')
    apiMocks.listSessions.mockResolvedValue([
      { ...META, cwd: '/repo' },
      { ...META, session_id: 's2', title: '个人会话', cwd: null, personal: true },
    ])
    apiMocks.file.mockResolvedValue({
      kind: 'text',
      content: '# Universal Agent',
      size: 2048,
      truncated: false,
      lines: 1,
      mime: 'text/markdown',
    })
    render(<App />)
    await waitFor(() => expect(apiMocks.getSession).toHaveBeenCalled())
    // 一进来不显示代码工作区：不挂载目录树、没有分隔条
    const group = await screen.findByTitle('项目：repo')
    expect(screen.queryByRole('region', { name: '代码工作区' })).toBeNull()
    expect(screen.queryByRole('separator', { name: '调整代码工作区与智能体的宽度' })).toBeNull()
    expect(apiMocks.tree).not.toHaveBeenCalled()

    // 个人会话分组右键不出菜单；工作区分组右键 → 「查看文件」
    fireEvent.contextMenu(screen.getByTitle('个人会话'))
    expect(screen.queryByRole('menu')).toBeNull()
    fireEvent.contextMenu(group)
    const menu = await screen.findByRole('menu', { name: 'repo 工作区操作' })
    fireEvent.click(within(menu).getByRole('menuitem', { name: '查看文件' }))

    const pane = await screen.findByRole('region', { name: '代码工作区' })
    expect(pane).toHaveClass('file-drawer--inline')
    expect(await within(pane).findByText('README.md')).toBeInTheDocument()
    expect(apiMocks.tree).toHaveBeenCalledWith('.', '/repo')

    // 智能体列在代码区右侧，中间分隔条可聚焦调宽
    const agent = screen.getByRole('region', { name: '智能体' })
    expect(
      pane.compareDocumentPosition(agent) & Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy()
    const grip = screen.getByRole('separator', { name: '调整代码工作区与智能体的宽度' })
    const before = Number(grip.getAttribute('aria-valuenow'))
    fireEvent.keyDown(grip, { key: 'ArrowLeft' })
    expect(Number(grip.getAttribute('aria-valuenow'))).toBe(before + 24)
    expect(localStorage.getItem('ua.agent.pane.width')).toBe(String(before + 24))

    // 点目录里的文件 → 中间显示代码预览；页眉文件按钮回到目录浏览
    fireEvent.click(within(pane).getByText('README.md'))
    await waitFor(() => expect(apiMocks.file).toHaveBeenCalledWith('README.md', '/repo'))
    await waitFor(() => expect(pane.querySelector('.codeview')).not.toBeNull())
    fireEvent.click(screen.getByRole('button', { name: '浏览工作区文件' }))
    // 顶部「浏览工作区文件」回到当前工作区根（browseRoot 清空），代码区按新根重建
    const paneAgain = await screen.findByRole('region', { name: '代码工作区' })
    expect(await within(paneAgain).findByText('README.md')).toBeInTheDocument()

    // 关闭代码工作区 → 回到单列智能体
    fireEvent.click(screen.getByRole('button', { name: '关闭代码工作区' }))
    expect(screen.queryByRole('region', { name: '代码工作区' })).toBeNull()
    expect(screen.queryByRole('separator', { name: '调整代码工作区与智能体的宽度' })).toBeNull()
  })

  it.each([true, false])('只允许完整文本进入编辑状态，截断=%s', async (truncated) => {
    window.history.replaceState({}, '', '/?session=s1&file=README.md')
    apiMocks.listSessions.mockResolvedValue([{ ...META, cwd: '/other' }])
    apiMocks.file.mockResolvedValue({
      kind: 'text', content: 'hello', size: 5, lines: 1, mime: 'text/markdown', truncated,
    })
    render(<App />)
    if (truncated) {
      expect(await screen.findByText(/文件较大/)).toBeInTheDocument()
      expect(screen.queryByLabelText('编辑代码')).toBeNull()
      expect(screen.getByText('另存为')).toBeDisabled()
    } else {
      const editor = await screen.findByLabelText('编辑代码')
      fireEvent.change(editor, { target: { value: 'updated' } })
      fireEvent.click(screen.getByTitle('切换编辑器主题'))
      expect(apiMocks.file).toHaveBeenLastCalledWith('README.md', '/other')
      expect(editor).toHaveValue('updated')
      expect(screen.getByText('另存为')).toBeEnabled()
    }
  })

  it('恢复会话文件深链后，切换会话会收起旧预览并清除 URL 中的文件', async () => {
    window.history.replaceState({}, '', '/?session=s1&file=README.md')
    apiMocks.listSessions.mockResolvedValue([
      { ...META, cwd: '/repo' },
      { ...META, session_id: 's2', title: '另一个项目', cwd: '/other' },
    ])
    apiMocks.file.mockResolvedValue({
      kind: 'text', content: 'hello', size: 5, lines: 1, mime: 'text/markdown', truncated: false,
    })
    render(<App />)
    await waitFor(() => expect(apiMocks.getSession).toHaveBeenCalled())
    expect(screen.getByRole('region', { name: '代码工作区' })).toBeInTheDocument()
    fireEvent.click(await screen.findByText('另一个项目'))
    expect(screen.queryByRole('region', { name: '代码工作区' })).toBeNull()
    const url = new URL(window.location.href)
    expect(url.searchParams.get('session')).toBe('s2')
    expect(url.searchParams.has('file')).toBe(false)
  })

  it('?view=ops：旧操作台链接兼容进入 系统设置 › 记忆与数据；通知中心展示后端历史并上报已读游标', async () => {
    window.history.replaceState({}, '', '/?view=ops')
    apiMocks.noticesHistory.mockResolvedValue({
      items: [
        {
          id: 1,
          at: TS,
          type: 'agent/notice',
          source: 'reminder',
          text: '该喝水了',
          session_id: 's1',
        },
      ],
      last_id: 1,
      ack_id: 0,
      unread: 1,
      persistent: false,
    })
    render(<App />)
    // 旧 ?view=ops 链接映射到「系统设置 › 记忆与数据」（记忆 / 经验两个页签）
    expect(screen.getByRole('heading', { level: 2, name: '系统设置' })).toBeInTheDocument()
    expect(screen.getByRole('tab', { name: '记忆与数据' })).toHaveAttribute('aria-selected', 'true')
    expect(await screen.findByText('没有符合条件的记忆。')).toBeInTheDocument()
    expect(apiMocks.memories).toHaveBeenCalled()
    // 原独立的「记忆中心」不再占一级导航入口
    expect(screen.queryByRole('button', { name: '记忆中心' })).not.toBeInTheDocument()

    const noticeBtn = await screen.findByRole('button', { name: /通知中心（1 条未读）/ })
    fireEvent.click(noticeBtn)
    const panel = await screen.findByRole('dialog', { name: '通知中心' })
    expect(within(panel).getByText('该喝水了')).toBeInTheDocument()
    expect(panel.textContent).toContain('后端历史')
    await waitFor(() => expect(apiMocks.ackNotices).toHaveBeenCalledWith(1))

    fireEvent.click(screen.getByRole('button', { name: '对话' }))
    expect(screen.getByRole('complementary', { name: '会话' })).toBeInTheDocument()
    expect(screen.getByRole('heading', { level: 2, name: '要做什么？' })).toBeInTheDocument()
  })

  it('审批推送 task/approval-requested：立即触发即时轮询、生成通知，must_confirm=true 时隐藏「本会话全部允许」', async () => {
    window.history.replaceState({}, '', '/?session=s1')
    let onFrame: ((frame: StreamFrame) => void) | null = null
    streamMocks.streamNotices.mockImplementation(
      async ({ onFrame: cb }: { onFrame: (frame: StreamFrame) => void }) => {
        onFrame = cb
        return new Promise(() => undefined)
      },
    )
    let pending: ApprovalRequest[] = []
    apiMocks.approvals.mockImplementation(async () => pending)
    render(<App />)
    expect(await screen.findByText('帮我看看 README')).toBeInTheDocument()
    await waitFor(() => expect(onFrame).not.toBeNull())

    pending = [{ ...APPROVAL, must_confirm: true, rememberable: true, rememberable_known: true }]
    onFrame!({
      type: 'task/approval-requested',
      data: { tool: 'shell', danger: 'exec', session_id: 's1', must_confirm: true },
    } as unknown as StreamFrame)

    // 不必等 3s 定时轮询：推送直接触发即时刷新并弹出审批对话框
    const dialog = await screen.findByRole('dialog')
    expect(within(dialog).getByText('需要确认工具调用')).toBeInTheDocument()
    expect(within(dialog).getByText('必须逐次确认')).toBeInTheDocument()
    expect(within(dialog).queryByRole('button', { name: '本会话全部允许' })).not.toBeInTheDocument()
    expect(await screen.findByText(/工具 shell 请求授权/)).toBeInTheDocument()
  })

  it('到点提醒推送 agent/notice：toast 常驻可点击关闭（不随 5 秒轻提示消失）', async () => {
    window.history.replaceState({}, '', '/?session=s1')
    let onFrame: ((frame: StreamFrame) => void) | null = null
    streamMocks.streamNotices.mockImplementation(
      async ({ onFrame: cb }: { onFrame: (frame: StreamFrame) => void }) => {
        onFrame = cb
        return new Promise(() => undefined)
      },
    )
    render(<App />)
    expect(await screen.findByText('帮我看看 README')).toBeInTheDocument()
    await waitFor(() => expect(onFrame).not.toBeNull())

    onFrame!({
      type: 'agent/notice',
      data: {
        text: '该吃饭了',
        source: 'reminder',
        reminder_id: 'r1',
        fire_count: 1,
        session_id: 's1',
      },
    } as unknown as StreamFrame)

    const text = await screen.findByText('该吃饭了')
    const toast = text.closest('.toast') as HTMLElement
    expect(toast.className).toContain('toast--sticky')
    expect(within(toast).getByText('点击关闭')).toBeInTheDocument()
    // 提醒带 session_id 且即当前会话：触发会话详情刷新
    await waitFor(() => expect(apiMocks.getSession.mock.calls.length).toBeGreaterThanOrEqual(2))

    fireEvent.click(toast)
    await waitFor(() => expect(screen.queryByText('该吃饭了')).not.toBeInTheDocument())
  })

  it('全自动会话也拒绝把缺审批主键的定时记录按旧工具号提交', async () => {
    window.history.replaceState({}, '', '/?session=s1&permission=allow')
    apiMocks.getSession.mockResolvedValue(detailWith([]))
    apiMocks.approvals.mockResolvedValue([{ ...APPROVAL, schedule_trigger_id: 'fire-no-id', must_confirm: false }])
    render(<App />)
    expect(await screen.findByText(/审批记录不完整/)).toBeInTheDocument()
    expect(apiMocks.decide).not.toHaveBeenCalled()
    expect(apiMocks.decideRecord).not.toHaveBeenCalled()
  })

  it('定时审批的真实执行目录缺失时只能拒绝', async () => {
    window.history.replaceState({}, '', '/?session=s1&permission=allow')
    apiMocks.decideRecord.mockResolvedValue({ resolved: true, approval_id: RECORD.id })
    apiMocks.getSession.mockResolvedValue(detailWith([]))
    apiMocks.approvals.mockResolvedValue([{ ...RECORD, task_id: null, schedule_trigger_id: 'fire-held',
      execution_root: null, must_confirm: true, rememberable: false }])
    render(<App />)
    const dialog = within(await screen.findByRole('dialog', { name: '需要确认工具调用' }))
    expect(dialog.getByText(/无法核实执行目录/)).toBeInTheDocument()
    expect(dialog.getByRole('button', { name: '允许' })).toBeDisabled()
    expect(dialog.getByRole('button', { name: '拒绝' })).toBeEnabled()
    expect(dialog.queryByRole('button', { name: '本会话全部允许' })).toBeNull()
    expect(apiMocks.decide).not.toHaveBeenCalled()
    expect(apiMocks.decideRecord).not.toHaveBeenCalled()
    fireEvent.click(dialog.getByRole('button', { name: '拒绝' }))
    await waitFor(() => expect(apiMocks.decideRecord).toHaveBeenCalledWith('apr_local', 2, false))
    expect(apiMocks.decideRecord).toHaveBeenCalledTimes(1)
    expect(apiMocks.decide).not.toHaveBeenCalled()
  })

  it('元信息未知的审批：全自动档位不自动批准；只允许本次明确允许（不传记忆授权）', async () => {
    window.history.replaceState({}, '', '/?session=s1&permission=allow')
    // 空会话事件：不覆盖 URL 里的 permission=allow 档位
    apiMocks.getSession.mockResolvedValue(detailWith([]))
    apiMocks.approvals.mockResolvedValue([APPROVAL])
    render(<App />)
    const dialog = await screen.findByRole('dialog')
    expect(within(dialog).getByText('审批元信息未知')).toBeInTheDocument()
    expect(within(dialog).queryByRole('button', { name: '本会话全部允许' })).not.toBeInTheDocument()
    await new Promise((resolve) => setTimeout(resolve, 30))
    expect(apiMocks.decide).not.toHaveBeenCalled()
    fireEvent.click(within(dialog).getByRole('button', { name: '允许' }))
    await waitFor(() =>
      expect(apiMocks.decide).toHaveBeenCalledWith('s1', 'call_1', true, undefined),
    )
  })

  it('全自动档位只自动批准后端明确 must_confirm=false 的请求', async () => {
    window.history.replaceState({}, '', '/?session=s1&permission=allow')
    apiMocks.getSession.mockResolvedValue(detailWith([]))
    apiMocks.approvals.mockResolvedValue([
      { ...APPROVAL, must_confirm: false, rememberable: true, rememberable_known: true },
    ])
    apiMocks.decide.mockResolvedValue({ resolved: true })
    render(<App />)
    await waitFor(() =>
      expect(apiMocks.decide).toHaveBeenCalledWith(
        's1',
        'call_1',
        true,
        'allowed by permission=allow',
      ),
    )
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument()
  })
})


describe('站内通知补读', () => {
  beforeEach(() => {
    window.history.replaceState({}, '', '/')
    apiMocks.sessionStatus.mockResolvedValue({ status: 'idle' })
    apiMocks.subagents.mockResolvedValue({ items: [] })
  })
  const target = {
    task_id: 'old-task', goal_id: 'g1', source: 'unified', objective: '旧任务核对',
    task_status: 'unverified', phase: 'complete', status: 'completed', session_ids: ['s1'],
    primary_session_id: 's1', session_id: 's1', created_at: TS, updated_at: TS,
    actions: { pause: false, resume: false, clear: false, cancel_turn: false,
      cancel_driver: false, confirm: true, reverify: false, verify: true },
    title: '旧任务核对', cwd: '/repo', parent_session: null, drivable: false, reason: null,
    round_no: 1, max_rounds: 2, rounds_started: 1, revision: 1, blocker: null,
    completion_verified: false, verification_state: 'unverified', verification_source: null,
    verification_reason: null, pending_approvals: 0, running: false, driver_inflight: false,
    open_turn: null, verification: 'unverified', run_state: 'wait_verify', notify_state: 'read',
    requirements_version: 1,
  } satisfies TaskViewRecord
  const row: InboxNotification = {
    id: 'n1', source: 'task', type: 'task_completed', task_id: 'old-task', session_id: 's1',
    created_at: TS, title: '离线结果', body: '文档整理完毕', feedback: { read: false },
  }
  const bell = () => screen.getByRole('button', { name: /^通知中心/ })

  it('多个同步请求合并为在途和尾随各一次，慢查询也能落地', async () => {
    let resolve!: (rows: InboxNotification[]) => void
    apiMocks.notifications.mockReturnValueOnce(new Promise(done => { resolve = done }))
      .mockReturnValue(new Promise(() => undefined))
    render(<App />)
    await waitFor(() => expect(apiMocks.notifications).toHaveBeenCalledTimes(1))
    act(() => {
      for (let i = 0; i < 5; i++) document.dispatchEvent(new Event('visibilitychange'))
    })
    expect(apiMocks.notifications).toHaveBeenCalledTimes(1)
    await act(async () => { resolve([row]) })
    expect(bell()).toHaveAccessibleName('通知中心（1 条未读）')
    expect(apiMocks.notifications).toHaveBeenCalledTimes(2)
  })

  it('反馈被拒后清除两份记录，历史请求迟到也不能回填', async () => {
    let delayed!: (history: unknown) => void
    apiMocks.notifications.mockResolvedValue([row])
    apiMocks.noticesHistory.mockReturnValue(new Promise(done => { delayed = done }))
    apiMocks.markNotificationRead.mockRejectedValue(new ApiError(403, '无权访问'))
    render(<App />)
    act(() => streamMocks.streamNotices.mock.calls[0][0].onFrame({
      type: 'agent/notice', data: { text: '撤权前本地动态', source: 'task', sessionId: 's1' },
    }))
    fireEvent.click(await screen.findByRole('button', { name: '通知中心（1 条未读）' }))
    fireEvent.click(await screen.findByRole('button', { name: '标为已读' }))
    expect(await screen.findByText(/通知访问权限已失效/)).toBeInTheDocument()
    act(() => streamMocks.streamNotices.mock.calls[0][0].onFrame({
      type: 'agent/notice', data: { text: '权限失效后迟到', source: 'task', session_id: 's1' },
    }))
    expect(screen.queryByText('权限失效后迟到')).toBeNull()
    await act(async () => { delayed({ items: [{ id: 1, text: '旧动态' }], last_id: 1, ack_id: 0, unread: 1 }) })
    expect(screen.queryByText(row.body)).toBeNull()
    expect(screen.queryByText('旧动态')).toBeNull()
    expect(apiMocks.ackNotices).not.toHaveBeenCalled()
    apiMocks.noticesHistory.mockRejectedValue(new ApiError(503, '历史不可用'))
    fireEvent.click(screen.getByRole('button', { name: '刷新' }))
    fireEvent.click(await screen.findByRole('button', { name: '临时动态' }))
    expect(screen.queryByText('撤权前本地动态')).toBeNull()
    expect(screen.queryByText('权限失效后迟到')).toBeNull()
  })

  it('临时动态 ACK 缺失游标时只重读，不重复提交', async () => {
    apiMocks.noticesHistory.mockResolvedValue({ items: [{ id: 1, text: '临时通知', at: TS }],
      last_id: 1, ack_id: 0, unread: 1, persistent: false })
    apiMocks.ackNotices.mockResolvedValueOnce({}).mockRejectedValue(new Error('禁止重发'))
    render(<App />)
    fireEvent.click(await screen.findByRole('button', { name: '通知中心（1 条未读）' }))
    expect(await screen.findByText(/服务端未确认本次游标/)).toBeInTheDocument()
    expect(apiMocks.ackNotices).toHaveBeenCalledExactlyOnceWith(1)
    expect(bell()).toHaveAccessibleName('通知中心（1 条未读）')
  })

  it('旧版历史先到，迟到的 404 后才确认，ACK 在途重开只追认显式看过的新游标', async () => {
    let missing!: (err: Error) => void
    let ack!: (value: unknown) => void
    const history = (id: number) => ({ items: [{ id, type: 'task/changed', at: TS, text: `临时记录${id}` }],
      last_id: id, ack_id: 0, unread: 1, persistent: false })
    apiMocks.notifications.mockReturnValueOnce(new Promise((_, fail) => { missing = fail }))
    apiMocks.noticesHistory.mockResolvedValue(history(10))
    apiMocks.ackNotices.mockReturnValueOnce(new Promise(done => { ack = done }))
      .mockResolvedValue({ acked: 11, last_id: 12, unread: 1 })
    render(<App />)
    fireEvent.click(await screen.findByRole('button', { name: '通知中心（1 条未读）' }))
    expect(apiMocks.ackNotices).not.toHaveBeenCalled()
    await act(async () => { missing(new ApiError(404, '未提供')) })
    await waitFor(() => expect(apiMocks.ackNotices).toHaveBeenCalledWith(10))
    apiMocks.noticesHistory.mockResolvedValue(history(11))
    act(() => { document.dispatchEvent(new Event('visibilitychange')) })
    expect(await screen.findByText('临时记录11')).toBeInTheDocument()
    fireEvent.click(bell())
    fireEvent.click(bell())
    await waitFor(() => expect(apiMocks.notifications).toHaveBeenCalledTimes(4))
    apiMocks.noticesHistory.mockResolvedValue({ ...history(12), ack_id: 11 })
    await act(async () => { ack({ acked: 10, last_id: 11, unread: 1 }) })
    expect(apiMocks.ackNotices.mock.calls).toEqual([[10], [11]])
    expect((await screen.findByText('临时记录12')).closest('li')).toHaveClass('is-unread')
    expect(bell()).toHaveAccessibleName('通知中心（1 条未读）')
  })

  it('写回执丢失只核对一次，忽略更早的悬挂查询，不自动重发', async () => {
    let stale!: (rows: InboxNotification[]) => void
    apiMocks.notifications.mockResolvedValueOnce([row])
      .mockReturnValueOnce(new Promise(resolve => { stale = resolve }))
      .mockResolvedValue([{ ...row, feedback: { read: true } }])
    let reject!: (error: Error) => void
    apiMocks.markNotificationRead.mockReturnValue(new Promise((_, fail) => { reject = fail }))
    render(<App />)
    fireEvent.click(await screen.findByRole('button', { name: '通知中心（1 条未读）' }))
    const mark = await screen.findByRole('button', { name: '标为已读' })
    fireEvent.click(mark)
    fireEvent.click(mark)
    expect(apiMocks.markNotificationRead).toHaveBeenCalledExactlyOnceWith('n1', true)
    await act(async () => { reject(new ApiError(504, '超时')) })
    expect(await screen.findByText(/已读状态未确认/)).toBeInTheDocument()
    expect(await screen.findByRole('button', { name: '标为未读' })).toBeInTheDocument()
    await act(async () => { stale([row]) })
    expect(bell()).toHaveAccessibleName('通知中心')
    expect(apiMocks.markNotificationRead).toHaveBeenCalledTimes(1)
    expect(apiMocks.ackNotices).not.toHaveBeenCalled()
    expect(apiMocks.decide).not.toHaveBeenCalled()
  })

  it('联网重读持久记录及另一端的已读变化，不重复合并本页动态', async () => {
    apiMocks.notifications.mockResolvedValueOnce([]).mockResolvedValue([row])
    render(<App />)
    await waitFor(() => expect(apiMocks.notifications).toHaveBeenCalledTimes(1))
    act(() => { window.dispatchEvent(new Event('online')) })
    fireEvent.click(await screen.findByRole('button', { name: '通知中心（1 条未读）' }))
    expect(await screen.findAllByText(row.body)).toHaveLength(1)
    apiMocks.notifications.mockResolvedValue([{ ...row, feedback: { read: true } }])
    act(() => { document.dispatchEvent(new Event('visibilitychange')) })
    expect(await screen.findByRole('button', { name: '标为未读' })).toBeInTheDocument()
    expect(bell()).toHaveAccessibleName('通知中心')
    expect(apiMocks.markNotificationRead).not.toHaveBeenCalled()
  })

  it('不在第一页也按通知目标读取；同页换目标失败时不显示旧详情或首项操作', async () => {
    apiMocks.tasks.mockResolvedValue({ ...EMPTY_TASKS_PAGE, total: 2, next_cursor: 'second',
      items: [{ ...target, task_id: 'first-task', objective: '第一页任务' }] })
    apiMocks.notifications.mockResolvedValue([row, { ...row, id: 'n2', task_id: 'gone', body: '已移除的报告' }])
    apiMocks.task.mockImplementation(async id => {
      if (id === 'gone') throw new ApiError(404, '任务不可用')
      return target
    })
    render(<App />)
    fireEvent.click(await screen.findByRole('button', { name: '通知中心（2 条未读）' }))
    fireEvent.click(await screen.findByRole('button', { name: /文档整理完毕.*查看任务/ }))
    const detail = within(await screen.findByRole('region', { name: '任务详情' }))
    expect(await detail.findByRole('heading', { name: '旧任务核对' })).toBeInTheDocument()
    expect(apiMocks.task).toHaveBeenCalledWith('old-task', expect.any(AbortSignal))
    fireEvent.change(detail.getByLabelText('人工确认备注'), { target: { value: '只用于旧任务' } })
    fireEvent.click(bell())
    fireEvent.click(await screen.findByRole('button', { name: /文档整理完毕.*查看任务/ }))
    expect(detail.getByLabelText('人工确认备注')).toHaveValue('只用于旧任务')
    const list = within(screen.getByLabelText('任务列表'))
    fireEvent.click(await list.findByRole('button', { name: '确认已完成' }))
    await waitFor(() => expect(apiMocks.taskVerify).toHaveBeenCalledWith('first-task', { verified: true, reason: '人工核验通过' }))
    expect(detail.getByLabelText('人工确认备注')).toHaveValue('只用于旧任务')
    fireEvent.click(bell())
    fireEvent.click(await screen.findByRole('button', { name: /已移除的报告.*查看任务/ }))
    expect(await screen.findByText('任务不可用')).toBeInTheDocument()
    expect(screen.queryByRole('heading', { name: '旧任务核对' })).toBeNull()
    expect(apiMocks.task.mock.calls.some(([id]) => id === 'first-task')).toBe(false)
    expect(apiMocks.task).toHaveBeenCalledWith('gone', expect.any(AbortSignal))
    fireEvent.click(bell())
    fireEvent.click(await screen.findByRole('button', { name: /文档整理完毕.*查看任务/ }))
    expect(await screen.findByRole('heading', { name: '旧任务核对' })).toBeInTheDocument()
    expect(apiMocks.decide).not.toHaveBeenCalled()
    expect(streamMocks.streamTurn).not.toHaveBeenCalled()
  })

  it('同号摘要不能绕过拒绝或错号，单读成功后恢复可操作的详情', async () => {
    apiMocks.tasks.mockResolvedValue({ ...EMPTY_TASKS_PAGE, total: 1, items: [target] })
    apiMocks.notifications.mockResolvedValue([row])
    apiMocks.task.mockRejectedValueOnce(new ApiError(403, '任务访问被拒绝'))
      .mockResolvedValueOnce({ ...target, task_id: 'wrong' }).mockResolvedValue(target)
    render(<App />)
    fireEvent.click(await screen.findByRole('button', { name: '通知中心（1 条未读）' }))
    fireEvent.click(await screen.findByRole('button', { name: /文档整理完毕.*查看任务/ }))
    const list = within(screen.getByLabelText('任务列表'))
    expect(await screen.findByText('任务访问被拒绝')).toBeInTheDocument()
    expect(await list.findByRole('button', { name: '确认已完成' })).toBeDisabled()
    fireEvent.click(list.getByRole('button', { name: /旧任务核对/ }))
    expect(await screen.findByText(/返回的任务与所选任务不一致/)).toBeInTheDocument()
    expect(list.getByRole('button', { name: '确认已完成' })).toBeDisabled()
    expect(screen.queryByLabelText('人工确认备注')).toBeNull()
    fireEvent.click(screen.getByRole('button', { name: '重试读取' }))
    expect(await screen.findByLabelText('人工确认备注')).toBeInTheDocument()
    expect(list.getByRole('button', { name: '确认已完成' })).toBeEnabled()
    expect(apiMocks.taskVerify).not.toHaveBeenCalled()
  })

  it.each([false, true])('切走后按任务分别处理迟到拒绝，更晚的成功不可回退：%s', async newer => {
    const other = { ...target, task_id: 'other', objective: '另一项任务' }
    let reject!: (error: Error) => void
    apiMocks.tasks.mockResolvedValue({ ...EMPTY_TASKS_PAGE, total: 2, items: [target, other] })
    apiMocks.notifications.mockResolvedValue([row])
    apiMocks.task.mockReturnValueOnce(new Promise((_, fail) => { reject = fail }))
      .mockImplementation(async id => id === 'other' ? other : target)
    render(<App />)
    fireEvent.click(await screen.findByRole('button', { name: '通知中心（1 条未读）' }))
    fireEvent.click(await screen.findByRole('button', { name: /文档整理完毕.*查看任务/ }))
    const list = within(screen.getByLabelText('任务列表'))
    fireEvent.click(await list.findByRole('button', { name: /另一项任务/ }))
    expect(await screen.findByRole('heading', { name: '另一项任务' })).toBeInTheDocument()
    const pick = list.getByRole('button', { name: /旧任务核对/ })
    const quick = within(pick.closest('article')!).getByRole('button', { name: '确认已完成' })
    expect(quick).toBeDisabled()
    if (newer) {
      fireEvent.click(pick)
      expect(await screen.findByRole('heading', { name: '旧任务核对' })).toBeInTheDocument()
    }
    await act(async () => { reject(new ApiError(403, '旧读取被拒绝')) })
    if (newer) expect(quick).toBeEnabled()
    else expect(quick).toBeDisabled()
    expect(screen.getByRole('heading', { name: newer ? '旧任务核对' : '另一项任务' })).toBeInTheDocument()
    expect(apiMocks.taskVerify).not.toHaveBeenCalled()
  })

  it('快捷确认回执不明后按目标单读，成功刷新列表不能抹去错误或动用其他备注', async () => {
    const other = { ...target, task_id: 'other', objective: '另一项任务' }
    apiMocks.tasks.mockResolvedValue({ ...EMPTY_TASKS_PAGE, total: 1, items: [other] })
    apiMocks.notifications.mockResolvedValue([row])
    apiMocks.task.mockImplementation(async id => {
      if (id === 'other') throw new ApiError(403, '目标已不可用')
      return target
    })
    apiMocks.taskVerify.mockRejectedValue(new ApiError(504, '回执超时'))
    render(<App />)
    fireEvent.click(await screen.findByRole('button', { name: '通知中心（1 条未读）' }))
    fireEvent.click(await screen.findByRole('button', { name: /文档整理完毕.*查看任务/ }))
    fireEvent.change(await screen.findByLabelText('人工确认备注'), { target: { value: '保留备注' } })
    const list = within(screen.getByLabelText('任务列表'))
    fireEvent.click(await list.findByRole('button', { name: '确认已完成' }))
    await waitFor(() => expect(apiMocks.task).toHaveBeenCalledWith('other', expect.any(AbortSignal)))
    expect(await screen.findByText(/另一项任务：回执超时/)).toBeInTheDocument()
    await waitFor(() => expect(screen.getByRole('button', { name: '人工确认已完成' })).toBeEnabled())
    expect(await list.findByRole('button', { name: '确认已完成' })).toBeDisabled()
    expect(screen.getByLabelText('人工确认备注')).toHaveValue('保留备注')
    expect(apiMocks.taskVerify).toHaveBeenCalledExactlyOnceWith('other', { verified: true, reason: '人工核验通过' })
  })
})

describe('待办按本次打开的会话核对', () => {
  const request = { ...APPROVAL, must_confirm: false, rememberable: true, rememberable_known: true }
  const question = { session_id: 's1', question_id: 'q1', questions: [{ question: '要保留哪些目录？' }] }

  it('恢复历史 ask 档位前不使用默认 allow 提交决定', async () => {
    window.history.replaceState({}, '', '/?session=s1&permission=allow')
    let release!: (detail: SessionDetail) => void
    apiMocks.getSession.mockReturnValueOnce(new Promise<SessionDetail>(resolve => { release = resolve }))
    apiMocks.approvals.mockResolvedValue([request])
    render(<App />)
    await waitFor(() => expect(apiMocks.getSession).toHaveBeenCalled())
    expect(apiMocks.decide).not.toHaveBeenCalled()
    await act(async () => { release(detailWith([ev(1, 'turn/start', { permission: 'ask' })])) })
    expect(await screen.findByRole('dialog')).toBeInTheDocument()
    expect(screen.getByRole('combobox', { name: '操作权限' })).toHaveValue('ask')
    expect(apiMocks.decide).not.toHaveBeenCalled()
  })

  it('待办明确要求逐次确认或旧事件缺失字段时，历史记录不能放宽权限', async () => {
    window.history.replaceState({}, '', '/?session=s1&permission=allow')
    apiMocks.getSession.mockResolvedValue(detailWith([
      ev(1, 'approval/asked', { tool_call_id: 'call_1', must_confirm: false }),
      ev(2, 'approval/asked', { tool_call_id: 'call_2' }),
    ]))
    apiMocks.approvals.mockResolvedValue([
      { ...request, must_confirm: true }, { ...APPROVAL, tool_call_id: 'call_2' },
    ])
    render(<App />)
    const dialog = await screen.findByRole('dialog')
    expect(within(dialog).getByText('必须逐次确认')).toBeInTheDocument()
    expect(within(dialog).queryByRole('button', { name: '本会话全部允许' })).toBeNull()
    expect(apiMocks.decide).not.toHaveBeenCalled()
  })

  it('同名工具调用按授权记录逐个处理，另一端已决定时只重查不重发', async () => {
    window.history.replaceState({}, '', '/?session=s1&permission=ask')
    const first = { ...request, id: 'record-a', output_session: 'member-a' }
    const second = { ...request, id: 'record-b', output_session: 'member-b' }
    apiMocks.getSession.mockResolvedValue(detailWith([], { pending_approvals: [first, second] }))
    apiMocks.approvals.mockResolvedValueOnce([first, second]).mockResolvedValue([])
    apiMocks.decide.mockResolvedValueOnce({ resolved: true }).mockRejectedValueOnce(new ApiError(409, '已处理'))
    render(<App />)
    fireEvent.click(within(await screen.findByRole('dialog')).getByRole('button', { name: '拒绝' }))
    await screen.findByText('1 个待审批')
    expect(apiMocks.decide).toHaveBeenNthCalledWith(1, 's1', 'record-a', false, undefined)
    fireEvent.click(within(screen.getByRole('dialog')).getByRole('button', { name: '本会话全部允许' }))
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull())
    expect(apiMocks.decide).toHaveBeenNthCalledWith(2, 's1', 'record-b', true, 'allowed for session')
    expect(apiMocks.decide).toHaveBeenCalledTimes(2)
    expect(apiMocks.approvals).toHaveBeenCalledTimes(2)
    expect(screen.queryByText(/个待审批/)).toBeNull()
    expect(screen.getByRole('combobox', { name: '操作权限' })).toHaveValue('ask')
  })

  it('同一调用号下，旧事件的 false 不补到缺少确认标志的另一条授权', async () => {
    window.history.replaceState({}, '', '/?session=s1&permission=allow')
    apiMocks.getSession.mockResolvedValue(detailWith([
      ev(1, 'approval/asked', { tool_call_id: 'call_1', must_confirm: false }),
    ]))
    apiMocks.approvals.mockResolvedValue([{ ...request, id: 'a' }, { ...APPROVAL, id: 'b' }])
    apiMocks.decide.mockResolvedValue({ resolved: true })
    render(<App />)
    const dialog = await screen.findByRole('dialog')
    expect(within(dialog).getByText('审批元信息未知')).toBeInTheDocument()
    expect(apiMocks.decide).toHaveBeenCalledExactlyOnceWith('s1', 'a', true, 'allowed by permission=allow')
  })

  it('新轮询先展示在途审批，旧自动决定成功时按记录撤下，不能重复决定', async () => {
    window.history.replaceState({}, '', '/?session=s1&permission=allow')
    apiMocks.getSession.mockResolvedValue(detailWith([]))
    apiMocks.approvals.mockResolvedValue([{ ...request, id: 'a' }])
    let release!: (result: { resolved: boolean }) => void
    apiMocks.decide.mockReturnValueOnce(new Promise(resolve => { release = resolve }))
    render(<App />)
    await waitFor(() => expect(apiMocks.decide).toHaveBeenCalledTimes(1))
    act(() => streamMocks.streamNotices.mock.calls[0][0].onFrame({
      type: 'task/approval-requested', data: { session_id: 's1', tool_call_id: 'call_1' },
    }))
    const dialog = await screen.findByRole('dialog')
    fireEvent.click(within(dialog).getByRole('button', { name: '允许' }))
    await act(async () => { release({ resolved: true }) })
    expect(screen.queryByRole('dialog')).toBeNull()
    expect(apiMocks.decide).toHaveBeenCalledExactlyOnceWith('s1', 'a', true, 'allowed by permission=allow')
  })

  it('本会话全部允许不写入新会话默认权限，也不替下一会话提交审批', async () => {
    window.history.replaceState({}, '', '/?session=s1&permission=ask')
    localStorage.setItem('ua.permission', 'ask')
    const other = { ...META, session_id: 's2', title: '另一个项目', cwd: '/other' }
    apiMocks.listSessions.mockResolvedValue([META, other])
    apiMocks.getSession.mockImplementation(async id => detailWith([], { meta: id === 's2' ? other : META }))
    apiMocks.approvals.mockImplementation(async id => [{ ...request, id: `record-${id}` }])
    apiMocks.decide.mockResolvedValue({ resolved: true })
    render(<App />)
    fireEvent.click(within(await screen.findByRole('dialog')).getByText('本会话全部允许'))
    await waitFor(() => expect(screen.getByRole('combobox', { name: '操作权限' })).toHaveValue('allow'))
    expect(localStorage.getItem('ua.permission')).toBe('ask')
    const sidebar = within(screen.getByRole('complementary', { name: '会话' }))
    fireEvent.click(await sidebar.findByText('另一个项目'))
    await waitFor(() => expect(apiMocks.approvals).toHaveBeenCalledWith('s2'))
    expect(await screen.findByRole('dialog')).toBeInTheDocument()
    expect(screen.getByRole('combobox', { name: '操作权限' })).toHaveValue('ask')
    expect(apiMocks.decide).toHaveBeenCalledTimes(1)
  })

  it('切走再切回时，旧审批成功回执不改变新页面的档位和待办', async () => {
    window.history.replaceState({}, '', '/?session=s1&permission=ask')
    const other = { ...META, session_id: 's2', title: '另一个项目', cwd: '/other' }
    apiMocks.listSessions.mockResolvedValue([META, other])
    apiMocks.getSession.mockImplementation(async id => detailWith([], { meta: id === 's2' ? other : META }))
    apiMocks.approvals.mockImplementation(async id => id === 's1' ? [request] : [])
    let release!: (result: { resolved: boolean }) => void
    apiMocks.decide.mockReturnValueOnce(new Promise(resolve => { release = resolve }))
    render(<App />)
    fireEvent.click(within(await screen.findByRole('dialog')).getByText('本会话全部允许'))
    await waitFor(() => expect(apiMocks.decide).toHaveBeenCalledTimes(1))
    const sidebar = within(screen.getByRole('complementary', { name: '会话' }))
    fireEvent.click(await sidebar.findByText('另一个项目'))
    await waitFor(() => expect(apiMocks.approvals).toHaveBeenCalledWith('s2'))
    expect(screen.queryByRole('dialog')).toBeNull()
    fireEvent.click(await sidebar.findByText(META.title!))
    await screen.findByRole('dialog')
    await act(async () => { release({ resolved: true }) })
    expect(screen.getByRole('combobox', { name: '操作权限' })).toHaveValue('ask')
    expect(screen.getByRole('dialog')).toBeInTheDocument()
    expect(apiMocks.decide).toHaveBeenCalledTimes(1)
  })

  it('回答只提交一次，回执 ID 不符时重查并保留答案，确认后忽略迟到的旧轮询', async () => {
    window.history.replaceState({}, '', '/?session=s1')
    apiMocks.getSession.mockResolvedValue(detailWith([], { pending_questions: [question] }))
    let stale!: (rows: typeof question[]) => void
    apiMocks.questions.mockReturnValueOnce(new Promise(resolve => { stale = resolve })).mockResolvedValue([question])
    let release!: (result: { resolved: boolean; question_id: string }) => void
    apiMocks.answerQuestion.mockReturnValueOnce(new Promise(resolve => { release = resolve }))
      .mockResolvedValue({ resolved: true, question_id: 'q1' })
    render(<App />)
    const input = await screen.findByLabelText('要保留哪些目录？')
    fireEvent.change(input, { target: { value: 'docs' } })
    const submit = screen.getByRole('button', { name: '提交' })
    fireEvent.click(submit)
    fireEvent.click(submit)
    expect(apiMocks.answerQuestion).toHaveBeenCalledExactlyOnceWith('s1', 'q1', ['docs'])
    await act(async () => { release({ resolved: true, question_id: 'other' }) })
    expect(apiMocks.questions).toHaveBeenCalledTimes(2)
    expect(screen.getByLabelText('要保留哪些目录？')).toHaveValue('docs')
    fireEvent.click(submit)
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull())
    await act(async () => { stale([question]) })
    expect(screen.queryByRole('dialog')).toBeNull()
    expect(apiMocks.answerQuestion).toHaveBeenCalledTimes(2)
  })

  it('成功的回答回执本身使更早发起的待答轮询失效', async () => {
    window.history.replaceState({}, '', '/?session=s1')
    apiMocks.getSession.mockResolvedValue(detailWith([], { pending_questions: [question] }))
    let stale!: (rows: typeof question[]) => void
    apiMocks.questions.mockReturnValueOnce(new Promise(resolve => { stale = resolve }))
    apiMocks.answerQuestion.mockResolvedValue({ resolved: true, question_id: 'q1' })
    render(<App />)
    const input = await screen.findByLabelText('要保留哪些目录？')
    await waitFor(() => expect(apiMocks.questions).toHaveBeenCalledTimes(1))
    fireEvent.change(input, { target: { value: 'src' } })
    fireEvent.click(screen.getByRole('button', { name: '提交' }))
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull())
    await act(async () => { stale([question]) })
    expect(screen.queryByRole('dialog')).toBeNull()
    expect(apiMocks.answerQuestion).toHaveBeenCalledExactlyOnceWith('s1', 'q1', ['src'])
    expect(apiMocks.questions).toHaveBeenCalledTimes(1)
  })

  it('上一题的迟到回执不撤销下一题的稍后回答', async () => {
    window.history.replaceState({}, '', '/?session=s1')
    apiMocks.getSession.mockResolvedValue(detailWith([], { pending_questions: [question] }))
    let next!: (rows: typeof question[]) => void
    apiMocks.questions.mockReturnValueOnce(new Promise(resolve => { next = resolve }))
    let release!: (result: { resolved: boolean; question_id: string }) => void
    apiMocks.answerQuestion.mockReturnValueOnce(new Promise(resolve => { release = resolve }))
    render(<App />)
    const input = await screen.findByLabelText('要保留哪些目录？')
    fireEvent.change(input, { target: { value: 'src' } })
    fireEvent.click(screen.getByRole('button', { name: '提交' }))
    await act(async () => { next([{ ...question, question_id: 'q2', questions: [{ question: '还需要报告吗？' }] }]) })
    expect(await screen.findByLabelText('还需要报告吗？')).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: '稍后回答' }))
    expect(screen.queryByRole('dialog')).toBeNull()
    await act(async () => { release({ resolved: true, question_id: 'q1' }) })
    expect(screen.queryByRole('dialog')).toBeNull()
    expect(apiMocks.answerQuestion).toHaveBeenCalledExactlyOnceWith('s1', 'q1', ['src'])
  })
})

describe('停止请求与服务端事实', () => {
  function holdStreams() {
    const turns = new Map<string, {
      signal: AbortSignal
      frame: (frame: StreamFrame) => void
      finish: () => void
    }>()
    streamMocks.streamTurn.mockImplementation(
      (id: string, _text: string, options: {
        onFrame: (frame: StreamFrame) => void
        signal: AbortSignal
      }) => new Promise<void>((resolve) => {
        turns.set(id, { signal: options.signal, frame: options.onFrame, finish: resolve })
        options.onFrame({ type: 'agent/turn-start', data: { turn: 1, permission: 'ask' } })
      }),
    )
    return turns
  }

  async function finishStreams(turns: ReturnType<typeof holdStreams>) {
    await act(async () => {
      for (const turn of turns.values()) {
        turn.frame({ type: 'agent/turn-end', data: { turn: 1, reason: 'cancelled', steps: 1 } })
        turn.finish()
      }
    })
  }

  it('停止请求失败仍观察真实流并明确提示失败', async () => {
    window.history.replaceState({}, '', '/?session=s1')
    apiMocks.getSession.mockResolvedValue(detailWith([]))
    apiMocks.cancel.mockRejectedValue(new Error('cancel failed'))
    const turns = holdStreams()
    render(<App />)
    try {
      await waitFor(() => expect(apiMocks.getSession).toHaveBeenCalled())
      await userEvent.setup().type(screen.getByLabelText('输入消息'), '继续{Enter}')
      await waitFor(() => expect(turns.has('s1')).toBe(true))
      fireEvent.click(screen.getByRole('button', { name: '停止生成' }))
      await waitFor(() => expect(apiMocks.cancel).toHaveBeenCalledWith('s1'))
      await act(async () => { await Promise.resolve() })
      expect(turns.get('s1')!.signal.aborted).toBe(false)
      expect(await screen.findByText(/停止请求未确认.*cancel failed/)).toBeInTheDocument()
      expect(screen.getByRole('button', { name: '停止生成' })).toBeInTheDocument()
    } finally {
      await finishStreams(turns)
    }
  })

  it('停止请求去重，受理后等待真实结束而不提前断开流', async () => {
    window.history.replaceState({}, '', '/?session=s1')
    apiMocks.getSession.mockResolvedValue(detailWith([]))
    let accept!: (result: { cancelled: boolean }) => void
    apiMocks.cancel.mockImplementation(() => new Promise(resolve => { accept = resolve }))
    const turns = holdStreams()
    render(<App />)
    try {
      await waitFor(() => expect(apiMocks.getSession).toHaveBeenCalled())
      await userEvent.setup().type(screen.getByLabelText('输入消息'), '继续{Enter}')
      await waitFor(() => expect(turns.has('s1')).toBe(true))
      const stop = screen.getByRole('button', { name: '停止生成' })
      fireEvent.click(stop)
      fireEvent.click(stop)
      expect(apiMocks.cancel).toHaveBeenCalledTimes(1)
      await act(async () => { accept({ cancelled: true }) })
      expect(turns.get('s1')!.signal.aborted).toBe(false)
      expect(screen.getByText(/停止请求已受理.*等待服务端/)).toBeInTheDocument()
      expect(screen.getByRole('button', { name: '停止生成' })).toBeInTheDocument()
    } finally {
      await finishStreams(turns)
    }
    await waitFor(() => expect(screen.queryByRole('button', { name: '停止生成' })).toBeNull())
  })

  it.each(['success', 'failure'] as const)('旧会话停止回包%s不影响新会话的流', async (outcome) => {
    window.history.replaceState({}, '', '/?session=s1')
    const other = { ...META, session_id: 's2', title: '另一个项目', cwd: '/other' }
    apiMocks.listSessions.mockResolvedValue([META, other])
    apiMocks.getSession.mockImplementation(async id => ({
      ...detailWith([]), meta: id === 's2' ? other : META,
    }))
    let accept!: (result: { cancelled: boolean }) => void
    let reject!: (error: Error) => void
    apiMocks.cancel.mockImplementation(() => new Promise((resolve, fail) => {
      accept = resolve
      reject = fail
    }))
    const turns = holdStreams()
    render(<App />)
    try {
      await waitFor(() => expect(apiMocks.getSession).toHaveBeenCalled())
      await userEvent.setup().type(screen.getByLabelText('输入消息'), '第一轮{Enter}')
      await waitFor(() => expect(turns.has('s1')).toBe(true))
      fireEvent.click(screen.getByRole('button', { name: '停止生成' }))
      await waitFor(() => expect(apiMocks.cancel).toHaveBeenCalledWith('s1'))
      const sidebar = within(screen.getByRole('complementary', { name: '会话' }))
      fireEvent.click(await sidebar.findByText('另一个项目'))
      await waitFor(() => expect(apiMocks.getSession).toHaveBeenCalledWith('s2', expect.anything()))
      await userEvent.setup().type(screen.getByLabelText('输入消息'), '第二轮{Enter}')
      await waitFor(() => expect(turns.has('s2')).toBe(true))
      await act(async () => {
        if (outcome === 'success') accept({ cancelled: true })
        else reject(new Error('old cancel failed'))
      })
      expect(turns.get('s2')!.signal.aborted).toBe(false)
      expect(screen.getByRole('button', { name: '停止生成' })).toBeInTheDocument()
      expect(screen.queryByText(/old cancel failed/)).toBeNull()
      expect(screen.queryByText(/停止请求已受理/)).toBeNull()
      expect(apiMocks.cancel).toHaveBeenCalledTimes(1)
    } finally {
      await finishStreams(turns)
    }
  })
})

// FE-ROOT-003 and FE-DRAFT-002 regressions authored in this increment; NOT_RUN.
describe('App: browse-root recovery and send receipt boundaries', () => {
  function projectFixtures() {
    const first = { ...META, cwd: '/repo' }
    const other = { ...META, session_id: 's2', title: '另一个项目', cwd: '/other' }
    apiMocks.listSessions.mockResolvedValue([first, other])
    apiMocks.getSession.mockImplementation(async (id: string) => detailWith(HISTORY_EVENTS, {
      meta: id === 's2' ? other : first,
    }))
    apiMocks.file.mockResolvedValue({
      kind: 'text', content: 'other-root-content', size: 18, lines: 1, mime: 'text/plain', truncated: false,
    })
  }

  it.each([false, true])('restores an explicitly browsed root different from session cwd after remount, file=%s', async file => {
    window.history.replaceState({}, '', '/?session=s1')
    projectFixtures()
    const view = render(<App />)
    const otherGroup = await screen.findByTitle('项目：other')
    fireEvent.contextMenu(otherGroup)
    fireEvent.click(within(await screen.findByRole('menu', { name: 'other 工作区操作' })).getByRole('menuitem', { name: '查看文件' }))
    let pane = await screen.findByRole('region', { name: '代码工作区' })
    await within(pane).findByText('README.md')
    expect(apiMocks.tree).toHaveBeenCalledWith('.', '/other')
    if (file) {
      fireEvent.click(within(pane).getByText('README.md'))
      await waitFor(() => expect(apiMocks.file).toHaveBeenCalledWith('README.md', '/other'))
    }
    const deepLink = new URL(window.location.href)
    expect(deepLink.searchParams.get('root')).toBe('/other')
    expect(deepLink.searchParams.get('session')).toBe('s1')
    expect(deepLink.searchParams.get(file ? 'file' : 'browse')).toBe(file ? 'README.md' : '1')
    view.unmount()
    apiMocks.tree.mockClear()
    apiMocks.file.mockClear()
    render(<App />)
    pane = await screen.findByRole('region', { name: '代码工作区' })
    // Preview links initially collapse the tree; explicitly reopen it before asserting its request scope.
    if (file) fireEvent.click(within(pane).getByTitle('项目'))
    await waitFor(() => expect(apiMocks.tree).toHaveBeenCalledWith('.', '/other'))
    if (file) {
      await waitFor(() => expect(apiMocks.file).toHaveBeenCalledWith('README.md', '/other'))
      expect(await within(pane).findByLabelText('编辑代码')).toHaveValue('other-root-content')
      expect(apiMocks.file).not.toHaveBeenCalledWith('README.md', '/repo')
    }
    expect(apiMocks.switchWorkspace).not.toHaveBeenCalled()
    expect(new URL(window.location.href).searchParams.get('session')).toBe('s1')
  })

  it.each(['close', 'header', 'session'])('clears an explicit root through the existing %s lifecycle', async action => {
    window.history.replaceState({}, '', '/?session=s1&file=README.md&root=%2Fother')
    projectFixtures()
    render(<App />)
    await waitFor(() => expect(apiMocks.file).toHaveBeenCalledWith('README.md', '/other'))
    await screen.findByText('另一个项目')
    if (action === 'close') fireEvent.click(screen.getByRole('button', { name: '关闭代码工作区' }))
    if (action === 'header') fireEvent.click(screen.getByRole('button', { name: '浏览工作区文件' }))
    if (action === 'session') fireEvent.click(screen.getByText('另一个项目'))
    expect(new URL(window.location.href).searchParams.has('root')).toBe(false)
    expect(new URL(window.location.href).searchParams.has('file')).toBe(false)
    if (action === 'header') {
      expect(new URL(window.location.href).searchParams.get('browse')).toBe('1')
      await waitFor(() => expect(apiMocks.tree).toHaveBeenCalledWith('.', '/repo'))
    } else {
      expect(screen.queryByRole('region', { name: '代码工作区' })).toBeNull()
      expect(new URL(window.location.href).searchParams.has('browse')).toBe(false)
    }
  })

  it('keeps the home draft if session creation fails and never attempts a message POST', async () => {
    window.history.replaceState({}, '', '/')
    apiMocks.createSession.mockRejectedValue(new Error('新建失败'))
    render(<App />)
    const input = screen.getByLabelText('输入消息')
    fireEvent.change(input, { target: { value: '首页未发送内容' } })
    fireEvent.keyDown(input, { key: 'Enter' })
    await screen.findByText(/草稿与附件已保留/)
    expect(screen.getByLabelText('输入消息')).toHaveValue('首页未发送内容')
    expect(apiMocks.createSession).toHaveBeenCalledTimes(1)
    expect(streamMocks.streamTurn).not.toHaveBeenCalled()
  })

  it.each(['reject', 'error-notice'])('keeps a session draft after %s without replaying the POST', async mode => {
    window.history.replaceState({}, '', '/?session=s1')
    if (mode === 'reject') streamMocks.streamTurn.mockRejectedValue(new Error('请求未确认'))
    else streamMocks.streamTurn.mockImplementation(async (_id, _text, { onFrame }) => {
      onFrame({ type: 'agent/notice', data: { text: '这一轮没跑起来', source: 'error' } })
    })
    render(<App />)
    await waitFor(() => expect(apiMocks.getSession).toHaveBeenCalled())
    const input = screen.getByLabelText('输入消息')
    fireEvent.change(input, { target: { value: '失败后还在的文字' } })
    fireEvent.keyDown(input, { key: 'Enter' })
    await screen.findByText(/草稿与附件已保留/)
    expect(input).toHaveValue('失败后还在的文字')
    expect(streamMocks.streamTurn).toHaveBeenCalledTimes(1)
  })

  it('releases only the submitted draft on durable turn-start, while generation is still running', async () => {
    window.history.replaceState({}, '', '/?session=s1')
    let onFrame!: (frame: StreamFrame) => void
    let release!: () => void
    streamMocks.streamTurn.mockImplementation(async (_id, _text, options) => {
      onFrame = options.onFrame
      await new Promise<void>(resolve => { release = resolve })
    })
    render(<App />)
    await waitFor(() => expect(apiMocks.getSession).toHaveBeenCalled())
    const input = screen.getByLabelText('输入消息')
    fireEvent.change(input, { target: { value: '提交内容' } })
    fireEvent.keyDown(input, { key: 'Enter' })
    try {
      await waitFor(() => expect(streamMocks.streamTurn).toHaveBeenCalledTimes(1))
      expect(input).toHaveValue('提交内容')
      fireEvent.keyDown(input, { key: 'Enter' })
      expect(apiMocks.steer).not.toHaveBeenCalled()
      await act(async () => { onFrame({ type: 'agent/turn-start', data: { turn: 2, permission: 'ask' } }) })
      await waitFor(() => expect(input).toHaveValue(''))
      expect(screen.getByRole('button', { name: '停止生成' })).toBeInTheDocument()
      fireEvent.change(input, { target: { value: '生成期间的新草稿' } })
      await act(async () => {
        onFrame({ type: 'agent/turn-end', data: { turn: 2, reason: 'completed' } })
        release()
      })
      expect(input).toHaveValue('生成期间的新草稿')
    } finally {
      release?.()
    }
  })

  it.each([false, true])('home auto-creation retains/transfers the same draft until a real receipt, accepted=%s', async accepted => {
    window.history.replaceState({}, '', '/')
    const created = { ...META, session_id: 'created', title: '新会话', personal: true, cwd: null }
    apiMocks.createSession.mockResolvedValue(created)
    apiMocks.getSession.mockResolvedValue(detailWith([], { meta: created }))
    apiMocks.listSessions.mockResolvedValue([created])
    let onFrame!: (frame: StreamFrame) => void
    let release!: () => void
    streamMocks.streamTurn.mockImplementation(async (_id, _text, options) => {
      onFrame = options.onFrame
      await new Promise<void>(resolve => { release = resolve })
    })
    render(<App />)
    fireEvent.change(screen.getByLabelText('输入消息'), { target: { value: '首页转会话' } })
    fireEvent.keyDown(screen.getByLabelText('输入消息'), { key: 'Enter' })
    try {
      await waitFor(() => expect(streamMocks.streamTurn).toHaveBeenCalledTimes(1))
      expect(new URL(window.location.href).searchParams.get('session')).toBe('created')
      expect(screen.getByLabelText('输入消息')).toHaveValue('首页转会话')
      await act(async () => {
        if (accepted) onFrame({ type: 'agent/turn-start', data: { turn: 1, permission: 'allow' } })
        else onFrame({ type: 'agent/notice', data: { text: '运行前失败', source: 'error' } })
        release()
      })
      await waitFor(() => expect(screen.getByLabelText('输入消息')).toHaveValue(accepted ? '' : '首页转会话'))
      expect(streamMocks.streamTurn).toHaveBeenCalledTimes(1)
      expect(apiMocks.createSession).toHaveBeenCalledTimes(1)
    } finally {
      release?.()
    }
  })

  it.each([320, 390])('mobile %spx deep-link/remount/return reuses the real file panel and preserves chat draft', async width => {
    vi.stubGlobal('matchMedia', vi.fn((query: string) => ({
      matches: query.includes('max-width') && width <= 720, media: query,
      addEventListener: vi.fn(), removeEventListener: vi.fn(), addListener: vi.fn(), removeListener: vi.fn(),
    })))
    window.history.replaceState({}, '', '/?session=s1&file=README.md&root=%2Fother')
    projectFixtures()
    const first = render(<App />)
    await waitFor(() => expect(apiMocks.file).toHaveBeenCalledWith('README.md', '/other'))
    expect(await screen.findByRole('region', { name: '代码工作区' })).toBeInTheDocument()
    first.unmount()
    apiMocks.file.mockClear()
    render(<App />)
    await waitFor(() => expect(apiMocks.file).toHaveBeenCalledWith('README.md', '/other'))
    // File loading is independent from URL session hydration; edit only the restored session's composer.
    await screen.findByText('好，我来查。')
    const input = screen.getByLabelText('输入消息')
    fireEvent.change(input, { target: { value: '返回聊天后继续编辑' } })
    fireEvent.click(screen.getByRole('button', { name: '关闭代码工作区' }))
    expect(screen.queryByRole('region', { name: '代码工作区' })).toBeNull()
    expect(screen.getByLabelText('输入消息')).toBe(input)
    expect(input).toHaveValue('返回聊天后继续编辑')
    const url = new URL(window.location.href)
    expect(url.searchParams.get('session')).toBe('s1')
    for (const key of ['file', 'browse', 'root']) expect(url.searchParams.has(key)).toBe(false)
    expect(apiMocks.switchWorkspace).not.toHaveBeenCalled()
    expect(streamMocks.streamTurn).not.toHaveBeenCalled()
  })

  it('ignores legacy terminal-open preference; only explicit open creates a PTY and remount never restores it', async () => {
    window.history.replaceState({}, '', '/?session=s1')
    localStorage.setItem('ua.terminal.open', '1')
    projectFixtures()
    const first = render(<App />)
    await waitFor(() => expect(apiMocks.getSession).toHaveBeenCalled())
    expect(terminalLifecycle.opened).not.toHaveBeenCalled()
    fireEvent.keyDown(window, { key: '`', ctrlKey: true })
    expect(screen.getByTestId('terminal-boundary')).toHaveTextContent('/repo')
    expect(terminalLifecycle.opened).toHaveBeenCalledTimes(1)
    first.unmount()
    expect(terminalLifecycle.closed).toHaveBeenCalledTimes(1)
    render(<App />)
    await waitFor(() => expect(apiMocks.getSession).toHaveBeenCalledTimes(2))
    expect(screen.queryByTestId('terminal-boundary')).toBeNull()
    expect(terminalLifecycle.opened).toHaveBeenCalledTimes(1)
  })

  it.each(['session', 'settings', 'teams', 'browse-root'])('closes the editor PTY on %s without silently creating a replacement', async action => {
    window.history.replaceState({}, '', '/?session=s1&file=README.md')
    projectFixtures()
    render(<App />)
    await waitFor(() => expect(apiMocks.file).toHaveBeenCalledWith('README.md', '/repo'))
    await screen.findByText('另一个项目')
    fireEvent.keyDown(window, { key: '`', ctrlKey: true })
    expect(screen.getByTestId('terminal-boundary')).toBeInTheDocument()
    if (action === 'session') fireEvent.click(screen.getByText('另一个项目'))
    if (action === 'settings') {
      fireEvent.click(screen.getByRole('button', { name: '设置' }))
      fireEvent.keyDown(document, { key: 'Escape' })
    }
    if (action === 'teams') fireEvent.click(screen.getAllByRole('button', { name: '团队工作台' })[0])
    if (action === 'browse-root') {
      fireEvent.contextMenu(screen.getByTitle('项目：other'))
      fireEvent.click(within(await screen.findByRole('menu', { name: 'other 工作区操作' })).getByRole('menuitem', { name: '查看文件' }))
      await waitFor(() => expect(apiMocks.tree).toHaveBeenCalledWith('.', '/other'))
    }
    expect(screen.queryByTestId('terminal-boundary')).toBeNull()
    expect(terminalLifecycle.opened).toHaveBeenCalledTimes(1)
    expect(terminalLifecycle.closed).toHaveBeenCalledTimes(1)
    if (action === 'teams') {
      fireEvent.keyDown(window, { key: '`', ctrlKey: true })
      expect(screen.queryByTestId('terminal-boundary')).toBeNull()
      expect(terminalLifecycle.opened).toHaveBeenCalledTimes(1)
      expect(terminalLifecycle.closed).toHaveBeenCalledTimes(1)
      fireEvent.click(screen.getByRole('button', { name: '普通对话' }))
      expect(screen.queryByTestId('terminal-boundary')).toBeNull()
      expect(terminalLifecycle.opened).toHaveBeenCalledTimes(1)
      fireEvent.keyDown(window, { key: '`', metaKey: true })
      expect(terminalLifecycle.opened).toHaveBeenCalledTimes(2)
    }
    expect(apiMocks.switchWorkspace).not.toHaveBeenCalled()
  })

  it('drops the group PTY on full monitor and ignores shortcuts until chat is interactive', async () => {
    window.history.replaceState({}, '', '/?session=s1')
    const meta = { ...META, kind: 'group' as const, cwd: '/repo' }
    apiMocks.listSessions.mockResolvedValue([meta])
    apiMocks.getSession.mockResolvedValue(detailWith(HISTORY_EVENTS, { meta }))
    render(<App />)
    await screen.findByText('好，我来查。')
    fireEvent.click(await screen.findByTitle('资源监控'))
    fireEvent.keyDown(window, { key: '`', ctrlKey: true })
    expect(terminalLifecycle.opened).toHaveBeenCalledTimes(1)
    fireEvent.click(screen.getByTitle('展开全景看板'))
    expect(terminalLifecycle.closed).toHaveBeenCalledTimes(1)
    fireEvent.keyDown(window, { key: '`', metaKey: true })
    expect(screen.queryByTestId('terminal-boundary')).toBeNull()
    fireEvent.click(screen.getByTitle('切回侧栏'))
    expect(screen.queryByTestId('terminal-boundary')).toBeNull()
    expect(terminalLifecycle.opened).toHaveBeenCalledTimes(1)
    fireEvent.keyDown(window, { key: '`', ctrlKey: true })
    expect(terminalLifecycle.opened).toHaveBeenCalledTimes(2)
  })

  it('successful session workspace change closes the dock PTY before the new file context is mounted', async () => {
    window.history.replaceState({}, '', '/?session=s1')
    projectFixtures()
    const options = [
      { path: '/repo', name: 'repo', current: true, exists: true },
      { path: '/other', name: 'other', current: false, exists: true },
    ]
    apiMocks.workspaces.mockResolvedValue({ current: '/repo', options })
    let failRefresh!: (reason: Error) => void
    apiMocks.setSessionWorkspace.mockImplementation(async () => {
      apiMocks.listSessions.mockReturnValueOnce(new Promise<SessionMeta[]>((_resolve, reject) => { failRefresh = reject }))
      apiMocks.workspaces.mockResolvedValue({ current: '/other', options })
      return { ...META, cwd: '/other' }
    })
    render(<App />)
    await screen.findByTitle('项目：repo')
    await screen.findByText('好，我来查。')
    fireEvent.keyDown(window, { key: '`', ctrlKey: true })
    expect(screen.getByTestId('terminal-boundary')).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: 'repo' }))
    const dialog = await screen.findByRole('dialog', { name: '选择会话工作区' })
    fireEvent.click(await within(dialog).findByRole('radio', { name: /other/ }))
    fireEvent.click(within(dialog).getByRole('button', { name: '挂载到会话' }))
    await waitFor(() => expect(apiMocks.setSessionWorkspace).toHaveBeenCalledWith('s1', { path: '/other', worktree: false }))
    await waitFor(() => expect(screen.queryByTestId('terminal-boundary')).toBeNull())
    expect(terminalLifecycle.opened).toHaveBeenCalledTimes(1)
    expect(terminalLifecycle.closed).toHaveBeenCalledTimes(1)
    await act(async () => { failRefresh(new Error('refresh failed')) })
    fireEvent.click(screen.getByRole('button', { name: '浏览工作区文件' }))
    await waitFor(() => expect(apiMocks.tree).toHaveBeenCalledWith('.', '/other'))
    expect(apiMocks.tree).not.toHaveBeenCalledWith('.', '/repo')
    expect(terminalLifecycle.opened).toHaveBeenCalledTimes(1)
  })
})

describe('AuthBoundary + App: re-pair without crossing the previous request lifetime', () => {
  function start(url: string) {
    window.history.replaceState({}, '', url)
    apiMocks.identity.mockResolvedValue({ owner_id: 'owner', device: { id: 'desktop', name: '电脑' } })
    render(<AuthBoundary><App /></AuthBoundary>)
  }

  async function expire() {
    apiMocks.identity.mockRejectedValueOnce(new ApiError(403, '过期', { code: 'ADMIN_TOKEN_INVALID' }))
    await act(async () => requestAuthCheck())
    await screen.findByText('登录已失效，请重新配对')
    expect(screen.queryByLabelText('输入消息')).toBeNull()
  }

  async function pairAgain() {
    apiMocks.pairDevice.mockResolvedValue({ status: 'ok' })
    apiMocks.identity.mockResolvedValue({ owner_id: 'owner', device: { id: 'new', name: '重配设备' } })
    fireEvent.change(screen.getByLabelText('设备名称'), { target: { value: '重配设备' } })
    fireEvent.change(screen.getByLabelText('一次性配对码'), { target: { value: 'fixture' } })
    fireEvent.click(screen.getByText('配对并进入'))
    await waitFor(() => expect(apiMocks.pairDevice).toHaveBeenCalledTimes(1))
  }

  it('重配后保留未决记录的核对入口，即使已离开待办列表也绝不补写', async () => {
    apiMocks.getSession.mockResolvedValue(detailWith([]))
    apiMocks.approvals.mockResolvedValue([RECORD])
    apiMocks.decideRecord.mockRejectedValue(new ApiError(0, '断线'))
    apiMocks.approvalRecords.mockRejectedValueOnce(new ApiError(0, '离线'))
    start('/?session=s1&permission=ask')
    fireEvent.click(await screen.findByText('允许'))
    await screen.findByText('重新核对')
    await expire()
    apiMocks.approvals.mockResolvedValue([])
    apiMocks.approvalRecords.mockImplementation(async id => id ? [{ ...RECORD, status: 'approved' }] : [])
    await pairAgain()
    fireEvent.click(await screen.findByRole('button', { name: '审批中心' }))
    await screen.findByText('当前没有待审批请求。')
    fireEvent.click(await screen.findByText('重新核对'))
    expect(await screen.findByText(/回查结果：已批准/)).toBeInTheDocument()
    expect(apiMocks.approvalRecords).toHaveBeenLastCalledWith('apr_local')
    expect(apiMocks.decideRecord).toHaveBeenCalledTimes(1)
    expect(apiMocks.decide).not.toHaveBeenCalled()
  })

  function submit(text: string) {
    const input = screen.getByLabelText('输入消息')
    fireEvent.change(input, { target: { value: text } })
    fireEvent.keyDown(input, { key: 'Enter' })
  }

  it('releases pending steer on identity loss, keeps text even after a late receipt, aborts observation only', async () => {
    let release!: () => void
    let signal!: AbortSignal
    let complete!: () => void
    streamMocks.streamTurn.mockImplementation(async (_id, _text, options) => {
      signal = options.signal
      options.onFrame({ type: 'agent/turn-start', data: { turn: 2, permission: 'ask' } })
      await new Promise<void>(resolve => { release = resolve })
    })
    apiMocks.steer.mockImplementation(() => new Promise(resolve => {
      complete = () => resolve({ id: 'late', pending_next_step: 1 })
    }))
    start('/?session=s1')
    await screen.findByText('好，我来查。')
    submit('原始任务')
    await waitFor(() => expect(screen.getByLabelText('输入消息')).toHaveValue(''))
    submit('追加范围未确认')
    await waitFor(() => expect(apiMocks.steer).toHaveBeenCalledWith('s1', '追加范围未确认'))
    expect(screen.getByLabelText('输入消息')).toHaveValue('追加范围未确认')
    await expire()
    expect(signal.aborted).toBe(true)
    await pairAgain()
    await screen.findByText('好，我来查。')
    await act(async () => { complete(); release() })
    expect(screen.getByLabelText('输入消息')).toHaveValue('追加范围未确认')
    expect(apiMocks.steer).toHaveBeenCalledTimes(1)
    expect(streamMocks.streamTurn).toHaveBeenCalledTimes(1)
    expect(apiMocks.cancel).not.toHaveBeenCalled()
  })

  it.each(['create', 'list'])('ignores a late %s response and does not issue the next write after re-pair', async phase => {
    const created = { ...META, session_id: 'created', personal: true }
    let release!: () => void
    const late = new Promise<void>(resolve => { release = resolve })
    apiMocks.createSession.mockImplementation(async () => {
      if (phase === 'create') await late
      return created
    })
    apiMocks.getSession.mockResolvedValue(detailWith([], { meta: created }))
    apiMocks.listSessions.mockResolvedValueOnce([])
    if (phase === 'list') apiMocks.listSessions.mockImplementationOnce(async () => { await late; return [created] })
    apiMocks.listSessions.mockResolvedValue([created])
    start('/')
    await screen.findByLabelText('输入消息')
    submit('跨设备草稿')
    await waitFor(() => expect(apiMocks.createSession).toHaveBeenCalledTimes(1))
    if (phase === 'list') await waitFor(() => expect(apiMocks.listSessions).toHaveBeenCalledTimes(2))
    await expire()
    const originalUrl = location.href
    await pairAgain()
    await waitFor(() => expect(screen.getByLabelText('输入消息')).toHaveValue('跨设备草稿'))
    await act(async () => { release(); await late })
    expect(location.href).toBe(originalUrl)
    expect(screen.getByLabelText('输入消息')).toHaveValue('跨设备草稿')
    expect(apiMocks.createSession).toHaveBeenCalledTimes(1)
    expect(streamMocks.streamTurn).not.toHaveBeenCalled()
  })

  it('does not navigate back or send when home creation finishes after selecting another session', async () => {
    let finish!: (row: SessionMeta) => void
    const other = { ...META, session_id: 's2', title: '另一个项目', cwd: '/other' }
    const created = { ...META, session_id: 'created', cwd: '/repo' }
    apiMocks.listSessions.mockResolvedValue([other])
    apiMocks.getSession.mockResolvedValue(detailWith(HISTORY_EVENTS, { meta: other }))
    apiMocks.createSession.mockReturnValueOnce(new Promise<SessionMeta>(resolve => { finish = resolve }))
    start('/')
    await screen.findByText('继续工作')
    submit('只属于首页的草稿')
    await waitFor(() => expect(apiMocks.createSession).toHaveBeenCalledTimes(1))
    const recent = screen.getByText('继续工作').closest('section')!
    fireEvent.click(within(recent).getByText('另一个项目'))
    await screen.findByText('帮我看看 README')
    apiMocks.listSessions.mockResolvedValue([created, other])
    await act(async () => { finish(created) })
    expect(new URL(location.href).searchParams.get('session')).toBe('s2')
    expect(apiMocks.createSession).toHaveBeenCalledTimes(1)
    expect(streamMocks.streamTurn).not.toHaveBeenCalled()
    expect(screen.getByLabelText('输入消息')).toHaveValue('')
  })

  it('uses the newer confirmed session list to finish a single home send', async () => {
    let finish!: (rows: SessionMeta[]) => void
    const created = { ...META, session_id: 'created', cwd: '/repo' }
    apiMocks.listSessions.mockResolvedValueOnce([])
      .mockReturnValueOnce(new Promise<SessionMeta[]>(resolve => { finish = resolve }))
      .mockResolvedValue([created])
    apiMocks.createSession.mockResolvedValue(created)
    apiMocks.getSession.mockResolvedValue(detailWith([], { meta: created }))
    streamMocks.streamTurn.mockImplementation(async (_id, _text, options) => {
      options.onFrame({ type: 'agent/turn-start', data: { turn: 1, permission: 'ask' } })
    })
    start('/')
    await screen.findByLabelText('输入消息')
    submit('保留这次首发')
    await waitFor(() => expect(apiMocks.listSessions).toHaveBeenCalledTimes(2))
    act(() => { window.dispatchEvent(new StorageEvent('storage', { key: 'ua.sessions.rev' })) })
    await screen.findByTitle('项目：repo')
    await waitFor(() => expect(streamMocks.streamTurn).toHaveBeenCalledTimes(1))
    await act(async () => { finish([]) })
    await waitFor(() => expect(streamMocks.streamTurn).toHaveBeenCalledTimes(1))
    expect(apiMocks.createSession).toHaveBeenCalledTimes(1)
    expect(streamMocks.streamTurn.mock.calls[0][0]).toBe('created')
  })

  it('restores the actual editor under a settings overlay without automatically re-opening the PTY', async () => {
    apiMocks.file.mockResolvedValue({ kind: 'text', content: 'original', size: 8, lines: 1, mime: 'text/plain', truncated: false })
    start('/?session=s1&file=main.py&root=%2Fother')
    await screen.findByText('好，我来查。')
    fireEvent.change(await screen.findByLabelText('编辑代码'), { target: { value: '未写回文件' } })
    fireEvent.keyDown(window, { key: '`', ctrlKey: true })
    expect(terminalLifecycle.opened).toHaveBeenCalledTimes(1)
    fireEvent.click(screen.getByRole('button', { name: '设置' }))
    await screen.findByRole('navigation', { name: '设置分组' })
    await expire()
    await pairAgain()
    await screen.findByRole('navigation', { name: '设置分组' })
    fireEvent.keyDown(document, { key: 'Escape' })
    expect(await screen.findByLabelText('编辑代码')).toHaveValue('未写回文件')
    expect(apiMocks.file).toHaveBeenLastCalledWith('main.py', '/other')
    expect(new URL(location.href).searchParams.get('root')).toBe('/other')
    expect(terminalLifecycle.opened).toHaveBeenCalledTimes(1)
    expect(screen.queryByTestId('terminal-boundary')).toBeNull()
  })

  it.each([false, undefined])('never substitutes the current directory for a missing session root (personal=%s)', async personal => {
    apiMocks.listSessions.mockResolvedValue([{ ...META, personal, cwd: null }])
    start('/?session=s1&file=main.py')
    await screen.findByText('帮我看看 README')
    expect(screen.getByText(/暂时无法确认会话工作区/)).toBeInTheDocument()
    expect(apiMocks.file).not.toHaveBeenCalled()
    expect(apiMocks.tree).not.toHaveBeenCalled()
    fireEvent.keyDown(window, { key: '`', ctrlKey: true })
    expect(terminalLifecycle.opened).not.toHaveBeenCalled()
  })

  it('keeps the pending session when browsing before the first list arrives and ignores an older refresh', async () => {
    let finish!: (rows: SessionMeta[]) => void
    apiMocks.listSessions.mockReturnValueOnce(new Promise<SessionMeta[]>(resolve => { finish = resolve }))
    apiMocks.listSessions.mockResolvedValue([{ ...META, cwd: '/other' }])
    start('/?session=s1&file=main.py')
    await screen.findByText('正在确认会话工作区…')
    fireEvent.click(screen.getByRole('button', { name: '浏览工作区文件' }))
    fireEvent.keyDown(window, { key: '`', ctrlKey: true })
    expect(screen.getByText('正在确认会话工作区…')).toBeInTheDocument()
    expect(terminalLifecycle.opened).not.toHaveBeenCalled()
    expect(apiMocks.tree).not.toHaveBeenCalled()
    expect(apiMocks.file).not.toHaveBeenCalled()
    act(() => { window.dispatchEvent(new StorageEvent('storage', { key: 'ua.sessions.rev' })) })
    await waitFor(() => expect(apiMocks.tree).toHaveBeenCalledWith('.', '/other'))
    await act(async () => { finish([{ ...META, cwd: '/old' }]) })
    expect(apiMocks.tree.mock.calls.every(([, root]) => root === '/other')).toBe(true)
    expect(terminalLifecycle.opened).not.toHaveBeenCalled()
  })

  it('ignores a workspace switch receipt from a previous login while restoring a file', async () => {
    let finish!: () => void
    apiMocks.switchWorkspace.mockImplementation(() => new Promise<void>(resolve => { finish = resolve }))
    apiMocks.workspaces.mockResolvedValue({ current: '/repo', options: [
      { name: 'repo', path: '/repo', exists: true, current: true },
      { name: 'other', path: '/other', exists: true, current: false },
    ] })
    apiMocks.listSessions.mockResolvedValue([{ ...META, cwd: '/repo' }])
    apiMocks.file.mockResolvedValue({ kind: 'text', content: 'preserved', size: 9, lines: 1, mime: 'text/plain', truncated: false })
    start('/?session=s1&file=main.py')
    await screen.findByLabelText('编辑代码')
    fireEvent.click(screen.getByRole('button', { name: '设置' }))
    const groups = await screen.findByRole('navigation', { name: '设置分组' })
    fireEvent.click(within(groups).getByText('文件与权限'))
    fireEvent.click(await screen.findByRole('button', { name: '切换' }))
    expect(apiMocks.switchWorkspace).toHaveBeenCalledWith('/other')
    await expire()
    await pairAgain()
    await screen.findByRole('navigation', { name: '设置分组' })
    fireEvent.keyDown(document, { key: 'Escape' })
    expect(await screen.findByLabelText('编辑代码')).toHaveValue('preserved')
    const expected = location.href
    const queries = apiMocks.workspaces.mock.calls.length
    await act(async () => { finish() })
    expect(location.href).toBe(expected)
    expect(apiMocks.workspaces).toHaveBeenCalledTimes(queries)
    expect(new URL(location.href).searchParams.get('file')).toBe('main.py')
  })

  it('waits for the actual session root before fetching a file under a restored overlay', async () => {
    const meta = { ...META, cwd: '/other' }
    apiMocks.listSessions.mockResolvedValue([meta])
    apiMocks.file.mockResolvedValue({ kind: 'text', content: 'original', size: 8, lines: 1, mime: 'text/plain', truncated: false })
    start('/?session=s1&file=main.py')
    fireEvent.change(await screen.findByLabelText('编辑代码'), { target: { value: '未写回文件' } })
    fireEvent.click(screen.getByRole('button', { name: '设置' }))
    await screen.findByRole('navigation', { name: '设置分组' })
    await expire()
    let release!: (rows: SessionMeta[]) => void
    const pending = new Promise<SessionMeta[]>(resolve => { release = resolve })
    apiMocks.listSessions.mockReturnValue(pending)
    apiMocks.file.mockClear()
    await pairAgain()
    await screen.findByRole('navigation', { name: '设置分组' })
    fireEvent.keyDown(document, { key: 'Escape' })
    expect(await screen.findByText('正在确认会话工作区…')).toBeInTheDocument()
    expect(apiMocks.file).not.toHaveBeenCalled()
    await act(async () => { release([meta]) })
    expect(await screen.findByLabelText('编辑代码')).toHaveValue('未写回文件')
    expect(apiMocks.file).toHaveBeenCalledWith('main.py', '/other')
    expect(apiMocks.file.mock.calls.every(([, root]) => root === '/other')).toBe(true)
    expect(terminalLifecycle.opened).not.toHaveBeenCalled()
  })

  it('keeps later edits for the same session when a pre-expiry deletion returns', async () => {
    vi.stubGlobal('confirm', vi.fn(() => true))
    let finish!: () => void
    apiMocks.deleteSession.mockImplementation(() => new Promise<void>(resolve => { finish = resolve }))
    start('/?session=s1')
    await screen.findByText('帮我看看 README')
    fireEvent.change(screen.getByLabelText('输入消息'), { target: { value: '之前的草稿' } })
    fireEvent.click(screen.getByRole('button', { name: '删除 前端联调' }))
    await waitFor(() => expect(apiMocks.deleteSession).toHaveBeenCalledWith('s1'))
    await expire()
    await pairAgain()
    await screen.findByText('帮我看看 README')
    fireEvent.change(screen.getByLabelText('输入消息'), { target: { value: '重配后继续编辑' } })
    await act(async () => { finish() })
    expect(screen.getByLabelText('输入消息')).toHaveValue('重配后继续编辑')
    expect(apiMocks.deleteSession).toHaveBeenCalledTimes(1)
  })

  it('does not let a late deletion from an expired page clear a new session and file URL', async () => {
    vi.stubGlobal('confirm', vi.fn(() => true))
    let release!: () => void
    apiMocks.deleteSession.mockImplementation(() => new Promise<void>(resolve => { release = resolve }))
    const next = { ...META, session_id: 's2', cwd: '/other', title: '另一个项目' }
    start('/?session=s1')
    await screen.findByText('帮我看看 README')
    fireEvent.click(screen.getByRole('button', { name: '删除 前端联调' }))
    await waitFor(() => expect(apiMocks.deleteSession).toHaveBeenCalledWith('s1'))
    await expire()
    apiMocks.listSessions.mockResolvedValue([next])
    apiMocks.getSession.mockResolvedValue(detailWith(HISTORY_EVENTS, { meta: next }))
    apiMocks.file.mockResolvedValue({ kind: 'text', content: 'second', size: 6, lines: 1, mime: 'text/plain', truncated: false })
    window.history.replaceState({}, '', '/?session=s2&file=main.py&root=%2Fother')
    await pairAgain()
    expect(await screen.findByLabelText('编辑代码')).toHaveValue('second')
    const expected = location.href
    await act(async () => { release() })
    expect(location.href).toBe(expected)
    expect(new URL(location.href).searchParams.get('session')).toBe('s2')
    expect(screen.getByLabelText('编辑代码')).toHaveValue('second')
  })

  it('旧审批提交未返回时即使重配也不能手动重发；结束后必须重新核对', async () => {
    apiMocks.getSession.mockResolvedValue(detailWith([]))
    apiMocks.approvals.mockResolvedValue([{ ...APPROVAL, id: 'historical', must_confirm: true }])
    let reject!: (error: Error) => void
    apiMocks.decide.mockReturnValueOnce(new Promise((_, fail) => { reject = fail }))
    start('/?session=s1&permission=ask')
    fireEvent.click(await screen.findByText('允许'))
    await waitFor(() => expect(apiMocks.decide).toHaveBeenCalledTimes(1))
    await expire()
    await pairAgain()
    const retry = await screen.findByText('重新核对')
    expect(screen.getByText('拒绝')).toBeDisabled()
    fireEvent.click(retry)
    fireEvent.click(screen.getByText('拒绝'))
    expect(apiMocks.decide).toHaveBeenCalledTimes(1)
    await act(async () => reject(new ApiError(0, '断线')))
    expect(screen.getByText('拒绝')).toBeDisabled()
    fireEvent.click(retry)
    await waitFor(() => expect(screen.getByText('拒绝')).toBeEnabled())
    expect(apiMocks.decide).toHaveBeenCalledTimes(1)
  })

  it('rechecks a pending approval instead of automatically submitting it twice across re-pair', async () => {
    apiMocks.getSession.mockResolvedValue(detailWith([]))
    apiMocks.approvals.mockResolvedValue([{ ...APPROVAL, must_confirm: false, rememberable: true, rememberable_known: true }])
    apiMocks.decide.mockRejectedValue(new ApiError(403, '失效', { code: 'ADMIN_TOKEN_INVALID' }))
    start('/?session=s1&permission=allow')
    await waitFor(() => expect(apiMocks.decide).toHaveBeenCalledTimes(1))
    await expire()
    apiMocks.approvals.mockClear()
    await pairAgain()
    await waitFor(() => expect(apiMocks.approvals).toHaveBeenCalledWith('s1'))
    expect(await screen.findByRole('dialog')).toBeInTheDocument()
    expect(apiMocks.decide).toHaveBeenCalledTimes(1)
  })
})
