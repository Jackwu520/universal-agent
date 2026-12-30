import { fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import type {
  AgentCard,
  ApprovalRequest,
  GroupState,
  SessionDetail,
  SessionEvent,
  SessionMeta,
  SettingsView,
} from '../src/core/contracts/types'

const apiMocks = vi.hoisted(() => ({
  groupResources: vi.fn(),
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
  switchWorkspace: vi.fn(),
  pickWorkspaceFolder: vi.fn(),
  addWorkspace: vi.fn(),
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
  // 群聊（Agent Hub M2/M3）
  groupDispatch: vi.fn(),
  groupPauseAll: vi.fn(),
  groupInterrupt: vi.fn(),
  groupClaimTask: vi.fn(),
  groupSubmitTask: vi.fn(),
  groupMergeTask: vi.fn(),
  groupRejectTask: vi.fn(),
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

import App from '../src/app/App'
import { rebuild } from '../src/core/state/chat'
import { GroupBar } from '../src/features/chat/GroupBar'
import { NewSessionDialog } from '../src/features/chat/NewSessionDialog'

const TS = '2026-12-28T10:00:00.000Z'

const CLAUDE: AgentCard = {
  id: 'claude-code',
  name: 'Claude Code',
  vendor: 'Anthropic',
  description: '终端编码智能体',
  kind: 'builtin',
  capabilities: ['headless', 'stream-json'],
  protocol: 'stream-json',
  available: true,
  configured: true,
  enabled: true,
  version: '2.1.0',
  executable: 'C:/fake/claude.cmd',
  command: null,
  chat_supported: true,
}

const CODEBUDDY: AgentCard = {
  id: 'codebuddy',
  name: 'CodeBuddy（WorkBuddy）',
  vendor: 'Tencent',
  description: '尚未适配群聊的已安装 CLI',
  kind: 'builtin',
  capabilities: ['pty'],
  protocol: 'pty',
  available: true,
  configured: true,
  enabled: true,
  version: '1.0.0',
  executable: 'C:/fake/codebuddy.cmd',
  command: null,
  chat_supported: false,
}

const GROUP: GroupState = {
  paused: false,
  budget: 24,
  used: 3,
  remaining: 21,
  routing: 'mention',
  participants: [
    { agent_id: 'builtin:amo', name: '阿墨', role: 'host', mode: 'readonly' },
    {
      agent_id: 'cli:claude-code',
      name: 'Claude Code',
      role: 'member',
      mode: 'write',
      worktree: 'E:/data/worktrees/group-tasks/g1-feat-a/repo',
      active: true,
    },
  ],
  tasks: [
    {
      task_id: 'feat-a',
      participant: 'cli:claude-code',
      participant_name: 'Claude Code',
      title: '实现 A',
      status: 'claimed',
      worktree: 'E:/data/worktrees/group-tasks/g1-feat-a/repo',
      branch: 'ua-group/feat-a-1a2b3c',
    },
    {
      task_id: 'feat-b',
      participant: 'cli:claude-code',
      participant_name: 'Claude Code',
      title: '修复 B',
      status: 'submitted',
      worktree: 'E:/data/worktrees/group-tasks/g1-feat-b/repo',
      branch: 'ua-group/feat-b-4d5e6f',
      files: ['src/a.py'],
      diff: 'diff --git a/src/a.py b/src/a.py',
      diff_truncated: false,
      summary: '修了 a 的边界',
    },
  ],
}

const META: SessionMeta = {
  session_id: 'g1',
  title: '群聊 · 联调',
  created: '2026-12-28T12:00:00.000Z',
  cwd: 'E:/repo',
  parent_session: null,
  format_version: 1,
  kind: 'group',
  routing: 'mention',
  turn_budget: 24,
  participants: [
    { agent_id: 'builtin:amo', name: '阿墨', role: 'host' },
    { agent_id: 'cli:claude-code', name: 'Claude Code', role: 'member' },
  ],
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
} as SettingsView

const APPROVAL: ApprovalRequest = {
  tool_call_id: 'call_1',
  tool: 'shell',
  danger: 'exec',
  reason: 'mode=ask exec tool needs approval',
  arguments: { command: 'ls' },
}

function ev(seq: number, type: string, data: Record<string, unknown>): SessionEvent {
  return { seq, ts: TS, type, data: data as SessionEvent['data'] }
}

function detailWith(events: SessionEvent[], extra: Partial<SessionDetail> = {}): SessionDetail {
  return {
    meta: META,
    events,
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
      usage: { input_tokens: 120, output_tokens: 30 },
    },
    todos: [],
    goal: null,
    task: { status: 'no_goal', drivable: false, reason: null, completion_verified: null },
    pending_approvals: 0,
    group: GROUP,
    ...extra,
  }
}

const GROUP_EVENTS: SessionEvent[] = [
  ev(1, 'user/message', {
    message: { role: 'user', content: [{ type: 'text', text: '@claude-code 帮我看下 README' }] },
    sender: 'user',
    sender_name: '用户',
  }),
  ev(2, 'group/dispatch', {
    dispatch_id: 'd1',
    routing: 'mention',
    targets: ['cli:claude-code'],
    mode: 'readonly',
    prompt: '@claude-code 帮我看下 README',
  }),
  ev(3, 'group/turn', {
    dispatch_id: 'd1',
    participant: 'cli:claude-code',
    participant_name: 'Claude Code',
    mode: 'readonly',
    status: 'completed',
    output_session: 'sub-1',
    error: null,
    created_at: TS,
    finished_at: TS,
  }),
  ev(4, 'assistant/message', {
    message: { role: 'assistant', content: [{ type: 'text', text: 'README 看起来没问题。' }] },
    sender: 'cli:claude-code',
    sender_name: 'Claude Code',
  }),
]

const GROUP_AFTER_EVENTS: SessionEvent[] = [
  ...GROUP_EVENTS,
  ev(5, 'user/message', {
    message: { role: 'user', content: [{ type: 'text', text: '@claude-code 你好' }] },
    sender: 'user',
    sender_name: '用户',
  }),
  ev(6, 'group/dispatch', {
    dispatch_id: 'd2',
    routing: 'mention',
    targets: ['cli:claude-code'],
    mode: 'readonly',
    prompt: '@claude-code 你好',
  }),
  ev(7, 'group/turn', {
    dispatch_id: 'd2',
    participant: 'cli:claude-code',
    participant_name: 'Claude Code',
    mode: 'readonly',
    status: 'completed',
    output_session: 'sub-2',
    error: null,
    created_at: TS,
    finished_at: TS,
  }),
  ev(8, 'assistant/message', {
    message: { role: 'assistant', content: [{ type: 'text', text: '收到，我来看看' }] },
    sender: 'cli:claude-code',
    sender_name: 'Claude Code',
  }),
]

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

/** App 挂载所需的既有接口默认值（与 app.test.tsx 保持一致）。 */
function setupAppDefaults(): void {
  stubMedia()
  apiMocks.listSessions.mockResolvedValue([META])
  apiMocks.getSession.mockResolvedValue(detailWith(GROUP_EVENTS))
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
  apiMocks.sessionStatus.mockResolvedValue({
    resident: false,
    status: 'idle',
    pending_next_turn: 0,
    pending_next_step: 0,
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
}

beforeEach(() => {
  for (const mock of Object.values(apiMocks)) mock.mockReset()
  streamMocks.streamTurn.mockReset()
  streamMocks.streamNotices.mockReset()
  streamMocks.streamSessionEvents.mockReset()
})

describe('NewSessionDialog 群聊模式（Agent Hub M2）', () => {
  it('切到群聊、勾选外部智能体后提交完整群聊参数', async () => {
    const onCreate = vi.fn(async () => undefined)
    render(
      <NewSessionDialog
        onClose={vi.fn()}
        onCreate={onCreate}
        agents={[CLAUDE]}
        workspacePath="E:/repo"
      />,
    )
    // 默认仍是普通会话。
    expect(screen.getByRole('button', { name: '创建会话' })).toBeInTheDocument()

    fireEvent.click(screen.getByRole('button', { name: '多智能体群聊' }))
    expect(screen.getByText(/群聊共享只读/)).toBeInTheDocument()
    expect(screen.getByText('E:/repo')).toBeInTheDocument()
    expect(screen.getByText('参与者（1/8）')).toBeInTheDocument()

    const boxes = screen.getAllByRole('checkbox')
    expect(boxes).toHaveLength(2)
    fireEvent.click(boxes[1])
    expect(screen.getByText('参与者（2/8）')).toBeInTheDocument()

    fireEvent.change(screen.getByLabelText('群聊主持'), { target: { value: 'cli:claude-code' } })
    fireEvent.change(screen.getByLabelText('默认路由'), { target: { value: 'parallel' } })
    fireEvent.change(screen.getByLabelText('轮次预算'), { target: { value: '12' } })
    fireEvent.click(screen.getByRole('button', { name: '创建群聊' }))

    await waitFor(() => expect(onCreate).toHaveBeenCalledTimes(1))
    expect(onCreate).toHaveBeenCalledWith({
      title: '群聊',
      personal: false,
      workspaceRoot: 'E:/repo',
      kind: 'group',
      participants: [
        { agent_id: 'builtin:amo', name: '阿墨', role: 'member' },
        { agent_id: 'cli:claude-code', name: 'Claude Code', role: 'host' },
      ],
      routing: 'parallel',
      turnBudget: 12,
    })
  })

  it('没有工作区时提示先确认工作区且不创建', () => {
    const onCreate = vi.fn(async () => undefined)
    render(<NewSessionDialog onClose={vi.fn()} onCreate={onCreate} agents={[CLAUDE]} />)
    fireEvent.click(screen.getByRole('button', { name: '多智能体群聊' }))
    expect(screen.getByText('当前没有工作区')).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: '创建群聊' }))
    expect(screen.getByRole('alert')).toHaveTextContent('群聊需要先确认当前工作区')
    expect(onCreate).not.toHaveBeenCalled()
  })

  it('没有外部智能体时给出提示；未选参与者或预算非法时不创建', () => {
    const onCreate = vi.fn(async () => undefined)
    render(
      <NewSessionDialog
        onClose={vi.fn()}
        onCreate={onCreate}
        agents={[]}
        workspacePath="E:/repo"
      />,
    )
    fireEvent.click(screen.getByRole('button', { name: '多智能体群聊' }))
    expect(screen.getByText(/没有探测到已启用的外部智能体/)).toBeInTheDocument()

    // 取消内置阿墨 → 无参与者。
    fireEvent.click(screen.getAllByRole('checkbox')[0])
    fireEvent.click(screen.getByRole('button', { name: '创建群聊' }))
    expect(screen.getByRole('alert')).toHaveTextContent('至少选择一位参与者')

    // 重新选上阿墨，预算超出范围。
    fireEvent.click(screen.getAllByRole('checkbox')[0])
    fireEvent.change(screen.getByLabelText('轮次预算'), { target: { value: '0' } })
    fireEvent.click(screen.getByRole('button', { name: '创建群聊' }))
    expect(screen.getByRole('alert')).toHaveTextContent('轮次预算需为 1–200 的整数')
    expect(onCreate).not.toHaveBeenCalled()
  })

  it('群聊工作区可从已登记列表切换，并按所选目录创建', async () => {
    apiMocks.workspaces.mockResolvedValue({
      current: 'C:/current',
      options: [
        { path: 'C:\\current', name: 'current', current: true, exists: true },
        { path: 'E:\\repo', name: 'repo', current: false, exists: true },
      ],
    })
    const onCreate = vi.fn(async () => undefined)
    render(
      <NewSessionDialog
        onClose={vi.fn()}
        onCreate={onCreate}
        agents={[CLAUDE]}
        workspacePath="C:/current"
      />,
    )
    fireEvent.click(screen.getByRole('button', { name: '多智能体群聊' }))
    const select = screen.getByLabelText('群聊工作区') as HTMLSelectElement
    await waitFor(() => expect(select.options).toHaveLength(2))
    // 正反斜杠不同的同一目录不会重复出现，且当前选中项匹配选项值。
    expect(select.value).toBe('C:\\current')

    fireEvent.change(select, { target: { value: 'E:\\repo' } })
    fireEvent.click(screen.getByRole('button', { name: '创建群聊' }))
    await waitFor(() => expect(onCreate).toHaveBeenCalledTimes(1))
    expect(onCreate).toHaveBeenCalledWith(
      expect.objectContaining({ kind: 'group', workspaceRoot: 'E:\\repo' }),
    )
  })

  it('从电脑选择文件夹后登记并作为群聊工作区', async () => {
    apiMocks.workspaces.mockResolvedValue({
      current: 'C:/current',
      options: [{ path: 'C:\\current', name: 'current', current: true, exists: true }],
    })
    apiMocks.pickWorkspaceFolder.mockResolvedValue({ path: 'D:\\proj' })
    apiMocks.addWorkspace.mockResolvedValue({
      path: 'D:\\proj',
      name: 'proj',
      current: false,
      exists: true,
    })
    const onCreate = vi.fn(async () => undefined)
    render(
      <NewSessionDialog
        onClose={vi.fn()}
        onCreate={onCreate}
        agents={[CLAUDE]}
        workspacePath="C:/current"
      />,
    )
    fireEvent.click(screen.getByRole('button', { name: '多智能体群聊' }))
    const select = screen.getByLabelText('群聊工作区') as HTMLSelectElement
    await waitFor(() => expect(select.options).toHaveLength(1))

    fireEvent.click(screen.getByRole('button', { name: '选择文件夹…' }))
    await waitFor(() => expect(select.value).toBe('D:\\proj'))
    expect(apiMocks.pickWorkspaceFolder).toHaveBeenCalledWith('C:/current')
    expect(apiMocks.addWorkspace).toHaveBeenCalledWith('D:\\proj')

    fireEvent.click(screen.getByRole('button', { name: '创建群聊' }))
    await waitFor(() => expect(onCreate).toHaveBeenCalledTimes(1))
    expect(onCreate).toHaveBeenCalledWith(
      expect.objectContaining({ kind: 'group', workspaceRoot: 'D:\\proj' }),
    )
  })

  it('已安装但未适配群聊的智能体给出原因，并提供重新探测与面板入口', async () => {
    const onOpenAgents = vi.fn()
    const onRefreshAgents = vi.fn(async () => undefined)
    render(
      <NewSessionDialog
        onClose={vi.fn()}
        onCreate={vi.fn(async () => undefined)}
        agents={[CLAUDE]}
        allAgents={[CLAUDE, CODEBUDDY]}
        workspacePath="E:/repo"
        onOpenAgents={onOpenAgents}
        onRefreshAgents={onRefreshAgents}
      />,
    )
    fireEvent.click(screen.getByRole('button', { name: '多智能体群聊' }))
    expect(screen.getByText(/已安装但暂不能加入群聊/)).toBeInTheDocument()
    expect(screen.getByText(/CodeBuddy（WorkBuddy）（暂未适配群聊）/)).toBeInTheDocument()

    fireEvent.click(screen.getByRole('button', { name: '智能体面板…' }))
    expect(onOpenAgents).toHaveBeenCalledTimes(1)

    fireEvent.click(screen.getByRole('button', { name: '重新探测' }))
    await waitFor(() => expect(onRefreshAgents).toHaveBeenCalledTimes(1))
  })

  it('普通会话保持旧行为（不传标题默认「个人会话」）', async () => {
    const onCreate = vi.fn(async () => undefined)
    render(<NewSessionDialog onClose={vi.fn()} onCreate={onCreate} />)
    fireEvent.click(screen.getByRole('button', { name: '创建会话' }))
    await waitFor(() =>
      expect(onCreate).toHaveBeenCalledWith({ title: '个人会话', personal: true }),
    )
  })
})

describe('GroupBar 群聊参与者与写任务（Agent Hub M2/M3）', () => {
  function renderBar(group: GroupState = GROUP) {
    const handlers = {
      onRoutingChange: vi.fn(),
      onChanged: vi.fn(),
      onError: vi.fn(),
      onRefresh: vi.fn(),
    }
    render(
      <GroupBar
        sessionId="g1"
        group={group}
        busy={false}
        routing="mention"
        onRoutingChange={handlers.onRoutingChange}
        onChanged={handlers.onChanged}
        onError={handlers.onError}
        onRefresh={handlers.onRefresh}
      />,
    )
    return handlers
  }

  it('渲染预算、参与者角色与模式、写任务状态和 diff 审阅区', () => {
    const handlers = renderBar()
    expect(screen.getByText('预算 3/24')).toBeInTheDocument()
    expect(screen.getByText('阿墨')).toBeInTheDocument()
    expect(screen.getByText('主持')).toBeInTheDocument()
    expect(screen.getByText('Claude Code', { selector: '.group-chip__name' })).toBeInTheDocument()
    expect(screen.getByText('成员')).toBeInTheDocument()
    expect(screen.getByText('只读')).toBeInTheDocument()
    expect(screen.getByText('可写')).toBeInTheDocument()
    expect(screen.getByLabelText('Claude Code 正在执行')).toBeInTheDocument()
    expect(screen.getByLabelText('中断 Claude Code')).toBeInTheDocument()

    expect(screen.getByText('实现 A')).toBeInTheDocument()
    expect(screen.getByText('修复 B')).toBeInTheDocument()
    expect(screen.getByText('#feat-a')).toBeInTheDocument()
    expect(screen.getByText('进行中（可写）')).toBeInTheDocument()
    expect(screen.getByText('待审阅')).toBeInTheDocument()
    expect(screen.getByText(/worktree 分支 ua-group\/feat-a-1a2b3c/)).toBeInTheDocument()
    expect(screen.getByText(/worktree 分支 ua-group\/feat-b-4d5e6f · 1 个文件改动/)).toBeInTheDocument()
    expect(screen.getByText('审阅 diff')).toBeInTheDocument()
    expect(screen.getByText(/diff --git a\/src\/a.py/)).toBeInTheDocument()
    expect(screen.getByText('修了 a 的边界')).toBeInTheDocument()

    fireEvent.change(screen.getByLabelText('群聊路由方式'), { target: { value: 'host' } })
    expect(handlers.onRoutingChange).toHaveBeenCalledWith('host')
  })

  it('全体暂停调用 groupPauseAll(true) 并把中断人数反馈给外层', async () => {
    apiMocks.groupPauseAll.mockResolvedValue({
      paused: true,
      interrupted: ['cli:claude-code'],
      group: { ...GROUP, paused: true },
    })
    const handlers = renderBar()
    fireEvent.click(screen.getByRole('button', { name: '全体暂停' }))
    await waitFor(() => expect(apiMocks.groupPauseAll).toHaveBeenCalledWith('g1', true))
    await waitFor(() =>
      expect(handlers.onChanged).toHaveBeenCalledWith(
        expect.objectContaining({ paused: true }),
        '已全体暂停（中断 1 位在途参与者）',
      ),
    )
  })

  it('暂停状态下显示恢复按钮并调用 groupPauseAll(false)', async () => {
    apiMocks.groupPauseAll.mockResolvedValue({
      paused: false,
      interrupted: [],
      group: { ...GROUP, paused: false },
    })
    const handlers = renderBar({ ...GROUP, paused: true })
    expect(screen.getByText('已暂停')).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: '恢复群聊' }))
    await waitFor(() => expect(apiMocks.groupPauseAll).toHaveBeenCalledWith('g1', false))
    await waitFor(() =>
      expect(handlers.onChanged).toHaveBeenCalledWith(
        expect.objectContaining({ paused: false }),
        '已恢复群聊',
      ),
    )
  })

  it('可中断在途参与者（groupInterrupt）', async () => {
    apiMocks.groupInterrupt.mockResolvedValue({ interrupted: true, participant: 'cli:claude-code' })
    const handlers = renderBar()
    fireEvent.click(screen.getByLabelText('中断 Claude Code'))
    await waitFor(() =>
      expect(apiMocks.groupInterrupt).toHaveBeenCalledWith('g1', 'cli:claude-code'),
    )
    await waitFor(() =>
      expect(handlers.onChanged).toHaveBeenCalledWith(GROUP, '已中断 Claude Code 的在途调用'),
    )
  })

  it('领取写任务需先填标识；成功后调用 groupClaimTask 并带参与者与标题', async () => {
    const created = {
      task_id: 'feat-c',
      participant: 'cli:claude-code',
      participant_name: 'Claude Code',
      title: '做 C',
      status: 'claimed',
      worktree: 'E:/data/worktrees/group-tasks/g1-feat-c/repo',
    }
    apiMocks.groupClaimTask.mockResolvedValue({ ok: true, task: created, group: GROUP })
    const handlers = renderBar()

    fireEvent.click(screen.getByRole('button', { name: '领取写任务' }))
    expect(handlers.onError).toHaveBeenCalledWith('先填一个写任务标识（字母、数字、下划线、连字符）')
    expect(apiMocks.groupClaimTask).not.toHaveBeenCalled()
    // 上一次动作的 pending 复位后按钮才重新可点。
    await waitFor(() => expect(screen.getByRole('button', { name: '领取写任务' })).not.toBeDisabled())

    fireEvent.change(screen.getByLabelText('新写任务标识'), { target: { value: 'feat-c' } })
    fireEvent.change(screen.getByLabelText('新写任务标题'), { target: { value: '做 C' } })
    fireEvent.click(screen.getByRole('button', { name: '领取写任务' }))

    await waitFor(() =>
      expect(apiMocks.groupClaimTask).toHaveBeenCalledWith('g1', 'feat-c', {
        participant: 'cli:claude-code',
        title: '做 C',
      }),
    )
    await waitFor(() =>
      expect(handlers.onChanged).toHaveBeenCalledWith(GROUP, '已为 Claude Code 领取写任务 feat-c'),
    )
  })

  it('提交待审调用 groupSubmitTask 并携带备注', async () => {
    apiMocks.groupSubmitTask.mockResolvedValue({
      ok: true,
      task: { ...GROUP.tasks[0], status: 'submitted' },
      group: GROUP,
    })
    const handlers = renderBar()
    fireEvent.change(screen.getByLabelText('feat-a 备注'), { target: { value: '已经改好' } })
    fireEvent.click(screen.getByRole('button', { name: '提交待审' }))
    await waitFor(() =>
      expect(apiMocks.groupSubmitTask).toHaveBeenCalledWith('g1', 'feat-a', { summary: '已经改好' }),
    )
    await waitFor(() =>
      expect(handlers.onChanged).toHaveBeenCalledWith(
        GROUP,
        '写任务 feat-a 已提交：请审阅 diff 后合并或拒绝',
      ),
    )
  })

  it('合并到工作区调用 groupMergeTask 并刷新外层视图', async () => {
    apiMocks.groupMergeTask.mockResolvedValue({
      ok: true,
      task: { ...GROUP.tasks[1], status: 'merged' },
      group: GROUP,
      changes: [
        { change_id: 'c1', path: 'src/a.py', action: 'modified', status: 'applied' },
        { change_id: 'c2', path: 'src/b.py', action: 'added', status: 'applied' },
      ],
    })
    const handlers = renderBar()
    fireEvent.change(screen.getByLabelText('feat-b 备注'), { target: { value: 'LGTM' } })
    fireEvent.click(screen.getByRole('button', { name: '合并到工作区' }))
    await waitFor(() =>
      expect(apiMocks.groupMergeTask).toHaveBeenCalledWith('g1', 'feat-b', { note: 'LGTM' }),
    )
    await waitFor(() =>
      expect(handlers.onChanged).toHaveBeenCalledWith(
        GROUP,
        '已合并 feat-b（2 个文件改动，可在变更审阅里逐条撤销）',
      ),
    )
    expect(handlers.onRefresh).toHaveBeenCalledTimes(1)
  })

  it('拒绝调用 groupRejectTask（无备注时传 undefined）', async () => {
    apiMocks.groupRejectTask.mockResolvedValue({
      ok: true,
      task: { ...GROUP.tasks[1], status: 'rejected' },
      group: GROUP,
    })
    const handlers = renderBar()
    fireEvent.click(screen.getByRole('button', { name: '拒绝' }))
    await waitFor(() =>
      expect(apiMocks.groupRejectTask).toHaveBeenCalledWith('g1', 'feat-b', { note: undefined }),
    )
    await waitFor(() =>
      expect(handlers.onChanged).toHaveBeenCalledWith(
        GROUP,
        '已拒绝 feat-b：未写入工作区，写令牌已回收',
      ),
    )
  })

  it('接口失败时把错误交给 onError，按钮在失败后恢复可用', async () => {
    apiMocks.groupPauseAll.mockRejectedValue(new Error('后端不可用'))
    const handlers = renderBar()
    const button = screen.getByRole('button', { name: '全体暂停' })
    fireEvent.click(button)
    await waitFor(() => expect(handlers.onError).toHaveBeenCalledWith('后端不可用'))
    await waitFor(() => expect(button).not.toBeDisabled())
  })

  it('没有外部 CLI 参与者时提示阿墨只读且不显示领取表单', () => {
    renderBar({
      ...GROUP,
      participants: [{ agent_id: 'builtin:amo', name: '阿墨', role: 'host', mode: 'readonly' }],
      tasks: [],
    })
    expect(screen.getByText(/当前没有外部 CLI 参与者：内置阿墨只读/)).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: '领取写任务' })).toBeNull()
    expect(screen.queryByLabelText('新写任务标识')).toBeNull()
  })
})

describe('App 群聊集成（Agent Hub M2）', () => {
  beforeEach(() => {
    setupAppDefaults()
  })

  it('协作独立展示，侧栏与全景看板共享采样和选中状态', async () => {
    window.history.replaceState({}, '', '/')
    apiMocks.groupResources.mockResolvedValue({
      host: {cpu_percent: 4, memory_bytes: 104857600},
      members: [{session_id:'g1', agent_id:'cli:claude-code', active:true,
        cpu_percent: 13, memory_bytes: 209715200, tokens: 321}],
    })
    render(<App />)
    fireEvent.click(screen.getByRole('button', {name:'团队工作台'}))
    expect(await screen.findByRole('region', {name:'团队工作台'})).toBeVisible()
    fireEvent.click(screen.getByRole('button', {name:'资源监控'}))
    const monitor = within(await screen.findByRole('region', {name:'协作资源监控'}))
    expect(await monitor.findByText(/1 运行中/)).toBeVisible()
    fireEvent.click(monitor.getByText('Claude Code'))
    fireEvent.click(monitor.getByTitle('展开全景看板'))
    expect(monitor.getByText('Claude Code · 群聊 · 联调 · CPU')).toBeVisible()
    expect(monitor.getAllByText('321').length).toBeGreaterThan(0)
    fireEvent.click(monitor.getByText('暂停刷新'))
    expect(monitor.getByText('继续刷新')).toBeVisible()
    fireEvent.click(screen.getByRole('button', {name:'普通对话'}))
    expect(screen.queryByRole('region', {name:'协作资源监控'})).toBeNull()
  })

  it('工作台协作入口直达建群，普通新建快捷键仍默认单聊', async () => {
    window.history.replaceState({}, '', '/')
    render(<App />)
    fireEvent.click(screen.getByRole('button', { name: '智能体协作' }))
    const dialog = await screen.findByRole('dialog', { name: '新建会话' })
    expect(within(dialog).getByRole('button', { name: '创建群聊' })).toBeVisible()
    fireEvent.keyDown(window, { key: 'Escape' })
    await waitFor(() => expect(dialog).not.toBeInTheDocument())
    fireEvent.keyDown(window, { key: 'i', ctrlKey: true })
    expect(screen.getByRole('button', { name: '创建会话' })).toBeVisible()
  })

  it('标题栏和输入框都能打开同一个群聊面板，保留未发送的内容', async () => {
    window.history.replaceState({}, '', '/?session=g1')
    render(<App />)
    const members = await screen.findByRole('button', { name: /2 位成员/ })
    const panel = screen.getByLabelText('多智能体群聊')
    const input = screen.getByLabelText('输入消息')
    fireEvent.change(input, { target: { value: '@amo 请复核' } })
    expect(members).toHaveAttribute('aria-expanded', 'false')
    fireEvent.click(members)
    expect(panel).toBeVisible()
    fireEvent.click(members)
    expect(panel).not.toBeVisible()
    fireEvent.click(screen.getByRole('button', { name: /协作组/ }))
    expect(panel).toBeVisible()
    expect(input).toHaveValue('@amo 请复核')
  })

  it('空群聊点名外部成员保留已有草稿，不会自动派发', async () => {
    apiMocks.getSession.mockResolvedValue(detailWith([]))
    window.history.replaceState({}, '', '/?session=g1')
    render(<App />)
    const target = await screen.findByRole('button', { name: '@claude-code' })
    const input = screen.getByLabelText('输入消息')
    fireEvent.change(input, { target: { value: '请检查工作区' } })
    fireEvent.click(target)
    expect(input).toHaveValue('@claude-code 请检查工作区')
    expect(apiMocks.groupDispatch).not.toHaveBeenCalled()
    fireEvent.click(screen.getByRole('button', { name: /2 位成员/ }))
    fireEvent.click(screen.getByRole('button', { name: '点名 阿墨' }))
    expect(input).toHaveValue('@阿墨 @claude-code 请检查工作区')
    fireEvent.change(screen.getByLabelText('群聊路由方式'), { target: { value: 'host' } })
    expect(screen.queryByRole('button', { name: '@claude-code' })).toBeNull()
    expect(input).toHaveAttribute('placeholder', '给群聊主持人发消息')
  })

  it('打开群聊会话：渲染群聊栏、侧栏群聊徽标与参与者发送者名', async () => {
    window.history.replaceState({}, '', '/?session=g1')
    render(<App />)
    const bar = await screen.findByLabelText('多智能体群聊')
    expect(within(bar).getByText('预算 3/24')).toBeInTheDocument()
    expect(within(bar).getByText('阿墨')).toBeInTheDocument()
    expect(screen.getByText('群聊', { selector: '.session-item__group' })).toBeInTheDocument()
    expect(screen.getByText('README 看起来没问题。')).toBeInTheDocument()
    expect(
      screen.getAllByText('Claude Code', { selector: '.msg__sender' }).length,
    ).toBeGreaterThanOrEqual(1)
    // 群聊中隐藏单智能体绑定与权限档位。
    expect(screen.queryByRole('radiogroup', { name: '权限档位' })).toBeNull()
  })

  it('群聊发送走 groupDispatch，完成后刷新详情并展示新答复与发送者', async () => {
    const user = userEvent.setup()
    window.history.replaceState({}, '', '/?session=g1')
    let dispatched = false
    apiMocks.getSession.mockImplementation(async () =>
      dispatched
        ? detailWith(GROUP_AFTER_EVENTS, { pending_approvals: 0 })
        : detailWith(GROUP_EVENTS, { pending_approvals: 0 }),
    )
    apiMocks.groupDispatch.mockImplementation(async () => {
      dispatched = true
      return {
        dispatch_id: 'd2',
        routing: 'mention',
        targets: ['cli:claude-code'],
        results: [
          {
            participant: 'cli:claude-code',
            sender_name: 'Claude Code',
            mode: 'readonly',
            status: 'completed',
            text: '收到，我来看看',
            output_session: 'sub-2',
          },
        ],
        skipped: [],
        group: GROUP,
      }
    })
    render(<App />)
    await screen.findByLabelText('多智能体群聊')
    await user.type(screen.getByLabelText('输入消息'), '@claude-code 你好{Enter}')

    await waitFor(() =>
      expect(apiMocks.groupDispatch).toHaveBeenCalledWith('g1', { prompt: '@claude-code 你好' }),
    )
    expect(await screen.findByText('1 位参与者已回复')).toBeInTheDocument()
    expect(await screen.findByText('收到，我来看看')).toBeInTheDocument()
    expect(
      screen.getAllByText('Claude Code', { selector: '.msg__sender' }).length,
    ).toBeGreaterThanOrEqual(2)
    // 群聊不走单轮流式接口。
    expect(streamMocks.streamTurn).not.toHaveBeenCalled()
  })

  it('派发失败时把参与者错误显示为错误提示', async () => {
    const user = userEvent.setup()
    window.history.replaceState({}, '', '/?session=g1')
    apiMocks.groupDispatch.mockResolvedValue({
      dispatch_id: 'd3',
      routing: 'mention',
      targets: ['cli:claude-code'],
      results: [
        {
          participant: 'cli:claude-code',
          sender_name: 'Claude Code',
          mode: 'readonly',
          status: 'error',
          text: '',
          output_session: 'sub-3',
          error: 'CLI 超时',
        },
      ],
      skipped: [],
      group: GROUP,
    })
    render(<App />)
    await screen.findByLabelText('多智能体群聊')
    await user.type(screen.getByLabelText('输入消息'), '你好{Enter}')
    expect(await screen.findByText('Claude Code：CLI 超时')).toBeInTheDocument()
  })

  it('暂停/预算跳过后本次不调用任何参与者，并提示跳过原因', async () => {
    const user = userEvent.setup()
    window.history.replaceState({}, '', '/?session=g1')
    apiMocks.groupDispatch.mockResolvedValue({
      dispatch_id: 'd4',
      routing: 'mention',
      targets: [],
      results: [],
      skipped: [{ participant: 'cli:claude-code', reason: 'paused', message: '群聊已暂停，未发起新调用' }],
      group: { ...GROUP, paused: true },
    })
    render(<App />)
    await screen.findByLabelText('多智能体群聊')
    await user.type(screen.getByLabelText('输入消息'), '@claude-code 在吗{Enter}')
    expect(await screen.findByText('本次未调用任何参与者：群聊已暂停，未发起新调用')).toBeInTheDocument()
  })

  it('来自群聊参与者子会话的审批在审批卡上标注来源', async () => {
    window.history.replaceState({}, '', '/?session=g1')
    apiMocks.approvals.mockResolvedValue([
      {
        ...APPROVAL,
        must_confirm: false,
        rememberable: true,
        rememberable_known: true,
        output_session: 'sub-1',
      },
    ])
    render(<App />)
    const dialog = await screen.findByRole('dialog')
    expect(within(dialog).getByText('来自群聊参与者')).toBeInTheDocument()
    expect(within(dialog).getByText(/sub-1/)).toBeInTheDocument()
  })
})

describe('chat 重建：群聊消息的发送者字段', () => {
  it('带 sender/sender_name 的用户与助手事件产出对应字段', () => {
    const { items } = rebuild([
      ev(1, 'user/message', {
        message: { role: 'user', content: [{ type: 'text', text: '@claude-code 你好' }] },
        sender: 'user',
        sender_name: '用户',
      }),
      ev(2, 'assistant/message', {
        message: { role: 'assistant', content: [{ type: 'text', text: '收到' }] },
        sender: 'cli:claude-code',
        sender_name: 'Claude Code',
      }),
    ])
    expect(items).toHaveLength(2)
    expect(items[0]).toMatchObject({ kind: 'user', text: '@claude-code 你好', sender: 'user', senderName: '用户' })
    expect(items[1]).toMatchObject({
      kind: 'assistant',
      text: '收到',
      sender: 'cli:claude-code',
      senderName: 'Claude Code',
    })
  })

  it('普通会话（无 sender）不产生发送者字段', () => {
    const { items } = rebuild([
      ev(1, 'user/message', {
        message: { role: 'user', content: [{ type: 'text', text: '普通消息' }] },
      }),
      ev(2, 'assistant/message', {
        message: { role: 'assistant', content: [{ type: 'text', text: '普通回复' }] },
      }),
    ])
    expect(items).toHaveLength(2)
    expect('sender' in items[0]).toBe(false)
    expect('senderName' in items[0]).toBe(false)
    expect('sender' in items[1]).toBe(false)
    expect('senderName' in items[1]).toBe(false)
  })
})
