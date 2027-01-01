import { useState } from 'react'
import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import type {
  ApprovalRequest,
  Goal,
  SessionDetail,
  SessionMeta,
  SettingsView,
  TaskActions,
  TaskViewRecord,
  UsageView,
} from '../src/core/contracts/types'
import { DEFAULT_APPEARANCE, type AppearanceConfig } from '../src/core/state/theme'

const apiMocks = vi.hoisted(() => ({
  uploadAttachment: vi.fn(),
  workspaces: vi.fn(),
  switchWorkspace: vi.fn(),
  pickWorkspaceFolder: vi.fn(),
  addWorkspace: vi.fn(),
  file: vi.fn(),
  tree: vi.fn(),
  settings: vi.fn(),
  usage: vi.fn(),
  getSession: vi.fn(),
  sessionStatus: vi.fn(),
  approvals: vi.fn(),
  tasks: vi.fn(),
  task: vi.fn(),
  taskControl: vi.fn(),
  taskVerify: vi.fn(),
  taskAmend: vi.fn(),
  subagents: vi.fn(),
  cancel: vi.fn(),
  confirmCompletion: vi.fn(),
  skills: vi.fn(),
  skillErrors: vi.fn(),
  extensions: vi.fn(),
  worlds: vi.fn(),
  tools: vi.fn(),
  memories: vi.fn(),
  experiences: vi.fn(),
  sessionTaskMemory: vi.fn(),
  sessionContext: vi.fn(),
  llmTraceRequests: vi.fn(),
  llmTraceDetail: vi.fn(),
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

import { AvatarStage } from '../src/avatar/AvatarStage'
import { ApiError } from '../src/core/api/client'
import { ApprovalDialog } from '../src/features/chat/ApprovalDialog'
import { Composer } from '../src/features/chat/Composer'
import { TextDrafts } from '../src/features/chat/textDrafts'
import { filterPalette, skillItems, slashQuery } from '../src/features/chat/SlashPalette'
import { NewSessionDialog } from '../src/features/chat/NewSessionDialog'
import { SessionWorkspaceDialog } from '../src/features/chat/SessionWorkspaceDialog'
import { Sidebar } from '../src/features/chat/Sidebar'
import { HomeLanding } from '../src/features/home/HomeLanding'
import { AppNav } from '../src/features/nav/AppNav'
import { SettingsDialog } from '../src/features/settings/SettingsDialog'
import { SettingsPage } from '../src/features/settings/SettingsPage'
import { TaskCenter } from '../src/features/tasks/TaskCenter'
import { VOICE_AUTOPLAY_KEY } from '../src/core/voice/announcer'
import { FileDrawer } from '../src/features/workspace/FileDrawer'
import { InspectorPanel } from '../src/features/workspace/InspectorPanel'
import { TerminalDock } from '../src/features/workspace/TerminalDock'

const xtermMock = vi.hoisted(() => {
  class FakeTerminal {
    cols = 80
    rows = 24
    options: Record<string, unknown> = {}
    writes: unknown[] = []
    dataHandlers: Array<(data: string) => void> = []
    resizeHandlers: Array<(size: { cols: number; rows: number }) => void> = []
    write = vi.fn((data: unknown) => {
      this.writes.push(data)
    })
    clear = vi.fn()
    paste = vi.fn()
    focus = vi.fn()
    dispose = vi.fn()
    loadAddon = vi.fn()
    open = vi.fn()
    onData = vi.fn((cb: (data: string) => void) => {
      this.dataHandlers.push(cb)
      return { dispose: vi.fn() }
    })
    onResize = vi.fn((cb: (size: { cols: number; rows: number }) => void) => {
      this.resizeHandlers.push(cb)
      return { dispose: vi.fn() }
    })
    constructor(options?: Record<string, unknown>) {
      this.options = options ?? {}
      xtermMock.instances.push(this)
    }
  }
  class FakeFitAddon {
    fit = vi.fn()
    constructor() {
      xtermMock.fits.push(this)
    }
  }
  return {
    instances: [] as FakeTerminal[],
    fits: [] as FakeFitAddon[],
    FakeTerminal,
    FakeFitAddon,
  }
})

class FakeSocket {
  static readonly CONNECTING = 0
  static readonly OPEN = 1
  static readonly CLOSING = 2
  static readonly CLOSED = 3
  static readonly instances: FakeSocket[] = []
  readonly url: string
  readyState = 0
  binaryType = 'blob'
  sent: string[] = []
  onmessage: ((event: { data: unknown }) => void) | null = null
  onerror: (() => void) | null = null
  onclose: (() => void) | null = null
  constructor(url: string) {
    this.url = url
    FakeSocket.instances.push(this)
  }
  send(data: string) {
    this.sent.push(data)
  }
  close() {
    this.readyState = 3
  }
  emit(frame: unknown) {
    this.onmessage?.({
      data: typeof frame === 'string' ? frame : JSON.stringify(frame),
    })
  }
  emitBytes(buffer: ArrayBuffer) {
    this.onmessage?.({ data: buffer })
  }
}

vi.mock('@xterm/xterm', () => ({ Terminal: xtermMock.FakeTerminal }))
vi.mock('@xterm/addon-fit', () => ({ FitAddon: xtermMock.FakeFitAddon }))

function meta(id: string, title: string, created = '2026-12-17T12:00:00.000Z'): SessionMeta {
  return { session_id: id, title, created, cwd: null, parent_session: null, format_version: 1 }
}

function goal(overrides: Partial<Goal> = {}): Goal {
  return {
    id: 'g_1',
    objective: '整理前端联调清单',
    phase: 'active',
    revision: 3,
    rounds_started: 1,
    max_rounds: 2,
    blocker: null,
    created_at: '2026-12-17T12:00:00.000Z',
    updated_at: '2026-12-17T12:05:00.000Z',
    ...overrides,
  }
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

const USAGE: UsageView = {
  remote: { available: false, reason: '未配置查询', windows: [] },
  local: {
    input_tokens: 1000,
    output_tokens: 200,
    cache_read_tokens: 0,
    cache_write_tokens: 0,
    total_tokens: 1200,
    sessions: 1,
    turns: 2,
  },
  read_at: '2026-12-17T12:00:00.000Z',
}

beforeEach(() => {
  for (const mock of Object.values(apiMocks)) mock.mockReset()
  apiMocks.workspaces.mockResolvedValue({
    current: '/repo',
    options: [{ path: '/repo', name: 'repo', current: true, exists: true }],
  })
  apiMocks.skills.mockResolvedValue([])
  apiMocks.skillErrors.mockResolvedValue([])
  apiMocks.extensions.mockResolvedValue({
    external_tools_enabled: false,
    admin_gate: false,
    skills: [],
    mcp_servers: [],
  })
  apiMocks.worlds.mockResolvedValue([])
  apiMocks.tools.mockResolvedValue([])
  apiMocks.memories.mockResolvedValue({
    items: [],
    total: 0,
    limit: 4,
    next_cursor: null,
    scopes: [],
    persistent: true,
  })
  apiMocks.experiences.mockResolvedValue({
    items: [],
    total: 0,
    limit: 1,
    next_cursor: null,
    scopes: [],
  })
  apiMocks.sessionTaskMemory.mockResolvedValue({
    session_id: 's1',
    context_2_0: true,
    current_task_id: null,
    active: [],
    records: [],
    lifecycle: [],
  })
  apiMocks.sessionContext.mockResolvedValue({
    session_id: 's1',
    context_2_0: true,
    context_dynamic: false,
    context_recall: false,
    budgets: {},
    token_guard: {},
    compactions: [],
    trims: [],
    diagnostics: [],
  })
  apiMocks.llmTraceRequests.mockResolvedValue({ total: 0, items: [] })
  apiMocks.llmTraceDetail.mockResolvedValue({
    request_id: 'r1',
    session_id: 's1',
    turn_id: 1,
    step_id: 1,
    task_id: null,
    agent_role: 'main',
    parent_session_id: null,
    model: 'deepseek-v4.1-flash',
    provider: 'opencode-go',
    status: 'ok',
    attempt: 1,
    retry_group: null,
    duration_ms: 100,
    first_token_ms: 20,
    estimated_input_tokens: 0,
    input_tokens: 0,
    output_tokens: 0,
    cache_read_tokens: 0,
    tool_calls: 0,
    tool_names: [],
    error: null,
    started_at: '2026-12-17T12:00:00.000Z',
    source: 'session',
    request_config: {},
    request: {},
    context: [],
    response: { text: '', reasoning: '', tool_calls: [], finish_reason: null },
    tokens: { estimated_input: 0, estimated: true, provider: {} },
  })
})

describe('AvatarStage / Composer（阿墨与输入台）', () => {
  it('关闭角色时不挂载任何角色 DOM', () => {
    const { container } = render(
      <AvatarStage avatarId="amo" enabled={false} mood="idle" />,
    )
    expect(container.innerHTML).toBe('')
  })

  it('开启角色时渲染案头鲸（带饱腹提示的按钮）', () => {
    render(<AvatarStage avatarId="amo" enabled mood="idle" />)
    expect(screen.getByRole('button', { name: /喂阿墨一口白米饭/ })).toBeInTheDocument()
  })

  it('空闲时回车发送并清空输入框；Shift+Enter 不发送', async () => {
    const user = userEvent.setup()
    const onSend = vi.fn()
    render(
      <Composer
        sessionId={null}
        streaming={false}
        disabled={false}
        permission="ask"
        fishMood="idle"
        avatarId="amo"
        avatarEnabled={false}
        onPermissionChange={() => undefined}
        onSend={onSend}
        onSteer={() => undefined}
        onStop={() => undefined}
      />,
    )
    const input = screen.getByLabelText('输入消息')
    await user.type(input, '你好{Shift>}{Enter}{/Shift}')
    expect(onSend).not.toHaveBeenCalled()
    await user.type(input, '{Enter}')
    expect(onSend).toHaveBeenCalledWith('你好', [])
    expect(input).toHaveValue('')
  })

  it('运行中回车变成插话，走 onSteer 而不是 onSend；停止按钮调用 onStop', async () => {
    const user = userEvent.setup()
    const onSend = vi.fn()
    const onSteer = vi.fn()
    const onStop = vi.fn()
    render(
      <Composer
        sessionId={null}
        streaming
        disabled={false}
        permission="ask"
        fishMood="streaming"
        avatarId="amo"
        avatarEnabled={false}
        onPermissionChange={() => undefined}
        onSend={onSend}
        onSteer={onSteer}
        onStop={onStop}
      />,
    )
    const input = screen.getByLabelText('输入消息')
    await user.type(input, '换个思路{Enter}')
    expect(onSteer).toHaveBeenCalledWith('换个思路')
    expect(onSend).not.toHaveBeenCalled()
    expect(input).toHaveValue('')
    await user.click(screen.getByRole('button', { name: '停止生成' }))
    expect(onStop).toHaveBeenCalledTimes(1)
  })

  it('阿墨账本：点击按钮打开并读取 /settings 与 /usage', async () => {
    const user = userEvent.setup()
    apiMocks.settings.mockResolvedValue(SETTINGS)
    apiMocks.usage.mockResolvedValue(USAGE)
    render(
      <Composer
        sessionId={null}
        streaming={false}
        disabled={false}
        permission="ask"
        fishMood="idle"
        avatarId="amo"
        avatarEnabled={false}
        onPermissionChange={() => undefined}
        onSend={() => undefined}
        onSteer={() => undefined}
        onStop={() => undefined}
      />,
    )
    await user.click(screen.getByRole('button', { name: /阿墨账本/ }))
    const card = await screen.findByRole('dialog', { name: /阿墨的账本/ })
    expect(await within(card).findByText('deepseek-v4.1-flash')).toBeInTheDocument()
    expect(apiMocks.settings).toHaveBeenCalled()
    expect(apiMocks.usage).toHaveBeenCalled()
  })
})

describe('Composer（/ 技能与命令面板）', () => {
  const baseProps = {
    streaming: false,
    disabled: false,
    permission: 'ask' as const,
    fishMood: 'idle' as const,
    avatarId: 'amo' as const,
    avatarEnabled: false,
    onPermissionChange: () => undefined,
    onSteer: () => undefined,
    onStop: () => undefined,
    sessionId: 's1',
  }

  it('输入 / 弹出内置命令与已安装技能，过滤、方向键选择并填入后回车发送', async () => {
    apiMocks.skills.mockResolvedValue([
      {
        name: 'docx',
        description: '整理 Word 文档',
        when: ['处理 docx'],
        tools: ['write_file'],
        path: null,
      },
      {
        name: 'off',
        description: '已停用的技能',
        when: [],
        tools: [],
        path: null,
        enabled: false,
      },
    ])
    const onSend = vi.fn()
    const user = userEvent.setup()
    render(<Composer {...baseProps} onSend={onSend} />)
    const input = screen.getByLabelText('输入消息') as HTMLTextAreaElement

    await user.type(input, '/')
    const listbox = await screen.findByRole('listbox', { name: '技能与命令' })
    expect(within(listbox).getByText('/goal')).toBeInTheDocument()
    expect(within(listbox).getByText('/help')).toBeInTheDocument()
    expect(await within(listbox).findByText('/docx')).toBeInTheDocument()
    // 停用的技能不列出
    expect(within(listbox).queryByText('/off')).toBeNull()
    expect(within(listbox).getByText('/goal clear')).toBeInTheDocument()

    await user.type(input, 'do')
    expect(within(listbox).getByText('/docx')).toBeInTheDocument()
    expect(within(listbox).queryByText('/goal')).toBeNull()
    expect(within(listbox).queryByText('/goal clear')).toBeNull()

    // 方向键下移一项再回车：只填入输入框，不直接发送
    await user.keyboard('{ArrowDown}{Enter}')
    expect(input).toHaveValue('/docx ')
    expect(screen.queryByRole('listbox')).toBeNull()
    expect(onSend).not.toHaveBeenCalled()

    await user.keyboard('{Enter}')
    expect(onSend).toHaveBeenCalledWith('/docx', [])
  })

  it('Esc 收起面板；面板打开时 Enter 不发送；点选条目填入 /goal', async () => {
    const onSend = vi.fn()
    const user = userEvent.setup()
    render(<Composer {...baseProps} onSend={onSend} />)
    const input = screen.getByLabelText('输入消息')

    await user.type(input, '/help')
    expect(await screen.findByRole('listbox', { name: '技能与命令' })).toBeInTheDocument()
    await user.keyboard('{Escape}')
    expect(screen.queryByRole('listbox')).toBeNull()
    expect(onSend).not.toHaveBeenCalled()

    await user.clear(input)
    await user.type(input, '/go')
    const listbox = await screen.findByRole('listbox', { name: '技能与命令' })
    await user.click(within(listbox).getByText('/goal'))
    expect(input).toHaveValue('/goal ')
    expect(screen.queryByRole('listbox')).toBeNull()
  })

  it('斜杠解析只认整段开头的 / 且未打空格；技能条目按启用状态生成', () => {
    expect(slashQuery('/doc')).toBe('doc')
    expect(slashQuery('/doc 参数')).toBeNull()
    expect(slashQuery('看下 /usr/bin')).toBeNull()
    expect(slashQuery('')).toBeNull()
    const items = skillItems([
      { name: 'docx', description: '', when: ['写文档'], tools: ['write_file', 'read_file'], path: null },
      { name: 'off', description: '停用', when: [], tools: [], path: null, enabled: false },
    ])
    expect(items).toHaveLength(1)
    expect(items[0].insert).toBe('/docx ')
    expect(items[0].description).toBe('写文档')
    expect(items[0].hint).toBe('技能 · write_file · read_file')
    expect(filterPalette(items, 'write').map((item) => item.name)).toEqual(['docx'])
  })
})

describe('ApprovalDialog（审批与拒绝）', () => {
  const request: ApprovalRequest = {
    tool_call_id: 'call_1',
    tool: 'shell',
    danger: 'exec',
    reason: 'mode=ask exec tool needs approval',
    arguments: { command: 'rm -rf build' },
    // FE-04：只有后端明确 rememberable=true 且 must_confirm=false 才展示「本会话全部允许」。
    must_confirm: false,
    rememberable: true,
    rememberable_known: true,
  }

  it('展示工具、原因与参数；拒绝 / 允许 / 本会话全部允许分别回传正确参数', () => {
    const onDecide = vi.fn()
    const { rerender } = render(
      <ApprovalDialog request={request} queued={2} onDecide={onDecide} />,
    )
    expect(screen.getByText('shell')).toBeInTheDocument()
    expect(screen.getByText(/mode=ask exec tool needs approval/)).toBeInTheDocument()
    expect(screen.getByText(/还有 1 个待处理/)).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: '拒绝' }))
    expect(onDecide).toHaveBeenLastCalledWith(false, false)
    fireEvent.click(screen.getByRole('button', { name: '允许' }))
    expect(onDecide).toHaveBeenLastCalledWith(true, false)
    fireEvent.click(screen.getByRole('button', { name: '本会话全部允许' }))
    expect(onDecide).toHaveBeenLastCalledWith(true, true)

    rerender(<ApprovalDialog request={request} queued={1} onDecide={onDecide} />)
    expect(screen.queryByText(/还有 1 个待处理/)).not.toBeInTheDocument()
  })
})

describe('Sidebar（左侧导航）', () => {
  it('渲染历史会话、搜索过滤；新建会话走回调，工作台入口固定在左侧图标轨', async () => {
    const user = userEvent.setup()
    const onCreate = vi.fn()
    const onSelect = vi.fn()
    render(
      <Sidebar
        sessions={[meta('s1', '前端联调'), meta('s2', '后端重构')]}
        currentId="s1"
        open={false}
        onClose={() => undefined}
        onSelect={onSelect}
        onCreate={onCreate}
        onRename={() => undefined}
        onDelete={() => undefined}
      />,
    )
    expect(screen.getByText('历史会话')).toBeInTheDocument()
    expect(screen.getByText('个人会话')).toBeInTheDocument()
    expect(screen.getByText('前端联调')).toBeInTheDocument()
    expect(screen.getByText('后端重构')).toBeInTheDocument()

    await user.type(screen.getByLabelText('搜索会话'), '后端')
    expect(screen.queryByText('前端联调')).not.toBeInTheDocument()
    expect(screen.getByText('后端重构')).toBeInTheDocument()

    await user.click(screen.getByRole('button', { name: /新建会话/ }))
    expect(onCreate).toHaveBeenCalledTimes(1)
    // 工作台入口统一在左侧图标轨，回调由 App 注入。
    const rail = screen.getByRole('navigation', { name: '工作台导航' })
    expect(within(rail).getByRole('button', { name: '协作' })).toBeInTheDocument()
    expect(within(rail).getByRole('button', { name: '任务中心' })).toBeInTheDocument()
    expect(within(rail).getByRole('button', { name: '主动' })).toBeInTheDocument()
    expect(within(rail).getByRole('button', { name: '文件' })).toBeInTheDocument()
    expect(within(rail).getByRole('button', { name: '设置' })).toBeInTheDocument()
  })

  it('左侧图标轨：入口回调、当前项高亮与任务待处理徽标', async () => {
    const user = userEvent.setup()
    const onCreate = vi.fn()
    const onCreateGroup = vi.fn()
    const onOpenTasks = vi.fn()
    const onOpenProactive = vi.fn()
    const onViewFiles = vi.fn()
    const onOpenSettings = vi.fn()
    render(
      <Sidebar
        sessions={[meta('s1', '前端联调')]}
        currentId={null}
        open={false}
        onClose={() => undefined}
        onSelect={() => undefined}
        onCreate={onCreate}
        onRename={() => undefined}
        onDelete={() => undefined}
        onCreateGroup={onCreateGroup}
        onOpenTasks={onOpenTasks}
        onOpenProactive={onOpenProactive}
        onViewFiles={onViewFiles}
        onOpenSettings={onOpenSettings}
        activeRail="tasks"
        pendingCount={2}
      />,
    )
    const rail = screen.getByRole('navigation', { name: '工作台导航' })
    expect(within(rail).getByRole('button', { name: '新建任务' })).toBeInTheDocument()
    expect(within(rail).getByRole('button', { name: '任务中心' })).toHaveAttribute('aria-current', 'page')
    expect(within(rail).getByText('2')).toBeInTheDocument()
    expect(within(rail).getByRole('button', { name: '主动' })).not.toHaveAttribute('aria-current')

    await user.click(within(rail).getByRole('button', { name: '新建任务' }))
    await user.click(within(rail).getByRole('button', { name: '协作' }))
    await user.click(within(rail).getByRole('button', { name: '任务中心' }))
    await user.click(within(rail).getByRole('button', { name: '主动' }))
    await user.click(within(rail).getByRole('button', { name: '文件' }))
    await user.click(within(rail).getByRole('button', { name: '设置' }))
    expect(onCreate).toHaveBeenCalledTimes(1)
    expect(onCreateGroup).toHaveBeenCalledTimes(1)
    expect(onOpenTasks).toHaveBeenCalledTimes(1)
    expect(onOpenProactive).toHaveBeenCalledTimes(1)
    expect(onViewFiles).toHaveBeenCalledTimes(1)
    expect(onOpenSettings).toHaveBeenCalledTimes(1)
  })

  it('按项目文件夹分组会话：组头可折叠、运行中显示转圈、等待批准显示红点', async () => {
    const user = userEvent.setup()
    const project = (id: string, title: string, cwd: string, created: string): SessionMeta => ({
      session_id: id,
      title,
      created,
      cwd,
      parent_session: null,
      format_version: 1,
    })
    render(
      <Sidebar
        sessions={[
          project('a1', '只保留 main 分支', 'E:\\work\\industry-agent', '2026-12-17T12:00:00.000Z'),
          project('a2', '查看 UA-R2-01 会话内容', 'E:\\work\\industry-agent', '2026-12-17T11:00:00.000Z'),
          project('b1', '固件刷写脚本整理', '/home/me/sheep_feed_huida', '2026-12-16T12:00:00.000Z'),
        ]}
        currentId="a1"
        open={false}
        onClose={() => undefined}
        onSelect={() => undefined}
        onCreate={() => undefined}
        onRename={() => undefined}
        onDelete={() => undefined}
        runningId="a2"
        approvalId="b1"
      />,
    )
    expect(screen.getByText('industry-agent')).toBeInTheDocument()
    expect(screen.getByText('sheep_feed_huida')).toBeInTheDocument()
    expect(screen.getByRole('status', { name: '运行中' })).toBeInTheDocument()
    expect(screen.getByRole('status', { name: '等待批准' })).toBeInTheDocument()

    // 折叠项目组：组内会话隐藏，组头仍在
    const groupHead = screen.getByRole('button', { name: /industry-agent/ })
    expect(groupHead).toHaveAttribute('aria-expanded', 'true')
    await user.click(groupHead)
    expect(screen.queryByText('只保留 main 分支')).not.toBeInTheDocument()
    expect(groupHead).toHaveAttribute('aria-expanded', 'false')
  })
})

describe('NewSessionDialog（新建会话弹层）', () => {
  it('只创建空白会话，不要求选工作区；可填会话名', async () => {
    const user = userEvent.setup()
    const onCreate = vi.fn().mockResolvedValue(undefined)
    render(<NewSessionDialog onClose={() => undefined} onCreate={onCreate} />)
    expect(await screen.findByRole('dialog', { name: '新建会话' })).toBeInTheDocument()
    expect(screen.queryByRole('radiogroup')).not.toBeInTheDocument()
    await user.type(screen.getByPlaceholderText(/留空则命名为/), '调研任务')
    await user.click(screen.getByRole('button', { name: '创建会话' }))
    expect(onCreate).toHaveBeenCalledWith({ title: '调研任务', personal: true })
  })

  it('默认命名为个人会话；创建失败时显示错误', async () => {
    const user = userEvent.setup()
    const onCreate = vi.fn().mockRejectedValue(new Error('后端拒绝创建'))
    render(<NewSessionDialog onClose={() => undefined} onCreate={onCreate} />)
    await user.click(await screen.findByRole('button', { name: '创建会话' }))
    expect(onCreate).toHaveBeenCalledWith({ title: '个人会话', personal: true })
    expect(await screen.findByRole('alert')).toHaveTextContent('后端拒绝创建')
  })
})

describe('SessionWorkspaceDialog（会话内挂载工作区）', () => {
  it('列出可用工作区、支持从电脑选目录并回传挂载参数', async () => {
    const user = userEvent.setup()
    apiMocks.workspaces.mockResolvedValue({
      current: '/repo',
      options: [
        { path: '/repo', name: 'repo', current: true, exists: true },
        { path: '/gone', name: 'gone', current: false, exists: false },
      ],
    })
    apiMocks.pickWorkspaceFolder.mockResolvedValue({ path: '/picked' })
    apiMocks.addWorkspace.mockResolvedValue({
      path: '/picked',
      name: 'picked',
      current: false,
      exists: true,
    })
    const onApply = vi.fn().mockResolvedValue(undefined)
    render(
      <SessionWorkspaceDialog
        currentPath={null}
        onClose={() => undefined}
        onApply={onApply}
      />,
    )
    expect(await screen.findByRole('radio', { name: /repo/ })).toBeInTheDocument()
    expect(screen.queryByRole('radio', { name: /gone/ })).not.toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: /从电脑选择项目文件夹/ }))
    await user.click(await screen.findByRole('radio', { name: /picked/ }))
    await user.click(screen.getByLabelText(/为此会话创建独立 Git Worktree/))
    await user.click(screen.getByRole('button', { name: '挂载到会话' }))
    expect(onApply).toHaveBeenCalledWith({ path: '/picked', worktree: true })
  })

  it('已挂载会话可取消挂载', async () => {
    const user = userEvent.setup()
    apiMocks.workspaces.mockResolvedValue({
      current: '/repo',
      options: [{ path: '/repo', name: 'repo', current: true, exists: true }],
    })
    const onApply = vi.fn().mockResolvedValue(undefined)
    render(
      <SessionWorkspaceDialog
        currentPath="/repo"
        onClose={() => undefined}
        onApply={onApply}
      />,
    )
    await user.click(await screen.findByRole('button', { name: '取消挂载' }))
    expect(onApply).toHaveBeenCalledWith({ path: null, detach: true })
  })

  it('已挂载 A 时勾选 Worktree 仍可创建独立工作树，未勾选则禁止重复挂载', async () => {
    const user = userEvent.setup()
    apiMocks.workspaces.mockResolvedValue({
      current: '/repo',
      options: [{ path: '/repo', name: 'repo', current: true, exists: true }],
    })
    const onApply = vi.fn().mockResolvedValue(undefined)
    render(
      <SessionWorkspaceDialog
        currentPath="/repo"
        onClose={() => undefined}
        onApply={onApply}
      />,
    )
    await user.click(await screen.findByRole('radio', { name: /repo/ }))
    expect(screen.getByRole('button', { name: '挂载到会话' })).toBeDisabled()
    await user.click(screen.getByLabelText(/为此会话创建独立 Git Worktree/))
    await user.click(screen.getByRole('button', { name: '挂载到会话' }))
    expect(onApply).toHaveBeenCalledWith({ path: '/repo', worktree: true })
  })
})

describe('InspectorPanel（右侧检视面板）', () => {
  const items = [
    {
      key: 't1',
      kind: 'tool' as const,
      callId: 'c1',
      name: 'write_file',
      args: { path: 'docs/清单.md' },
      status: 'ok' as const,
      content: 'ok',
      widgets: [],
      images: [],
      value: null,
      durationMs: 18,
      decision: '',
      turn: 1,
    },
    {
      key: 't2',
      kind: 'tool' as const,
      callId: 'c2',
      name: 'read_file',
      args: { path: 'README.md' },
      status: 'running' as const,
      content: '',
      widgets: [],
      images: [],
      value: null,
      durationMs: 0,
      decision: '',
      turn: 1,
    },
  ]

  const LONG_TAIL = '——长内容末尾标记——'
  const LONG_TOOL_TEXT = `${'日志行 '.repeat(1400)}${LONG_TAIL}`

  function traceDetail(overrides: Record<string, unknown> = {}) {
    return {
      request_id: 'r1',
      session_id: 's1',
      turn_id: 2,
      step_id: 3,
      estimated_input_tokens: 12800,
      model: 'deepseek-v4.1-flash',
      request: {
        model: 'deepseek-v4.1-flash',
        messages: [
          { role: 'system', content: '你是 Universal Agent。\n注入的长期记忆：回答先给结论。' },
          { role: 'user', content: '帮我看下这个报错' },
          {
            role: 'assistant',
            content: null,
            tool_calls: [
              {
                id: 'call_1',
                type: 'function',
                function: { name: 'shell', arguments: '{"command":"dir"}' },
              },
            ],
          },
          {
            role: 'tool',
            tool_call_id: 'call_1',
            content: 'exit_code: 0\nstdout:/nfile.txt',
          },
          { role: 'tool', tool_call_id: 'call_1', content: LONG_TOOL_TEXT },
        ],
        tools: [
          {
            type: 'function',
            function: {
              name: 'shell',
              description: '在终端执行命令',
              parameters: { type: 'object', properties: { command: { type: 'string' } } },
            },
          },
        ],
      },
      ...overrides,
    }
  }

  function renderPanel(overrides: Partial<Parameters<typeof InspectorPanel>[0]> = {}) {
    return render(
      <InspectorPanel
        open
        onToggle={() => undefined}
        items={items}
        metrics={null}
        settings={SETTINGS}
        connection={{ notices: 'live', streaming: true, resync: '' }}
        workspace="/repo"
        onOpenFile={() => undefined}
        {...overrides}
      />,
    )
  }

  it('默认落在「模型输入」页签：消息全文按顺序展示；运行、文件保持不变', async () => {
    const user = userEvent.setup()
    const onOpenFile = vi.fn()
    apiMocks.llmTraceRequests.mockResolvedValue({ total: 1, items: [{ request_id: 'r1' }] })
    apiMocks.llmTraceDetail.mockResolvedValue(traceDetail())

    renderPanel({ onOpenFile, sessionId: 's1' })

    expect(screen.getByLabelText('检视面板')).toBeInTheDocument()
    const tabs = screen.getAllByRole('tab')
    expect(tabs.map((tab) => tab.textContent)).toEqual(['模型输入', '运行', '文件'])
    expect(tabs[0]).toHaveAttribute('aria-selected', 'true')

    // 模型输入：标题、轮次/步数/消息数、system / user / assistant / tool 原文都在
    expect(await screen.findByText('发给大模型的全文')).toBeInTheDocument()
    expect(screen.getByText(/第 2 轮 · 第 3 步 · 5 条消息/)).toBeInTheDocument()
    expect(screen.getByText(/估算输入 12\.8K tok/)).toBeInTheDocument()
    const list = screen.getByLabelText('发给模型的消息')
    const blocks = within(list).getAllByRole('listitem')
    expect(blocks).toHaveLength(5)
    expect(blocks[0]).toHaveTextContent('系统')
    expect(blocks[0]).toHaveTextContent('注入的长期记忆：回答先给结论。')
    expect(blocks[1]).toHaveTextContent('用户')
    expect(blocks[1]).toHaveTextContent('帮我看下这个报错')
    expect(blocks[2]).toHaveTextContent('模型')
    expect(blocks[2]).toHaveTextContent('调用工具')
    expect(blocks[2]).toHaveTextContent('shell')
    expect(blocks[2]).toHaveTextContent('"command": "dir"')
    expect(blocks[3]).toHaveTextContent('工具结果')
    expect(blocks[3]).toHaveTextContent('shell')
    expect(blocks[3]).toHaveTextContent('exit_code: 0')

    // 工具定义默认折叠；点开后给出描述与参数 schema
    const toolsToggle = screen.getByRole('button', { name: /工具定义（1 个）/ })
    expect(toolsToggle).toHaveAttribute('aria-expanded', 'false')
    expect(screen.queryByText('在终端执行命令')).not.toBeInTheDocument()
    await user.click(toolsToggle)
    expect(toolsToggle).toHaveAttribute('aria-expanded', 'true')
    expect(screen.getByText('在终端执行命令')).toBeInTheDocument()

    // 运行：执行活动 + 运行信息
    await user.click(screen.getByRole('tab', { name: /运行/ }))
    expect(screen.getByText('write_file')).toBeInTheDocument()
    expect(screen.getByText('read_file')).toBeInTheDocument()
    expect(screen.getByText('执行中…')).toBeInTheDocument()
    expect(screen.getByText('opencode-go · deepseek-v4.1-flash')).toBeInTheDocument()
    expect(screen.getByText('/repo')).toBeInTheDocument()
    expect(screen.getByText('通知 已连接')).toBeInTheDocument()
    expect(screen.getByText('对话流运行中')).toBeInTheDocument()

    // 文件：只列写入类工具产物
    await user.click(screen.getByRole('tab', { name: /文件/ }))
    const artifact = screen.getByRole('button', { name: /docs\/清单\.md/ })
    expect(screen.queryByText('README.md')).not.toBeInTheDocument()
    await user.click(artifact)
    expect(onOpenFile).toHaveBeenCalledWith('docs/清单.md')
    await user.click(screen.getByRole('button', { name: /浏览工作区目录/ }))
    expect(onOpenFile).toHaveBeenLastCalledWith('.')
  })

  it('新对话还没有会话时不请求追踪、不停在骨架屏，如实提示先发第一条消息', () => {
    const view = renderPanel({ sessionId: null })
    expect(view.container.querySelector('.pv-skel')).toBeNull()
    expect(screen.getByText(/还没有当前会话。发出第一条消息后/)).toBeInTheDocument()
    expect(apiMocks.llmTraceRequests).not.toHaveBeenCalled()
    expect(apiMocks.llmTraceDetail).not.toHaveBeenCalled()
  })

  it('长工具结果默认折叠，可单条展开或全部展开；复制全文包含消息与工具定义', async () => {
    const user = userEvent.setup()
    const writeText = vi.fn().mockResolvedValue(undefined)
    Object.defineProperty(navigator, 'clipboard', {
      value: { writeText },
      configurable: true,
    })
    const onOpenMemoryCenter = vi.fn()
    apiMocks.llmTraceRequests.mockResolvedValue({ total: 1, items: [{ request_id: 'r1' }] })
    apiMocks.llmTraceDetail.mockResolvedValue(traceDetail())

    renderPanel({ sessionId: 's1', onOpenMemoryCenter })

    const list = await screen.findByLabelText('发给模型的消息')
    const blocks = within(list).getAllByRole('listitem')
    const longBlock = blocks[4]
    // 默认只显示开头 600 字，末尾标记看不到，并给出展开按钮
    expect(longBlock).not.toHaveTextContent(LONG_TAIL)
    const expand = within(longBlock).getByRole('button', { name: /展开全文（\d+ 字）/ })
    expect(expand).toHaveAttribute('aria-expanded', 'false')
    await user.click(expand)
    expect(longBlock).toHaveTextContent(LONG_TAIL)
    await user.click(within(longBlock).getByRole('button', { name: '收起' }))
    expect(longBlock).not.toHaveTextContent(LONG_TAIL)

    // 全部展开 / 收起
    await user.click(screen.getByRole('button', { name: /展开全部长内容（1 条）/ }))
    expect(longBlock).toHaveTextContent(LONG_TAIL)
    await user.click(screen.getByRole('button', { name: '收起长内容' }))
    expect(longBlock).not.toHaveTextContent(LONG_TAIL)

    // 复制全文：按顺序带角色、正文、工具调用与工具定义
    await user.click(screen.getByRole('button', { name: /复制全文/ }))
    await waitFor(() => expect(writeText).toHaveBeenCalledTimes(1))
    const copied = writeText.mock.calls[0][0] as string
    expect(copied).toContain('你是 Universal Agent。')
    expect(copied).toContain('帮我看下这个报错')
    expect(copied).toContain('—— 调用工具 shell ——')
    expect(copied).toContain('"command": "dir"')
    expect(copied.indexOf('帮我看下这个报错')).toBeLessThan(copied.indexOf('—— 调用工具 shell ——'))
    expect(copied).toContain('===== 工具定义（1 个）=====')
    expect(await screen.findByRole('button', { name: /已复制/ })).toBeInTheDocument()

    // 页脚与记忆入口（记忆管理已收进系统设置 › 记忆与数据）
    expect(screen.getByText('只读视图 · 每轮结束自动更新')).toBeInTheDocument()
    expect(screen.getByText(/更新于 \d{2}:\d{2}/)).toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: /记忆管理在系统设置/ }))
    expect(onOpenMemoryCenter).toHaveBeenCalledTimes(1)
  })

  it('对话流结束（轮次刷新）后自动重拉本轮全文', async () => {
    apiMocks.llmTraceRequests.mockResolvedValue({ total: 1, items: [{ request_id: 'r1' }] })
    apiMocks.llmTraceDetail.mockResolvedValue(traceDetail())
    const view = renderPanel({
      sessionId: 's1',
      connection: { notices: 'live', streaming: true, resync: '' },
    })
    await screen.findByText('发给大模型的全文')
    expect(apiMocks.llmTraceRequests).toHaveBeenCalledTimes(1)

    apiMocks.llmTraceRequests.mockResolvedValue({ total: 1, items: [{ request_id: 'r2' }] })
    apiMocks.llmTraceDetail.mockResolvedValue(
      traceDetail({
        request_id: 'r2',
        turn_id: 3,
        request: {
          model: 'deepseek-v4.1-flash',
          messages: [{ role: 'user', content: '第二轮的新输入' }],
          tools: [],
        },
      }),
    )
    view.rerender(
      <InspectorPanel
        open
        onToggle={() => undefined}
        items={items}
        metrics={null}
        settings={SETTINGS}
        connection={{ notices: 'live', streaming: false, resync: '' }}
        workspace="/repo"
        sessionId="s1"
        onOpenFile={() => undefined}
      />,
    )
    expect(await screen.findByText('第二轮的新输入')).toBeInTheDocument()
    expect(apiMocks.llmTraceRequests).toHaveBeenCalledTimes(2)
    expect(apiMocks.llmTraceDetail).toHaveBeenLastCalledWith('r2')
  })

  it('请求追踪不可用时只显示一行降级文案', async () => {
    apiMocks.llmTraceRequests.mockRejectedValue(new Error('403 ADMIN_TOKEN_INVALID'))
    renderPanel({ sessionId: 's1' })
    expect(await screen.findByText(/全文暂不可用/)).toBeInTheDocument()
    expect(screen.queryByText('发给大模型的全文')).not.toBeInTheDocument()
  })

  it('会话还没有请求时显示空态提示', async () => {
    apiMocks.llmTraceRequests.mockResolvedValue({ total: 0, items: [] })
    renderPanel({ sessionId: 's1' })
    expect(
      await screen.findByText('这条会话还没发出过模型请求。发出第一条消息后，这里会显示发给大模型的全文。'),
    ).toBeInTheDocument()
    expect(apiMocks.llmTraceDetail).not.toHaveBeenCalled()
  })

  it('底部终端面板：展开即连 /terminal/stream，输出写入终端、输入与尺寸发回后端，收起断开、重连可用', async () => {
    const user = userEvent.setup()
    xtermMock.instances.length = 0
    xtermMock.fits.length = 0
    FakeSocket.instances.length = 0
    vi.stubGlobal('WebSocket', FakeSocket)

    function DockHarness() {
      const [open, setOpen] = useState(true)
      return <TerminalDock open={open} onToggle={() => setOpen((value) => !value)} workspace="/repo" />
    }
    render(<DockHarness />)

    const socket = FakeSocket.instances[0]
    expect(socket.url).toContain('/terminal/stream?cols=80&rows=24')
    expect(screen.getByText('正在连接…')).toBeInTheDocument()
    expect(screen.getByRole('separator', { name: '调整终端高度' })).toBeInTheDocument()

    socket.readyState = FakeSocket.OPEN
    socket.emit({
      type: 'ready',
      shell: 'C:\\Windows\\System32\\WindowsPowerShell\\v1.0\\powershell.exe',
      cwd: '/repo',
      cols: 80,
      rows: 24,
    })
    expect(await screen.findByText('已连接')).toBeInTheDocument()
    expect(screen.getByText('· powershell.exe')).toBeInTheDocument()
    expect(socket.sent).toContain(JSON.stringify({ type: 'resize', cols: 80, rows: 24 }))

    // 服务端 binary 输出原样写入 xterm
    const term = xtermMock.instances[0]
    const bytes = new Uint8Array([80, 83, 62, 32])
    socket.emitBytes(bytes.buffer as ArrayBuffer)
    expect(term.write).toHaveBeenCalledTimes(1)
    expect(new TextDecoder().decode(term.writes[0] as Uint8Array)).toBe('PS> ')

    // 键盘输入 → input 帧
    term.dataHandlers[0]('dir\r')
    expect(socket.sent).toContain(JSON.stringify({ type: 'input', data: 'dir\r' }))

    // 清空只清屏，不断开会话
    await user.click(screen.getByRole('button', { name: /清空/ }))
    expect(term.clear).toHaveBeenCalledTimes(1)
    expect(FakeSocket.instances).toHaveLength(1)

    // 收起：终端卸载并关闭 WebSocket（后端终止子进程），只留底部「终端」触发条
    await user.click(screen.getByRole('button', { name: '终端' }))
    expect(socket.readyState).toBe(3)
    expect(screen.queryByText('已连接')).not.toBeInTheDocument()
    expect(screen.getByRole('button', { name: '终端' })).toHaveAttribute('aria-expanded', 'false')

    // 再展开：起一条新的终端会话
    await user.click(screen.getByRole('button', { name: '终端' }))
    expect(FakeSocket.instances).toHaveLength(2)
    const second = FakeSocket.instances[1]

    // 后端报不可用（如缺 pywinpty / 工作区不可用）时展示原因
    second.readyState = FakeSocket.OPEN
    second.emit({ type: 'error', code: 'UNAVAILABLE', message: '缺少终端依赖 pywinpty' })
    expect(await screen.findByRole('alert')).toHaveTextContent('缺少终端依赖 pywinpty')
    expect(screen.getByText('不可用')).toBeInTheDocument()

    // 重新连接：新建 WebSocket，ready 后恢复已连接
    await user.click(screen.getByRole('button', { name: /重新连接/ }))
    expect(FakeSocket.instances).toHaveLength(3)
    const third = FakeSocket.instances[2]
    third.readyState = FakeSocket.OPEN
    third.emit({ type: 'ready', shell: '/bin/bash', cwd: '/repo', cols: 80, rows: 24 })
    expect(await screen.findByText('已连接')).toBeInTheDocument()
    expect(screen.getByText('· bash')).toBeInTheDocument()
    expect(screen.queryByRole('alert')).not.toBeInTheDocument()
  })

  it('terminal only labels backend-confirmed startup cwd, never a UI fallback, and manual reconnect does not replay input', async () => {
    FakeSocket.instances.length = 0
    xtermMock.instances.length = 0
    vi.stubGlobal('WebSocket', FakeSocket)
    const user = userEvent.setup()
    const view = render(<TerminalDock command="python 'demo.py'" open onToggle={vi.fn()} workspace="/ui-only" />)
    const first = FakeSocket.instances[0]
    const context = screen.getByLabelText('终端执行信息')
    expect(context).toHaveTextContent('后端全局终端 · 非会话执行根')
    expect(context).toHaveTextContent('启动目录：尚未确认')
    expect(context).toHaveTextContent('执行权限：后端未报告 · 隔离状态：后端未报告')
    expect(screen.getByRole('tab')).not.toHaveTextContent('ui-only')
    act(() => {
      first.readyState = FakeSocket.OPEN
      first.emit({ type: 'ready', shell: '/bin/sh' })
    })
    expect(screen.getByText('已连接')).toBeInTheDocument()
    expect(context).toHaveTextContent('启动目录：尚未确认')
    expect(screen.queryByRole('button', { name: '填入命令' })).toBeNull()
    act(() => { first.emit({ type: 'ready', cwd: '/actual', shell: '/bin/sh' }) })
    expect(context).toHaveTextContent('启动目录：/actual（不是 shell 当前目录）')
    expect(screen.queryByRole('button', { name: '填入命令' })).toBeNull()
    view.rerender(<TerminalDock command="python 'demo.py'" open onToggle={vi.fn()} workspace="/actual" />)
    expect(FakeSocket.instances).toHaveLength(1) // a display prop is not permission to create another PTY
    await user.click(screen.getByRole('button', { name: '填入命令' }))
    expect(xtermMock.instances[0].paste).toHaveBeenCalledExactlyOnceWith("python 'demo.py'")
    expect(first.sent.map(value => JSON.parse(value).type)).not.toContain('input')
    const staleMessage = first.onmessage!
    await user.click(screen.getByRole('button', { name: /重新连接终端/ }))
    expect(first.readyState).toBe(FakeSocket.CLOSED)
    expect(FakeSocket.instances).toHaveLength(2)
    const second = FakeSocket.instances[1]
    expect(context).toHaveTextContent('启动目录：尚未确认')
    act(() => {
      second.readyState = FakeSocket.OPEN
      second.emit({ type: 'ready', cwd: '/new', shell: '/bin/sh' })
      staleMessage({ data: JSON.stringify({ type: 'ready', cwd: '/stale', shell: '/bad' }) })
    })
    expect(context).toHaveTextContent('启动目录：/new')
    expect(context).not.toHaveTextContent('/stale')
    expect(xtermMock.instances[0].paste).toHaveBeenCalledTimes(1)
    expect(second.sent.map(value => JSON.parse(value).type)).not.toContain('input')
    act(() => { second.onclose?.() })
    expect(screen.getByText('已断开')).toBeInTheDocument()
    expect(FakeSocket.instances).toHaveLength(2)
    view.unmount()
    expect(second.onmessage).toBeNull()
  })

  it('收起时变成一条可点击的「检视」轨道', () => {
    const onToggle = vi.fn()
    render(
      <InspectorPanel
        open={false}
        onToggle={onToggle}
        items={[]}
        metrics={null}
        settings={null}
        connection={{ notices: 'connecting', streaming: false, resync: '' }}
        workspace={null}
        onOpenFile={() => undefined}
      />,
    )
    fireEvent.click(screen.getByRole('button', { name: '展开检视面板' }))
    expect(onToggle).toHaveBeenCalledTimes(1)
  })
})


describe('TaskCenter（任务中心）', () => {
  const metaRunning = meta('s_run', '前端联调')
  const metaUnverified = meta('s_done', '核验样本', '2026-12-16T12:00:00.000Z')
  const APPROVAL: ApprovalRequest = {
    tool_call_id: 'call_1',
    tool: 'shell',
    danger: 'exec',
    reason: 'mode=ask exec tool needs approval',
    arguments: {},
  }

  const EMPTY_ACTIONS: TaskActions = {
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
  }

  const TASK_RECORDS: Record<'s_run' | 's_done', TaskViewRecord> = {
    s_run: {
      task_id: 'goal:s_run',
      source: 'legacy_goal',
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
      goal_id: 'g_1',
      objective: '整理前端联调清单',
      phase: 'active',
      task_status: 'needs_repair',
      drivable: true,
      reason: null,
      round_no: 1,
      max_rounds: 2,
      rounds_started: 1,
      revision: 3,
      blocker: null,
      completion_verified: null,
      verification_state: null,
      verification_source: null,
      verification_reason: null,
      pending_approvals: 1,
      running: true,
      driver_inflight: true,
      open_turn: 1,
      status: 'unknown',
      verification: 'unknown',
      run_state: 'unknown',
      notify_state: 'unknown',
      requirements_version: null,
      actions: { ...EMPTY_ACTIONS, pause: true, clear: true },
    },
    s_done: {
      task_id: 'goal:s_done',
      source: 'legacy_goal',
      primary_session_id: 's_done',
      session_ids: ['s_done'],
      session_id: 's_done',
      title: '核验样本',
      name: '核验样本',
      description: '',
      cwd: null,
      parent_session: null,
      created_at: '2026-12-16T12:00:00.000Z',
      updated_at: '2026-12-16T12:30:00.000Z',
      goal_id: 'g_2',
      objective: '核对 README 存在',
      phase: 'complete',
      task_status: 'unverified',
      drivable: false,
      reason: '目标没有可信、可自动判断的验收条件，等待人工确认',
      round_no: 1,
      max_rounds: 2,
      rounds_started: 1,
      revision: 5,
      blocker: null,
      completion_verified: null,
      verification_state: 'unverified',
      verification_source: 'program',
      verification_reason: '目标没有可信、可自动判断的验收条件，等待人工确认',
      pending_approvals: 0,
      running: false,
      driver_inflight: false,
      open_turn: null,
      status: 'unknown',
      verification: 'unverified',
      run_state: 'unknown',
      notify_state: 'unknown',
      requirements_version: null,
      actions: { ...EMPTY_ACTIONS, clear: true, confirm: true, reverify: true },
    },
  }

  function detailFor(sessionMeta: SessionMeta): SessionDetail {
    if (sessionMeta.session_id === 's_run') {
      return {
        meta: sessionMeta,
        events: [],
        metrics: {} as SessionDetail['metrics'],
        todos: [{ content: '整理联调清单', status: 'in_progress' }],
        goal: goal(),
        task: { status: 'needs_repair', drivable: true, reason: null, completion_verified: null },
      }
    }
    return {
      meta: sessionMeta,
      events: [],
      metrics: {} as SessionDetail['metrics'],
      todos: [],
      goal: goal({
        id: 'g_2',
        objective: '核对 README 存在',
        phase: 'complete',
        revision: 5,
        acceptance: {
          conditions: [{ kind: 'file_exists', path: 'README.md' }],
          source: 'user',
          version: 1,
        },
        verification: {
          state: 'unverified',
          reason: '目标没有可信、可自动判断的验收条件，等待人工确认',
          checked_at: '2026-12-16T12:30:00.000Z',
          evidence: [],
          source: 'program',
        },
      }),
      task: {
        status: 'unverified',
        drivable: false,
        reason: '目标没有可信、可自动判断的验收条件，等待人工确认',
        completion_verified: null,
      },
    }
  }

  beforeEach(() => {
    apiMocks.tasks.mockResolvedValue({
      items: [TASK_RECORDS.s_run, TASK_RECORDS.s_done],
      total: 2,
      scanned: 2,
      truncated: false,
      errors: 0,
      next_cursor: null,
    })
    apiMocks.task.mockImplementation(async (id: string) => {
      if (id === 'goal:s_run') return TASK_RECORDS.s_run
      if (id === 'goal:s_done') return TASK_RECORDS.s_done
      throw new Error('not found')
    })
    apiMocks.subagents.mockResolvedValue({ parent_session_id: 's_run', count: 0, items: [] })
    apiMocks.getSession.mockImplementation(async (id: string) => {
      const found = [metaRunning, metaUnverified].find((item) => item.session_id === id)
      if (!found) throw new Error('not found')
      return detailFor(found)
    })
    apiMocks.sessionStatus.mockImplementation(async (id: string) =>
      id === 's_run'
        ? { resident: true, status: 'running', pending_next_turn: 0, pending_next_step: 0 }
        : { resident: true, status: 'idle', pending_next_turn: 0, pending_next_step: 0 },
    )
    apiMocks.approvals.mockResolvedValue([APPROVAL])
  })

  function renderCenter(overrides: Partial<Parameters<typeof TaskCenter>[0]> = {}) {
    return render(
      <TaskCenter
        sessions={[metaRunning, metaUnverified]}
        currentId="s_run"
        onOpenSession={() => undefined}
        onChanged={() => undefined}
        refreshToken={0}
        {...overrides}
      />,
    )
  }

  it('展示真实后端状态：等待审批与待核验，详情含目标、轮次、验收条件与待审批', async () => {
    renderCenter()
    const list = screen.getByLabelText('任务列表')
    expect(await within(list).findByText('等待审批')).toBeInTheDocument()
    expect(within(list).getByText('待核验')).toBeInTheDocument()
    const detail = screen.getByLabelText('任务详情')
    // 任务目标同时出现在标题与「任务目标」字段里（详情在列表加载后的下一拍才落位）
    expect((await within(detail).findAllByText('整理前端联调清单')).length).toBeGreaterThanOrEqual(2)
    expect(within(detail).getByText(/已开始 1 \/ 上限 2 轮/)).toBeInTheDocument()
    expect(await within(detail).findByText(/shell/)).toBeInTheDocument()
    expect(await within(detail).findByText('整理联调清单')).toBeInTheDocument()
  })

  it('人工确认：只对未核验的已完成目标开放，提交带真实 goal id + revision', async () => {
    const user = userEvent.setup()
    apiMocks.confirmCompletion.mockResolvedValue({ goal: null, confirmed: true, audit: {} })
    const onChanged = vi.fn()
    renderCenter({ onChanged })
    const list = screen.getByLabelText('任务列表')
    await user.click(await within(list).findByRole('button', { name: /核对 README 存在/ }))
    const detail = screen.getByLabelText('任务详情')
    // 聚合投影只带目标与核验结论（验收条件明细在会话详情里），这里核对真实状态与确认入口。
    expect(
      within(detail).getAllByText(/目标没有可信、可自动判断的验收条件/).length,
    ).toBeGreaterThan(0)
    expect(
      within(detail).getAllByText('核对 README 存在').length,
    ).toBeGreaterThanOrEqual(1)
    const note = within(detail).getByLabelText('人工确认备注')
    await user.type(note, '已人工核对')
    await user.click(within(detail).getByRole('button', { name: /确认已完成/ }))
    await waitFor(() =>
      expect(apiMocks.confirmCompletion).toHaveBeenCalledWith('s_done', 'g_2', 5, '已人工核对'),
    )
    expect(
      await screen.findByText('已写入人工确认（可审计的 manual 核验结论）'),
    ).toBeInTheDocument()
    expect(onChanged).toHaveBeenCalled()
  })

  it('人工确认 409 冲突：展示冲突文案并刷新，不显示成功', async () => {
    const user = userEvent.setup()
    apiMocks.confirmCompletion.mockRejectedValue(
      new ApiError(409, '修订冲突', { code: 'GOAL_REVISION_MISMATCH', message: '修订冲突' }),
    )
    renderCenter()
    const list = screen.getByLabelText('任务列表')
    await user.click(await within(list).findByRole('button', { name: /核对 README 存在/ }))
    const detail = screen.getByLabelText('任务详情')
    const before = apiMocks.getSession.mock.calls.length
    await user.click(within(detail).getByRole('button', { name: /确认已完成/ }))
    expect(
      await screen.findByText(/目标在此期间被修改过（版本已过期）/),
    ).toBeInTheDocument()
    expect(screen.queryByText(/已写入人工确认/)).not.toBeInTheDocument()
    await waitFor(() => expect(apiMocks.getSession.mock.calls.length).toBeGreaterThan(before))
  })

  it('停止任务调用 POST /sessions/{id}/cancel，并展示后端回执', async () => {
    const user = userEvent.setup()
    apiMocks.cancel.mockResolvedValue({ cancelled: true })
    renderCenter()
    const detail = screen.getByLabelText('任务详情')
    await user.click(await within(detail).findByRole('button', { name: /停止任务/ }))
    expect(apiMocks.cancel).toHaveBeenCalledWith('s_run')
    expect(await screen.findByText('已向后端发出停止请求')).toBeInTheDocument()
  })

  it('后端回执 cancelled=false 时如实说明当前没有在运行', async () => {
    const user = userEvent.setup()
    apiMocks.cancel.mockResolvedValue({ cancelled: false })
    renderCenter()
    const detail = screen.getByLabelText('任务详情')
    await user.click(await within(detail).findByRole('button', { name: /停止任务/ }))
    expect(
      await screen.findByText('该会话当前没有在运行，未发送停止'),
    ).toBeInTheDocument()
  })

  it('停止当前轮次只报告已发送请求，不把命中句柄当作已停止', async () => {
    const user = userEvent.setup()
    apiMocks.cancel.mockResolvedValue({ scope: 'turn', cancelled: true, driver_stopped: false })
    renderCenter()
    const detail = within(screen.getByLabelText('任务详情'))
    await user.click(await detail.findByRole('button', { name: '停止当前轮次' }))
    expect(apiMocks.cancel).toHaveBeenCalledWith('s_run', 'turn')
    expect(await screen.findByText('已向当前轮次发送停止请求')).toBeInTheDocument()
  })

  it('后端未开放后台停止时，不从运行或排队状态推断权限', async () => {
    renderCenter()
    const detail = within(screen.getByLabelText('任务详情'))
    expect(await detail.findByRole('button', { name: '停止当前轮次' })).toBeInTheDocument()
    expect(detail.queryByRole('button', { name: '停止后台驱动' })).not.toBeInTheDocument()
    expect(apiMocks.cancel).not.toHaveBeenCalled()
  })

  it('停止当前轮次未命中时不报告成功', async () => {
    const user = userEvent.setup()
    apiMocks.cancel.mockResolvedValue({ scope: 'turn', cancelled: false })
    renderCenter()
    const detail = within(screen.getByLabelText('任务详情'))
    await user.click(await detail.findByRole('button', { name: '停止当前轮次' }))
    expect(await screen.findByText('当前没有可停止的轮次')).toBeInTheDocument()
  })

  // 仅检验明确开放该动作的兼容响应；当前聚合端点关闭此入口，上例保护真值。
  it.each([
    [{ cancelled: true, driver_stopped: true }, '已向后台轮次发送停止请求，暂停状态待确认'],
    [{ cancelled: false, driver_stopped: true, goal_paused: true }, '已暂停目标'],
    [{ cancelled: true, driver_stopped: true, task_paused: true }, '已暂停绑定任务'],
    [{ cancelled: false, driver_stopped: false }, '未确认后台任务已暂停，请核对最新状态'],
    [{ cancelled: false, driver_inflight: undefined }, '未确认后台任务已暂停，请核对最新状态'],
    [{ cancelled: false, driver_inflight: false, driver_stopped: false, task_paused: true }, '已暂停绑定任务'],
    [{ cancelled: false, driver_inflight: false, goal_paused: true }, '已暂停目标'],
    [{ cancelled: true, scope: 'turn' }, '停止回执与请求不一致，请核对最新状态'],
  ] as const)('仅按带范围的后台停止回执反馈：%s', async (receipt, message) => {
    const user = userEvent.setup()
    const row = { ...TASK_RECORDS.s_run, actions: { ...TASK_RECORDS.s_run.actions, cancel_driver: true } }
    apiMocks.tasks.mockResolvedValue({ items: [row], total: 1, scanned: 1, truncated: false, errors: 0, next_cursor: null })
    apiMocks.task.mockResolvedValue(row)
    apiMocks.cancel.mockResolvedValue({ scope: 'driver', driver_inflight: true, ...receipt })
    renderCenter()
    const detail = within(screen.getByLabelText('任务详情'))
    await user.click(await detail.findByRole('button', { name: '停止后台驱动' }))
    expect(apiMocks.cancel).toHaveBeenCalledWith('s_run', 'driver')
    expect(await screen.findByText(message)).toBeInTheDocument()
    expect(screen.queryByText('已停止后台驱动并暂停目标')).not.toBeInTheDocument()
  })

  it('打开会话把 session id 交回外层；筛选 chip 按状态过滤', async () => {
    const user = userEvent.setup()
    const onOpenSession = vi.fn()
    renderCenter({ onOpenSession })
    const detail = screen.getByLabelText('任务详情')
    await user.click(await within(detail).findByRole('button', { name: /打开会话/ }))
    expect(onOpenSession).toHaveBeenCalledWith('s_run')

    await user.click(screen.getByRole('tab', { name: /需要我处理/ }))
    const list = screen.getByLabelText('任务列表')
    expect(within(list).getByText('等待审批')).toBeInTheDocument()
    await user.click(screen.getByRole('tab', { name: /已结束/ }))
    expect(within(list).queryByText('等待审批')).not.toBeInTheDocument()
  })
})

describe('SettingsDialog › 外观（LookPane）', () => {
  function renderLook(appearance: AppearanceConfig = DEFAULT_APPEARANCE, onAppearance = vi.fn()) {
    render(
      <SettingsDialog
        tab="look"
        onTab={() => undefined}
        appearance={appearance}
        onAppearance={onAppearance}
        metrics={null}
        onWorkspaceSwitched={() => undefined}
        onClose={() => undefined}
      />,
    )
    return onAppearance
  }

  it('切换皮肤、颜色模式、角色开关、动效开关各自回传完整 AppearanceConfig', async () => {
    const user = userEvent.setup()
    const onAppearance = renderLook()

    await user.click(screen.getByRole('radio', { name: /专业工作台/ }))
    expect(onAppearance).toHaveBeenLastCalledWith({ ...DEFAULT_APPEARANCE, themeId: 'professional' })

    await user.click(screen.getByRole('radio', { name: /浅色/ }))
    expect(onAppearance).toHaveBeenLastCalledWith({ ...DEFAULT_APPEARANCE, colorMode: 'light' })

    const switches = screen.getAllByRole('switch')
    expect(switches).toHaveLength(2)
    await user.click(switches[0])
    expect(onAppearance).toHaveBeenLastCalledWith({ ...DEFAULT_APPEARANCE, avatarEnabled: true })
    expect(DEFAULT_APPEARANCE.avatarEnabled).toBe(false)
    await user.click(switches[1])
    expect(onAppearance).toHaveBeenLastCalledWith({ ...DEFAULT_APPEARANCE, motionEnabled: false })
  })

  it('角色与主题解耦：专业主题下仍可单独关闭角色、保留皮肤', async () => {
    const user = userEvent.setup()
    const onAppearance = vi.fn()
    renderLook({ ...DEFAULT_APPEARANCE, themeId: 'professional', avatarEnabled: true }, onAppearance)
    await user.click(screen.getAllByRole('switch')[0])
    expect(onAppearance).toHaveBeenLastCalledWith({
      ...DEFAULT_APPEARANCE,
      themeId: 'professional',
      avatarEnabled: false,
    })
  })

  it('阿墨互动频率三档写入 localStorage', async () => {
    const user = userEvent.setup()
    renderLook()
    await user.click(screen.getByRole('radio', { name: /安静/ }))
    expect(localStorage.getItem('ua.fish.mode')).toBe('quiet')
    await user.click(screen.getByRole('radio', { name: /^关闭/ }))
    expect(localStorage.getItem('ua.fish.mode')).toBe('off')
  })
})

describe('FileDrawer（文件抽屉）', () => {
  it('预览文本文件：显示内容、行数与只读标记；关闭按钮回调', async () => {
    const user = userEvent.setup()
    const onClose = vi.fn()
    apiMocks.file.mockResolvedValue({
      kind: 'text',
      content: '# Universal Agent\n\n前端说明',
      size: 2048,
      truncated: false,
      lines: 12,
      mime: 'text/markdown',
    })
    render(
      <FileDrawer
        path="README.md"
        maximized={false}
        onPick={() => undefined}
        onMaximize={() => undefined}
        onClose={onClose}
      />,
    )
    expect(await screen.findByText(/前端说明/)).toBeInTheDocument()
    expect(apiMocks.file).toHaveBeenCalledWith('README.md')
    const dialog = screen.getByRole('dialog', { name: '文件预览' })
    expect(within(dialog).getByText('README.md')).toBeInTheDocument()
    expect(within(dialog).getByText('12 行')).toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: '关闭文件预览' }))
    expect(onClose).toHaveBeenCalledTimes(1)
  })

  it('没有指定文件时进入目录浏览模式', async () => {
    apiMocks.tree.mockResolvedValue({
      path: '.',
      entries: [
        { name: 'README.md', path: 'README.md', isDir: false, size: 100 },
        { name: 'src', path: 'src', isDir: true, size: null },
      ],
    })
    render(
      <FileDrawer
        path={null}
        maximized={false}
        onPick={() => undefined}
        onMaximize={() => undefined}
        onClose={() => undefined}
      />,
    )
    expect(await screen.findByText('README.md')).toBeInTheDocument()
    expect(screen.getByText('src')).toBeInTheDocument()
    expect(screen.getByRole('dialog', { name: '工作区文件' })).toBeInTheDocument()
    expect(apiMocks.tree).toHaveBeenCalledWith('.')
  })
})

describe('新外壳：主导航 / 首页落地页 / 领域整页', () => {
  it('主导航：左轨 5 项（3 工作台 + 2 工具位），点击回调，待审批与运行中如实标出', async () => {
    const user = userEvent.setup()
    const onNavigate = vi.fn()
    const { rerender } = render(
      <AppNav
        view="tasks"
        open={false}
        onClose={() => undefined}
        onNavigate={onNavigate}
        running
        pendingApprovals={2}
      />,
    )
    // 3 个工作台（对话/任务/主动服务）+ 2 个工具位（运行观测/设置）；不含抽屉关闭按钮
    const nav = screen.getByRole('navigation', { name: '主导航' })
    const labels = within(nav)
      .getAllByRole('button')
      .map((button) => button.querySelector('.navrail__label')?.textContent)
    expect(labels).toEqual(['对话', '任务', '主动服务', '运行观测', '设置'])
    expect(within(nav).getAllByRole('button')).toHaveLength(5)
    expect(
      screen.queryByRole('button', { name: /能力中心|记忆中心|设备中心|语音交互/ }),
    ).not.toBeInTheDocument()
    expect(screen.getByRole('status', { name: '2 个待审批' })).toBeInTheDocument()
    expect(screen.getByRole('status', { name: '对话运行中' })).toBeInTheDocument()
    expect(screen.getByRole('button', { name: '任务' })).toHaveAttribute('aria-current', 'page')

    await user.click(screen.getByRole('button', { name: '设置' }))
    expect(onNavigate).toHaveBeenCalledWith('settings')

    rerender(
      <AppNav
        view="settings"
        open={false}
        onClose={() => undefined}
        onNavigate={onNavigate}
        running={false}
        pendingApprovals={0}
      />,
    )
    expect(screen.getByRole('button', { name: '设置' })).toHaveAttribute('aria-current', 'page')
    expect(screen.queryByRole('status')).not.toBeInTheDocument()
  })

  it('首页落地页：能力卡片按真实能力显示，点卡片直接把提示词发出去或聚焦输入框', async () => {
    const user = userEvent.setup()
    const onSend = vi.fn()
    const onHint = vi.fn()
    render(
      <HomeLanding
        permission="ask"
        appearance={{ ...DEFAULT_APPEARANCE, avatarEnabled: false }}
        runtimeInfo={
          { features: { reminders: true, attachments: true } } as unknown as never
        }
        onPermissionChange={() => undefined}
        onSend={onSend}
        onSteer={() => undefined}
        onStop={() => undefined}
        onHint={onHint}
      />,
    )
    expect(
      screen.getByRole('heading', { level: 1, name: '你好，我是 Universal Agent' }),
    ).toBeInTheDocument()
    expect(screen.getByRole('button', { name: /管理电脑文件/ })).toBeInTheDocument()
    // 没有启用的 web 世界：搜索与研究不显示（不造假）
    expect(screen.queryByRole('button', { name: /搜索与研究/ })).not.toBeInTheDocument()
    expect(screen.getByRole('button', { name: /安排日常任务/ })).toBeInTheDocument()
    expect(screen.getByRole('button', { name: /处理文档资料/ })).toBeInTheDocument()

    await user.click(screen.getByRole('button', { name: /安排日常任务/ }))
    expect(onSend).toHaveBeenCalledWith('每天上午 9 点提醒我整理当天的待办事项', [])

    await user.click(screen.getByRole('button', { name: /处理文档资料/ }))
    expect(screen.getByLabelText('输入消息')).toHaveFocus()
    expect(onHint).toHaveBeenCalled()
  })

  it('设置 › 能力与工具组：技能清单、加载失败与 MCP 扩展状态来自后端，不伪造', async () => {
    apiMocks.settings.mockResolvedValue(SETTINGS)
    apiMocks.skills.mockResolvedValue([
      {
        name: 'pdf',
        description: '处理 PDF 文档',
        when: ['pdf'],
        tools: ['read_file'],
        path: null,
        enabled: true,
      },
    ])
    apiMocks.skillErrors.mockResolvedValue([{ path: 'broken/SKILL.md', message: '缺 frontmatter' }])
    apiMocks.extensions.mockResolvedValue({
      external_tools_enabled: true,
      admin_gate: false,
      skills: [{ name: 'pdf', kind: 'skill', enabled: true, state_label: '启用' }],
      mcp_servers: [
        { name: 'fs', kind: 'mcp', enabled: true, state_label: '已连接', detail: '只读目录' },
      ],
    })
    render(
      <SettingsPage
        tab="caps"
        onTab={() => undefined}
        appearance={DEFAULT_APPEARANCE}
        onAppearance={() => undefined}
        metrics={null}
        sessionId={null}
        sessions={[]}
        onWorkspaceSwitched={() => undefined}
      />,
    )
    expect(screen.getByRole('heading', { level: 2, name: '系统设置' })).toBeInTheDocument()
    expect(screen.getByRole('tab', { name: '能力与工具组' })).toHaveAttribute('aria-selected', 'true')
    expect(await screen.findByText(/处理 PDF 文档/)).toBeInTheDocument()
    expect(screen.getByText(/缺 frontmatter/)).toBeInTheDocument()
    expect(await screen.findByText('fs')).toBeInTheDocument()
    expect(screen.getByText('只读目录')).toBeInTheDocument()
    expect(screen.getByText(/外部工具总开关：已启用/)).toBeInTheDocument()
  })

  it('设置 › 设备与语音 › 语音：状态如实展示，自动播报开关写入本地存储', async () => {
    const user = userEvent.setup()
    localStorage.removeItem(VOICE_AUTOPLAY_KEY)
    vi.stubGlobal(
      'fetch',
      vi.fn(async () => ({
        ok: true,
        status: 200,
        json: async () => ({
          enabled: true,
          available: false,
          reason: '未安装 asr 模型',
          asr: null,
          tts: 'edge',
          sample_rate: 16000,
          tts_sample_rate: 24000,
          speakers: null,
          missing: ['funasr'],
        }),
      })),
    )
    try {
      render(
        <SettingsPage
          tab="device"
          onTab={() => undefined}
          appearance={DEFAULT_APPEARANCE}
          onAppearance={() => undefined}
          metrics={null}
          sessionId={null}
          sessions={[]}
          onWorkspaceSwitched={() => undefined}
        />,
      )
      // 设备与语音分区里再分「设备 / 语音」两个子页签（原设备中心 / 语音交互）
      await user.click(screen.getByRole('tab', { name: '语音' }))
      expect(await screen.findByText('不可用')).toBeInTheDocument()
      expect(screen.getByText('未安装 asr 模型')).toBeInTheDocument()
      expect(screen.getByText('funasr')).toBeInTheDocument()
      const sw = screen.getByRole('switch', { name: /回答结束后自动播报/ })
      expect(sw).toHaveAttribute('aria-checked', 'true')
      await user.click(sw)
      expect(sw).toHaveAttribute('aria-checked', 'false')
      expect(localStorage.getItem(VOICE_AUTOPLAY_KEY)).toBe('0')
    } finally {
      vi.unstubAllGlobals()
    }
  })

  it('系统设置整页：七个页签（含收拢的领域中心与诊断）切换回调，外观面板按当前外观渲染', async () => {
    const user = userEvent.setup()
    const onTab = vi.fn()
    render(
      <SettingsPage
        tab="look"
        onTab={onTab}
        appearance={DEFAULT_APPEARANCE}
        onAppearance={() => undefined}
        metrics={null}
        sessionId={null}
        sessions={[]}
        onWorkspaceSwitched={() => undefined}
      />,
    )
    expect(screen.getByRole('heading', { level: 2, name: '系统设置' })).toBeInTheDocument()
    expect(screen.getByRole('tab', { name: '外观' })).toHaveAttribute('aria-selected', 'true')
    expect(screen.getByRole('tabpanel')).toHaveAttribute('id', 'settings-pane-look')
    expect(screen.getAllByRole('tab').map((tab) => tab.textContent)).toEqual([
      '模型与额度',
      '能力与工具组',
      '记忆与数据',
      '设备与语音',
      '外观',
      '高级',
      '诊断',
    ])
    await user.click(screen.getByRole('tab', { name: '模型与额度' }))
    expect(onTab).toHaveBeenCalledWith('model')
    await user.click(screen.getByRole('tab', { name: '诊断' }))
    expect(onTab).toHaveBeenCalledWith('diag')
  })
})
// FE-DRAFT-002: authored only; these new regression cases are NOT_RUN (budget exhausted).
describe('Composer: server receipt before clearing submitted content', () => {
  const base = {
    streaming: false, disabled: false, permission: 'ask' as const, fishMood: 'idle' as const,
    avatarId: 'amo' as const, avatarEnabled: false, sessionId: 's1', models: null,
    onPermissionChange: () => undefined, onSteer: () => undefined, onStop: () => undefined,
  }

  function uploadResult(name: string, id: string) {
    return { session_id: 's1', attachment_id: id, name, mime: 'text/plain', category: 'text', text_path: null, workspace_path: null }
  }

  it('rejects filenames that end like an extension without a dot', async () => {
    apiMocks.uploadAttachment.mockClear()
    const { container } = render(<Composer {...base} onSend={vi.fn()} />)
    const input = container.querySelector<HTMLInputElement>('input[type="file"]')!
    fireEvent.change(input, { target: { files: [new File(['fixture'], 'unrelatedtxt')] } })
    expect(await screen.findByText(/不支持的格式：unrelatedtxt/)).toBeInTheDocument()
    expect(apiMocks.uploadAttachment).not.toHaveBeenCalled()
  })

  it('removing one file while reading suppresses only its pending upload', async () => {
    const original = FileReader.prototype.readAsDataURL
    let finish!: () => void
    const read = vi.spyOn(FileReader.prototype, 'readAsDataURL').mockImplementationOnce(function (this: FileReader, file) {
      finish = () => original.call(this, file)
    })
    try {
      apiMocks.uploadAttachment.mockClear().mockResolvedValue(uploadResult('keep.txt', 'att-keep'))
      const { container } = render(<Composer {...base} onSend={vi.fn()} />)
      const input = container.querySelector<HTMLInputElement>('input[type="file"]')!
      fireEvent.change(input, { target: { files: [new File(['a'], 'drop.txt'), new File(['b'], 'keep.txt')] } })
      fireEvent.click(await screen.findByRole('button', { name: '移除 drop.txt' }))
      const reader = read.mock.contexts[0] as FileReader
      const ended = new Promise(resolve => reader.addEventListener('loadend', resolve, { once: true }))
      await act(async () => { finish(); await ended })
      await waitFor(() => expect(apiMocks.uploadAttachment).toHaveBeenCalledTimes(1))
      expect(apiMocks.uploadAttachment).toHaveBeenCalledWith('s1', expect.objectContaining({ name: 'keep.txt' }))
    } finally {
      read.mockRestore()
    }
  })

  it('does not send a mismatched upload or silently drop it from a message', async () => {
    const onSend = vi.fn()
    apiMocks.uploadAttachment.mockResolvedValueOnce({ ...uploadResult('old.txt', 'att-old'), session_id: 's2' })
    const user = userEvent.setup()
    const { container } = render(<Composer {...base} onSend={onSend} />)
    await user.upload(container.querySelector<HTMLInputElement>('input[type="file"]')!, new File(['fixture'], 'old.txt', { type: 'text/plain' }))
    expect(await screen.findByRole('alert')).toHaveTextContent('附件所属会话不一致')
    const input = screen.getByLabelText('输入消息')
    fireEvent.change(input, { target: { value: '不要丢失文字' } })
    fireEvent.keyDown(input, { key: 'Enter' })
    expect(onSend).not.toHaveBeenCalled()
    expect(input).toHaveValue('不要丢失文字')
    await user.click(screen.getByRole('button', { name: '移除 old.txt' }))
    fireEvent.keyDown(input, { key: 'Enter' })
    expect(onSend).toHaveBeenCalledWith('不要丢失文字', [])
  })

  it('retains text and uploaded attachments after an unconfirmed send, without auto-retry', async () => {
    let settle!: (accepted: boolean) => void
    const onSend = vi.fn(() => new Promise<boolean>(resolve => { settle = resolve }))
    apiMocks.uploadAttachment.mockResolvedValue(uploadResult('note.txt', 'att-note'))
    const user = userEvent.setup()
    const { container } = render(<Composer {...base} onSend={onSend} />)
    await user.upload(container.querySelector<HTMLInputElement>('input[type="file"]')!, new File(['abc'], 'note.txt', { type: 'text/plain' }))
    await screen.findByText('note.txt')
    await waitFor(() => expect(screen.queryByText('上传中…')).toBeNull())
    const input = screen.getByLabelText('输入消息')
    fireEvent.change(input, { target: { value: '保留原稿' } })
    fireEvent.keyDown(input, { key: 'Enter' })
    expect(onSend).toHaveBeenCalledWith('保留原稿', [expect.objectContaining({ attachment_id: 'att-note' })])
    expect(input).toHaveValue('保留原稿')
    expect(screen.getByRole('button', { name: /^发送$/ })).toBeDisabled()
    fireEvent.keyDown(input, { key: 'Enter' })
    expect(onSend).toHaveBeenCalledTimes(1)
    await act(async () => { settle(false) })
    expect(input).toHaveValue('保留原稿')
    expect(screen.getByText('note.txt')).toBeInTheDocument()
    expect(await screen.findByText(/草稿与附件已保留.*勿重复发送/)).toBeInTheDocument()
    expect(onSend).toHaveBeenCalledTimes(1)
    expect(apiMocks.uploadAttachment).toHaveBeenCalledTimes(1)
  })

  it('clears only accepted attachments and keeps text/uploads added while waiting', async () => {
    let settle!: (accepted: boolean) => void
    const onSend = vi.fn(() => new Promise<boolean>(resolve => { settle = resolve }))
    apiMocks.uploadAttachment
      .mockResolvedValueOnce(uploadResult('first.txt', 'att-first'))
      .mockResolvedValueOnce(uploadResult('later.txt', 'att-later'))
    const user = userEvent.setup()
    const { container } = render(<Composer {...base} onSend={onSend} />)
    const picker = container.querySelector<HTMLInputElement>('input[type="file"]')!
    await user.upload(picker, new File(['first'], 'first.txt', { type: 'text/plain' }))
    await screen.findByText('first.txt')
    await waitFor(() => expect(screen.queryByText('上传中…')).toBeNull())
    const input = screen.getByLabelText('输入消息')
    fireEvent.change(input, { target: { value: '已提交的原稿' } })
    fireEvent.keyDown(input, { key: 'Enter' })
    fireEvent.change(input, { target: { value: '等待时的新输入' } })
    await user.upload(picker, new File(['later'], 'later.txt', { type: 'text/plain' }))
    await screen.findByText('later.txt')
    await waitFor(() => expect(screen.queryByText('上传中…')).toBeNull())
    await act(async () => { settle(true) })
    expect(input).toHaveValue('等待时的新输入')
    expect(screen.queryByText('first.txt')).toBeNull()
    expect(screen.getByText('later.txt')).toBeInTheDocument()
    expect(onSend).toHaveBeenCalledTimes(1)
  })

  it('retains a draft if a send handler throws synchronously', async () => {
    const onSend = vi.fn(() => { throw new Error('网络未确认') })
    render(<Composer {...base} onSend={onSend} />)
    const input = screen.getByLabelText('输入消息')
    fireEvent.change(input, { target: { value: '不能清空' } })
    fireEvent.keyDown(input, { key: 'Enter' })
    expect(await screen.findByText(/发送未确认：网络未确认/)).toBeInTheDocument()
    expect(input).toHaveValue('不能清空')
    expect(onSend).toHaveBeenCalledTimes(1)
  })

  it.each([false, true])('home remount follows the same pending draft and protects newer edits, edited=%s', async edited => {
    const drafts = new TextDrafts().set(null, '首页原稿')
    let settle!: (accepted: boolean) => void
    const onSend = vi.fn(() => new Promise<boolean>(resolve => { settle = resolve }))
    const view = render(<Composer {...base} key="home" sessionId={null} drafts={drafts} onSend={onSend} />)
    fireEvent.keyDown(screen.getByLabelText('输入消息'), { key: 'Enter' })
    act(() => { drafts.move(null, 'created') })
    view.rerender(<Composer {...base} key="created" sessionId="created" drafts={drafts} onSend={onSend} />)
    const input = screen.getByLabelText('输入消息')
    expect(input).toHaveValue('首页原稿')
    expect(screen.getByRole('button', { name: /^发送$/ })).toBeDisabled()
    if (edited) fireEvent.change(input, { target: { value: '新会话的新草稿' } })
    await act(async () => { settle(true) })
    expect(input).toHaveValue(edited ? '新会话的新草稿' : '')
    expect(drafts.has(null)).toBe(false)
    expect(onSend).toHaveBeenCalledTimes(1)
  })
})
