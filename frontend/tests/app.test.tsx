import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import type {
  ApprovalRequest,
  SessionDetail,
  SessionEvent,
  SessionMeta,
  SettingsView,
  StreamFrame,
} from '../src/core/contracts/types'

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
  decide: vi.fn(),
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
  tree: vi.fn(),
  file: vi.fn(),
  // FE-04 新增产品接口层方法（App 挂载/任务中心/操作台/通知中心会用到）
  runtimeInfo: vi.fn(),
  noticesHistory: vi.fn(),
  ackNotices: vi.fn(),
  tasks: vi.fn(),
  schedules: vi.fn(),
  scheduleAction: vi.fn(),
  updateStatus: vi.fn(),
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

import App from '../src/app/App'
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
      usage: { input_tokens: 120, output_tokens: 30 },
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
  apiMocks.listSessions.mockResolvedValue([META])
  apiMocks.getSession.mockResolvedValue(detailWith(HISTORY_EVENTS))
  apiMocks.approvals.mockResolvedValue([])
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
  it('从工作台打开五组设置，关闭后仍是原文件和原草稿', async () => {
    window.history.replaceState({}, '', '/?session=s1&file=README.md')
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
