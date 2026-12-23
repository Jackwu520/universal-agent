import { fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import type {
  ApprovalRequest,
  Goal,
  SessionDetail,
  SessionMeta,
  SettingsView,
  UsageView,
} from '../src/core/contracts/types'
import { DEFAULT_APPEARANCE, type AppearanceConfig } from '../src/core/state/theme'
import { buildTaskView, type TaskView } from '../src/features/tasks/taskModel'

const apiMocks = vi.hoisted(() => ({
  workspaces: vi.fn(),
  switchWorkspace: vi.fn(),
  file: vi.fn(),
  tree: vi.fn(),
  settings: vi.fn(),
  usage: vi.fn(),
  getSession: vi.fn(),
  sessionStatus: vi.fn(),
  approvals: vi.fn(),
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

import { CapabilityPage } from '../src/features/capability/CapabilityPage'
import { AvatarStage } from '../src/avatar/AvatarStage'
import { ApiError } from '../src/core/api/client'
import { ApprovalDialog } from '../src/features/chat/ApprovalDialog'
import { Composer } from '../src/features/chat/Composer'
import { filterPalette, skillItems, slashQuery } from '../src/features/chat/SlashPalette'
import { NewSessionDialog } from '../src/features/chat/NewSessionDialog'
import { Sidebar } from '../src/features/chat/Sidebar'
import { HomeLanding } from '../src/features/home/HomeLanding'
import { AppNav } from '../src/features/nav/AppNav'
import { SettingsDialog } from '../src/features/settings/SettingsDialog'
import { SettingsPage } from '../src/features/settings/SettingsPage'
import { TaskCenter } from '../src/features/tasks/TaskCenter'
import { VoicePage } from '../src/features/voice/VoicePage'
import { VOICE_AUTOPLAY_KEY } from '../src/core/voice/announcer'
import { FileDrawer } from '../src/features/workspace/FileDrawer'
import { InspectorPanel } from '../src/features/workspace/InspectorPanel'
import { WorkspaceSwitcher } from '../src/features/workspace/WorkspaceSwitcher'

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
    expect(onSend).toHaveBeenCalledWith('你好')
    expect(input).toHaveValue('')
  })

  it('运行中回车变成插话，走 onSteer 而不是 onSend；停止按钮调用 onStop', async () => {
    const user = userEvent.setup()
    const onSend = vi.fn()
    const onSteer = vi.fn()
    const onStop = vi.fn()
    render(
      <Composer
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
  it('渲染历史会话、搜索过滤；新建会话走回调，不再承载页面导航', async () => {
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
    // 页面导航只在左侧主导航栏里，会话二级栏不再重复入口
    expect(screen.queryByRole('button', { name: /任务中心/ })).not.toBeInTheDocument()
    expect(screen.queryByRole('button', { name: '设置' })).not.toBeInTheDocument()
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
  it('列出个人会话与可用工作区，选项目会话后回传绑定工作区的创建参数', async () => {
    const user = userEvent.setup()
    apiMocks.workspaces.mockResolvedValue({
      current: '/repo',
      options: [
        { path: '/repo', name: 'repo', current: true, exists: true },
        { path: '/gone', name: 'gone', current: false, exists: false },
      ],
    })
    const onCreate = vi.fn().mockResolvedValue(undefined)
    render(<NewSessionDialog onClose={() => undefined} onCreate={onCreate} />)
    expect(await screen.findByRole('dialog', { name: '新建会话' })).toBeInTheDocument()
    const project = await screen.findByRole('radio', { name: /repo/ })
    expect(screen.queryByRole('radio', { name: /gone/ })).not.toBeInTheDocument()
    await user.click(project)
    await user.click(screen.getByRole('button', { name: '创建会话' }))
    expect(onCreate).toHaveBeenCalledWith({
      title: '项目会话 · repo',
      personal: false,
      workspaceRoot: '/repo',
    })
  })

  it('默认选个人会话；创建失败时显示错误', async () => {
    const user = userEvent.setup()
    apiMocks.workspaces.mockResolvedValue({ current: '/repo', options: [] })
    const onCreate = vi.fn().mockRejectedValue(new Error('后端拒绝创建'))
    render(<NewSessionDialog onClose={() => undefined} onCreate={onCreate} />)
    await user.click(await screen.findByRole('button', { name: '创建会话' }))
    expect(onCreate).toHaveBeenCalledWith({ title: '个人会话', personal: true })
    expect(await screen.findByRole('alert')).toHaveTextContent('后端拒绝创建')
  })
})

describe('WorkspaceSwitcher（工作区切换）', () => {
  it('列出工作区选项，路径不存在的禁用，选择可用项调用 POST /workspace/switch', async () => {
    const user = userEvent.setup()
    const onSwitched = vi.fn()
    apiMocks.workspaces.mockResolvedValue({
      current: '/repo/a',
      options: [
        { path: '/repo/a', name: 'a', current: true, exists: true },
        { path: '/repo/b', name: 'b', current: false, exists: true },
        { path: '/repo/gone', name: 'gone', current: false, exists: false },
      ],
    })
    apiMocks.switchWorkspace.mockResolvedValue({ path: '/repo/b', name: 'b' })
    render(<WorkspaceSwitcher onSwitched={onSwitched} />)
    const trigger = await screen.findByRole('button', { name: /a/ })
    expect(trigger).toHaveTextContent('a')
    await user.click(trigger)
    const optionB = screen.getByRole('option', { name: /b/ })
    const optionGone = screen.getByRole('option', { name: /gone/ })
    expect(optionGone).toBeDisabled()
    await user.click(optionB)
    expect(apiMocks.switchWorkspace).toHaveBeenCalledWith('/repo/b')
    await waitFor(() => expect(onSwitched).toHaveBeenCalledTimes(1))
  })
})

describe('InspectorPanel（右侧检视面板）', () => {
  const task: TaskView = buildTaskView(
    meta('s1', '前端联调'),
    goal(),
    { status: 'active', drivable: true, reason: null, completion_verified: null },
    [{ content: '整理联调清单', status: 'in_progress' }],
    { resident: true, status: 'running', pending_next_turn: 0, pending_next_step: 0 },
    [],
  )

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
      value: null,
      durationMs: 0,
      decision: '',
      turn: 1,
    },
  ]

  function renderPanel(overrides: Partial<Parameters<typeof InspectorPanel>[0]> = {}) {
    return render(
      <InspectorPanel
        open
        onToggle={() => undefined}
        task={task}
        items={items}
        metrics={null}
        settings={SETTINGS}
        connection={{ notices: 'live', streaming: true, resync: '' }}
        workspace="/repo"
        onOpenFile={() => undefined}
        onStop={() => undefined}
        {...overrides}
      />,
    )
  }

  it('默认落在「记忆」页签：水位 + 当前任务；运行、文件保持不变', async () => {
    const user = userEvent.setup()
    const onOpenFile = vi.fn()
    const onStop = vi.fn()
    renderPanel({ onOpenFile, onStop })

    expect(screen.getByLabelText('检视面板')).toBeInTheDocument()
    const tabs = screen.getAllByRole('tab')
    expect(tabs.map((tab) => tab.textContent)).toEqual(['记忆', '运行', '文件'])
    expect(tabs[0]).toHaveAttribute('aria-selected', 'true')

    // 记忆：水位块 + 当前任务（目标、轮次、Todo、停止）
    expect(screen.getByText('上下文')).toBeInTheDocument()
    expect(screen.getByText('窗口未知')).toBeInTheDocument()
    expect(screen.getByText('整理前端联调清单')).toBeInTheDocument()
    expect(screen.getByText(/第 1\/2 轮/)).toBeInTheDocument()
    expect(screen.getByText('Todo 0/1')).toBeInTheDocument()
    expect(
      await screen.findByText('还没有任务记忆。对话中它会把关键结论记在这里。'),
    ).toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: '停止' }))
    expect(onStop).toHaveBeenCalledTimes(1)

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

  it('记忆页签：水位、注入账本、任务记忆、长期记忆与压缩都来自只读接口', async () => {
    const user = userEvent.setup()
    const onOpenTaskCenter = vi.fn()
    const onOpenMemoryCenter = vi.fn()
    const richTask = buildTaskView(
      meta('s1', '前端联调'),
      goal({ rounds_started: 2, max_rounds: 6, objective: '排查语音服务握手 403' }),
      { status: 'active', drivable: true, reason: null, completion_verified: null },
      [
        { content: '步骤一 已完成', status: 'completed' },
        { content: '步骤二 已完成', status: 'completed' },
        { content: '步骤三 进行中', status: 'in_progress' },
        { content: '步骤四 未开始', status: 'pending' },
        { content: '步骤五 未开始', status: 'pending' },
      ],
      { resident: true, status: 'running', pending_next_turn: 0, pending_next_step: 0 },
      [],
    )
    apiMocks.llmTraceRequests.mockResolvedValue({ total: 1, items: [{ request_id: 'r1' }] })
    apiMocks.llmTraceDetail.mockResolvedValue({
      context: [
        {
          category: 'system_rules',
          label: 'System Rules',
          chars: 6000,
          tokens_estimate: 6200,
          sources: ['prompt:system_rules'],
          estimated: true,
        },
        {
          category: 'history_summary',
          label: '对话历史及摘要',
          chars: 16000,
          tokens_estimate: 16400,
          sources: ['session.history', 'turn_summary'],
          estimated: true,
        },
        {
          category: 'tool_results',
          label: '工具执行结果',
          chars: 9000,
          tokens_estimate: 9100,
          sources: ['tool:read_file', 'tool:bash'],
          estimated: true,
        },
        {
          category: 'tool_definitions',
          label: '工具定义',
          chars: 5800,
          tokens_estimate: 5800,
          sources: ['tool:registry'],
          estimated: true,
        },
        {
          category: 'long_term_memory',
          label: '长期记忆',
          chars: 2600,
          tokens_estimate: 2700,
          sources: ['memory:preference'],
          estimated: true,
        },
        {
          category: 'experience',
          label: '经验记录',
          chars: 1800,
          tokens_estimate: 1900,
          sources: [],
          estimated: true,
        },
      ],
    })
    apiMocks.sessionTaskMemory.mockResolvedValue({
      session_id: 's1',
      context_2_0: true,
      current_task_id: 't1',
      active: [
        {
          kind: 'goal',
          text: '定位 403 的具体拦截环节',
          author: 'program',
          source: { type: 'event', seq: 41 },
          created_at: '2026-12-17T14:31:00.000Z',
        },
        {
          kind: 'progress',
          text: '已确认不是 token 校验',
          author: 'program',
          source: { type: 'event', tool: 'bash' },
          created_at: '2026-12-17T14:32:00.000Z',
        },
        {
          kind: 'constraint',
          text: '只查原因，不改代码',
          author: 'user',
          source: { type: 'event', seq: 38 },
          created_at: '2026-12-17T14:33:00.000Z',
        },
        {
          kind: 'decision',
          text: '先对照中间件注册顺序',
          author: 'model',
          source: { type: 'event', seq: 44 },
          created_at: '2026-12-17T14:34:00.000Z',
        },
      ],
      records: [],
      lifecycle: [],
    })
    apiMocks.memories.mockResolvedValue({
      items: [
        {
          id: 'm1',
          text: '回答先给结论，再给依据。',
          tags: [],
          created: '2026-12-17T10:00:00.000Z',
          kind: 'preference',
          scope: 'global',
          source: 'manual',
          active: true,
        },
        {
          id: 'm2',
          text: '改动前先读 AGENTS.md。',
          tags: ['流程'],
          created: '2026-12-17T10:00:00.000Z',
          kind: 'rule',
          scope: 'workspace',
          source: 'manual',
          active: true,
        },
      ],
      total: 2,
      limit: 4,
      next_cursor: null,
      scopes: [],
      persistent: true,
    })
    apiMocks.experiences.mockImplementation(async (params: { status?: string } = {}) => ({
      items: [],
      total: params.status === 'confirmed' ? 12 : 3,
      limit: 1,
      next_cursor: null,
      scopes: [],
    }))
    apiMocks.sessionContext.mockResolvedValue({
      session_id: 's1',
      context_2_0: true,
      context_dynamic: true,
      context_recall: false,
      budgets: {},
      token_guard: {},
      compactions: [
        { seq: 10, ts: '2026-12-17T14:32:00', before_chars: 18400, after_chars: 6200 },
      ],
      trims: [{ seq: 12, ts: '2026-12-17T14:36:00', reason: 'budget' }],
      diagnostics: [],
    })

    renderPanel({
      task: richTask,
      sessionId: 's1',
      usage: { input_tokens: 12800, output_tokens: 1300, cache_read_tokens: 35300, cache_write_tokens: 0 },
      contextTokens: 48100,
      turn: 2,
      settings: {
        ...SETTINGS,
        llm_budget: {
          context_window: 1_000_000,
          max_output_tokens: null,
          safety_margin_tokens: null,
          source: 'explicit',
          enabled: true,
          reason: null,
          effective_input_budget: null,
          output_reserve: null,
        },
      },
      onOpenTaskCenter,
      onOpenMemoryCenter,
    })

    // S1 水位与命中
    expect(screen.getByText('48.1K')).toBeInTheDocument()
    expect(screen.getByText('/ 1.0M tok')).toBeInTheDocument()
    expect(screen.getByText('4.8%')).toBeInTheDocument()
    expect(screen.getByText('73%')).toBeInTheDocument()
    expect(screen.getByText(/按最近一次请求的 prompt token 与模型窗口计算 · 第 2 轮/)).toBeInTheDocument()

    // S2 本轮注入：默认 4 类，展开全部 6 类，可展开来源
    expect(await screen.findByText('对话历史及摘要')).toBeInTheDocument()
    expect(screen.getByText('42.1K tok')).toBeInTheDocument()
    expect(screen.queryByText('经验记录')).not.toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: '展开全部 6 项' }))
    expect(screen.getByText('经验记录')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: '收起' })).toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: /System Rules/ }))
    expect(screen.getByText(/来源：/)).toHaveTextContent('来源：prompt:system_rules')

    // S3 当前任务：轮次、Todo 进度、3 条 Todo + 还有 2 条
    expect(screen.getByText('第 2/6 轮')).toBeInTheDocument()
    expect(screen.getByText('排查语音服务握手 403')).toBeInTheDocument()
    expect(screen.getByText('Todo 2/5')).toBeInTheDocument()
    expect(screen.getByText('还有 2 条')).toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: /去任务中心/ }))
    expect(onOpenTaskCenter).toHaveBeenCalledTimes(1)

    // S4 任务记忆：标签映射、出处、展开其余 1 条
    expect(screen.getByText('定位 403 的具体拦截环节')).toBeInTheDocument()
    expect(screen.getByText('程序 · #seq:41')).toBeInTheDocument()
    expect(screen.getByText('约束')).toBeInTheDocument()
    expect(screen.queryByText('先对照中间件注册顺序')).not.toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: '展开其余 1 条' }))
    expect(screen.getByText('先对照中间件注册顺序')).toBeInTheDocument()
    expect(screen.getByText('模型笔记 · #seq:44')).toBeInTheDocument()

    // S5 长期记忆：偏好/规则、作用域、经验计数、记忆中心入口
    expect(screen.getByText('回答先给结论，再给依据。')).toBeInTheDocument()
    expect(screen.getByText('全局')).toBeInTheDocument()
    expect(screen.getByText('工作区 · 流程')).toBeInTheDocument()
    expect(
      screen.getByText(
        (_content, element) =>
          element?.classList.contains('mp-exp-line') === true &&
          element.textContent?.replace(/\s+/g, ' ').includes('已确认 12 条') === true &&
          element.textContent?.includes('候选 3 条') === true,
      ),
    ).toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: /在记忆中心管理/ }))
    expect(onOpenMemoryCenter).toHaveBeenCalledTimes(1)

    // S6 遗忘与压缩
    expect(screen.getByText('压缩 1 · 裁剪 1')).toBeInTheDocument()
    expect(screen.getByText('最近压缩：18,400 字 → 6,200 字 · 14:32')).toBeInTheDocument()
    expect(screen.getByText('最近裁剪：预算裁剪 · 14:36')).toBeInTheDocument()

    // 页脚：只读说明 + 更新时间
    expect(screen.getByText('只读视图 · 每轮结束自动更新')).toBeInTheDocument()
    expect(screen.getByText(/更新于 \d{2}:\d{2}/)).toBeInTheDocument()
  })

  it('注入明细不可用时只显示一行降级文案，不显示类目或数字', async () => {
    apiMocks.llmTraceRequests.mockRejectedValue(new Error('403 ADMIN_TOKEN_INVALID'))
    renderPanel({ sessionId: 's1' })
    expect(
      await screen.findByText('注入明细暂不可用：请求追踪未开启或本次会话未取得管理授权。'),
    ).toBeInTheDocument()
    expect(screen.queryByText('System Rules')).not.toBeInTheDocument()
    expect(screen.queryByText('本轮注入')).toBeInTheDocument()
    expect(screen.queryByText('展开全部 6 项')).not.toBeInTheDocument()
  })

  it('收起时变成一条可点击的「检视」轨道', () => {
    const onToggle = vi.fn()
    render(
      <InspectorPanel
        open={false}
        onToggle={onToggle}
        task={null}
        items={[]}
        metrics={null}
        settings={null}
        connection={{ notices: 'connecting', streaming: false, resync: '' }}
        workspace={null}
        onOpenFile={() => undefined}
        onStop={() => undefined}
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
    expect(within(detail).getByText(/shell/)).toBeInTheDocument()
    expect(within(detail).getByText('整理联调清单')).toBeInTheDocument()
  })

  it('人工确认：只对未核验的已完成目标开放，提交带真实 goal id + revision', async () => {
    const user = userEvent.setup()
    apiMocks.confirmCompletion.mockResolvedValue({ goal: null, confirmed: true, audit: {} })
    const onChanged = vi.fn()
    renderCenter({ onChanged })
    const list = screen.getByLabelText('任务列表')
    await user.click(await within(list).findByRole('button', { name: /核对 README 存在/ }))
    const detail = screen.getByLabelText('任务详情')
    expect(within(detail).getByText(/file_exists/)).toBeInTheDocument()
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
  it('主导航：未启用设备能力时隐藏设备中心，点击回调，待审批与运行中如实标出', async () => {
    const user = userEvent.setup()
    const onNavigate = vi.fn()
    const { rerender } = render(
      <AppNav
        view="tasks"
        worldEnabled={false}
        open={false}
        onClose={() => undefined}
        onNavigate={onNavigate}
        running
        pendingApprovals={2}
      />,
    )
    // 8 项（设备中心没有启用，不显示）；不含抽屉关闭按钮
    const nav = screen.getByRole('navigation', { name: '主导航' })
    expect(within(nav).getAllByRole('button')).toHaveLength(8)
    expect(screen.queryByRole('button', { name: /设备中心/ })).not.toBeInTheDocument()
    expect(screen.getByRole('status', { name: '2 个待审批' })).toBeInTheDocument()
    expect(screen.getByRole('status', { name: '对话运行中' })).toBeInTheDocument()
    expect(screen.getByRole('button', { name: '任务中心' })).toHaveAttribute('aria-current', 'page')

    await user.click(screen.getByRole('button', { name: '能力中心' }))
    expect(onNavigate).toHaveBeenCalledWith('capability')

    rerender(
      <AppNav
        view="capability"
        worldEnabled
        open={false}
        onClose={() => undefined}
        onNavigate={onNavigate}
        running={false}
        pendingApprovals={0}
      />,
    )
    expect(screen.getByRole('button', { name: '设备中心' })).toBeInTheDocument()
    expect(screen.getByRole('button', { name: '能力中心' })).toHaveAttribute('aria-current', 'page')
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

  it('能力中心：技能清单、加载失败与 MCP 扩展状态来自后端，不伪造', async () => {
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
    render(<CapabilityPage />)
    expect(screen.getByRole('heading', { level: 2, name: '能力中心' })).toBeInTheDocument()
    expect(await screen.findByText(/处理 PDF 文档/)).toBeInTheDocument()
    expect(screen.getByText(/缺 frontmatter/)).toBeInTheDocument()
    expect(await screen.findByText('fs')).toBeInTheDocument()
    expect(screen.getByText('只读目录')).toBeInTheDocument()
    expect(screen.getByText(/外部工具总开关：已启用/)).toBeInTheDocument()
  })

  it('语音交互：状态如实展示，自动播报开关写入本地存储', async () => {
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
      render(<VoicePage />)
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

  it('系统设置整页：四个页签切换回调，外观面板按当前外观渲染', async () => {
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
        onWorkspaceSwitched={() => undefined}
      />,
    )
    expect(screen.getByRole('heading', { level: 2, name: '系统设置' })).toBeInTheDocument()
    expect(screen.getByRole('tab', { name: '外观' })).toHaveAttribute('aria-selected', 'true')
    expect(screen.getByRole('tabpanel')).toHaveAttribute('id', 'settings-pane-look')
    await user.click(screen.getByRole('tab', { name: '模型与额度' }))
    expect(onTab).toHaveBeenCalledWith('model')
    expect(screen.getAllByRole('tab')).toHaveLength(4)
  })
})
