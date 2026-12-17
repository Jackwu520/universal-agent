import { fireEvent, render, screen, waitFor, within } from '@testing-library/react'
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
  workspaces: vi.fn(),
  switchWorkspace: vi.fn(),
  tree: vi.fn(),
  file: vi.fn(),
}))

const streamMocks = vi.hoisted(() => ({
  streamTurn: vi.fn(),
  streamNotices: vi.fn(),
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

  it('不设置 ?session= 时不自动进入任何会话，显示起手式；?view=tasks 进入任务中心', async () => {
    window.history.replaceState({}, '', '/?view=tasks')
    render(<App />)
    expect(screen.getByRole('heading', { level: 2, name: '任务中心' })).toBeInTheDocument()
    await waitFor(() => expect(apiMocks.getSession).toHaveBeenCalledWith('s1', expect.anything()))
    expect(await screen.findByText('还没有带目标的任务')).toBeInTheDocument()
    expect(apiMocks.getSession.mock.calls.every((call) => call[0] === 's1')).toBe(true)

    // 从顶栏目的地切回对话：回到空屏起手式
    fireEvent.click(screen.getByRole('button', { name: '对话' }))
    expect(screen.getByText('要做什么？')).toBeInTheDocument()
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

  it('主题切换：顶栏按钮切到浅色并持久化到 ua.appearance，角色仍保留', async () => {
    render(<App />)
    expect(screen.getByRole('button', { name: /喂阿墨一口白米饭/ })).toBeInTheDocument()
    expect(document.documentElement.dataset.skin).toBe('whale')
    expect(document.documentElement.dataset.theme).toBe('dark')

    fireEvent.click(screen.getByRole('button', { name: '切换到浅色' }))
    await waitFor(() => expect(document.documentElement.dataset.theme).toBe('light'))
    expect(document.documentElement.dataset.skin).toBe('whale')
    const saved = JSON.parse(localStorage.getItem(APPEARANCE_KEY) ?? '{}') as {
      colorMode?: string
      themeId?: string
      avatarEnabled?: boolean
    }
    expect(saved.colorMode).toBe('light')
    expect(saved.themeId).toBe('whale')
    expect(saved.avatarEnabled).toBe(true)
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

  it('文件抽屉：从顶栏打开工作区目录浏览，关闭后不遮挡对话', async () => {
    window.history.replaceState({}, '', '/?session=s1')
    render(<App />)
    fireEvent.click(screen.getByRole('button', { name: '浏览工作区文件' }))
    const drawer = await screen.findByRole('dialog', { name: '工作区文件' })
    expect(await within(drawer).findByText('README.md')).toBeInTheDocument()
    expect(apiMocks.tree).toHaveBeenCalledWith('.')
    fireEvent.click(screen.getByRole('button', { name: '关闭文件浏览' }))
    await waitFor(() =>
      expect(screen.queryByRole('dialog', { name: '工作区文件' })).not.toBeInTheDocument(),
    )
  })
})
