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
import { Sidebar } from '../src/features/chat/Sidebar'
import { SettingsDialog } from '../src/features/settings/SettingsDialog'
import { TaskCenter } from '../src/features/tasks/TaskCenter'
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
  it('渲染历史会话、搜索过滤、任务中心导航与设置入口', async () => {
    const user = userEvent.setup()
    const onOpenTasks = vi.fn()
    const onOpenSettings = vi.fn()
    const onSelect = vi.fn()
    render(
      <Sidebar
        sessions={[meta('s1', '前端联调'), meta('s2', '后端重构')]}
        currentId="s1"
        view="chat"
        open={false}
        onClose={() => undefined}
        onSelect={onSelect}
        onCreate={() => undefined}
        onRename={() => undefined}
        onDelete={() => undefined}
        onOpenTasks={onOpenTasks}
        onWorkspaceSwitched={() => undefined}
        onOpenSettings={onOpenSettings}
      />,
    )
    expect(screen.getByText('历史会话')).toBeInTheDocument()
    expect(screen.getByText('前端联调')).toBeInTheDocument()
    expect(screen.getByText('后端重构')).toBeInTheDocument()

    await user.click(screen.getByRole('button', { name: /任务中心/ }))
    expect(onOpenTasks).toHaveBeenCalledTimes(1)

    await user.type(screen.getByLabelText('搜索会话'), '后端')
    expect(screen.queryByText('前端联调')).not.toBeInTheDocument()
    expect(screen.getByText('后端重构')).toBeInTheDocument()

    await user.click(screen.getByRole('button', { name: '设置' }))
    expect(onOpenSettings).toHaveBeenCalledTimes(1)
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

  it('四个标签：当前任务 / 执行活动 / 任务产物 / 运行信息', async () => {
    const user = userEvent.setup()
    const onOpenFile = vi.fn()
    const onStop = vi.fn()
    renderPanel({ onOpenFile, onStop })

    expect(screen.getByLabelText('检视面板')).toBeInTheDocument()
    const tabs = screen.getAllByRole('tab')
    expect(tabs.map((tab) => tab.textContent)).toEqual([
      '当前任务',
      '执行活动',
      '任务产物',
      '运行信息',
    ])

    // 当前任务
    expect(screen.getByText('整理前端联调清单')).toBeInTheDocument()
    expect(screen.getByText(/第 1\/2 轮/)).toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: '停止' }))
    expect(onStop).toHaveBeenCalledTimes(1)

    // 执行活动
    await user.click(screen.getByRole('tab', { name: /执行活动/ }))
    expect(screen.getByText('write_file')).toBeInTheDocument()
    expect(screen.getByText('read_file')).toBeInTheDocument()
    expect(screen.getByText('执行中…')).toBeInTheDocument()

    // 任务产物：只列写入类工具
    await user.click(screen.getByRole('tab', { name: /任务产物/ }))
    const artifact = screen.getByRole('button', { name: /docs\/清单\.md/ })
    expect(screen.queryByText('README.md')).not.toBeInTheDocument()
    await user.click(artifact)
    expect(onOpenFile).toHaveBeenCalledWith('docs/清单.md')
    await user.click(screen.getByRole('button', { name: /浏览工作区目录/ }))
    expect(onOpenFile).toHaveBeenLastCalledWith('.')

    // 运行信息
    await user.click(screen.getByRole('tab', { name: /运行信息/ }))
    expect(screen.getByText('opencode-go · deepseek-v4.1-flash')).toBeInTheDocument()
    expect(screen.getByText('/repo')).toBeInTheDocument()
    expect(screen.getByText('通知 已连接')).toBeInTheDocument()
    expect(screen.getByText('对话流运行中')).toBeInTheDocument()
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
    expect(onAppearance).toHaveBeenLastCalledWith({ ...DEFAULT_APPEARANCE, avatarEnabled: false })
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
