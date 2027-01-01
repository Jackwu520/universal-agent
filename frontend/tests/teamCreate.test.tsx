import { fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import type { AgentCard, ModelsView } from '../src/core/contracts/types'
import { NewSessionDialog, type NewSessionInput } from '../src/features/chat/NewSessionDialog'

const apiMocks = vi.hoisted(() => ({
  workspaces: vi.fn(),
  pickWorkspaceFolder: vi.fn(),
  addWorkspace: vi.fn(),
}))

vi.mock('../src/core/api/client', () => ({ api: apiMocks }))

const CODEX: AgentCard = {
  id: 'codex',
  name: 'Codex',
  vendor: 'OpenAI',
  description: '测试用外部成员',
  kind: 'builtin',
  capabilities: ['headless'],
  protocol: 'stream-json',
  available: true,
  configured: true,
  enabled: true,
  version: null,
  executable: '/fake/codex',
  chat_supported: true,
}

const CLAUDE: AgentCard = {
  ...CODEX,
  id: 'claude-code',
  name: 'Claude Code',
  vendor: 'Anthropic',
  executable: '/fake/claude',
}

const MODELS: ModelsView = {
  version: 1,
  default_id: 'profile-review',
  aux_id: null,
  models: [{
    id: 'profile-review',
    name: '评审模型',
    provider: 'openai',
    base_url: 'https://example.test/v1',
    model: 'review-model',
    api_key_masked: '',
    api_key_set: false,
    api_key_len: 0,
    session_header: '',
    usage_schema: '',
    timeout: 60,
    max_tokens: 8192,
    images: false,
    context_window: 128000,
    max_output_tokens: 8192,
    safety_margin_tokens: 1024,
    reasoning_effort: '',
    reasoning_in_output: null,
    temperature: null,
    is_default: true,
    is_aux: false,
  }],
}

beforeEach(() => {
  vi.clearAllMocks()
  apiMocks.workspaces.mockResolvedValue({
    current: '/repo',
    options: [
      { path: '/repo', name: 'repo', current: true, exists: true },
      { path: '/other', name: 'other', current: false, exists: true },
    ],
    hidden: [],
  })
  apiMocks.pickWorkspaceFolder.mockResolvedValue({ path: '/picked' })
  apiMocks.addWorkspace.mockResolvedValue({
    path: '/picked', name: 'picked', current: false, exists: true,
  })
})

describe('组建协作团队', () => {
  it('选中反馈、成员模型、主持、路由和常用团队回调保留完整创建参数', async () => {
    const user = userEvent.setup()
    const onCreate = vi.fn().mockResolvedValue(undefined)
    const onRemember = vi.fn()
    render(
      <NewSessionDialog
        initialKind="group"
        agents={[CODEX, CLAUDE]}
        models={MODELS}
        workspacePath="/repo"
        onClose={vi.fn()}
        onCreate={onCreate}
        onRemember={onRemember}
      />,
    )

    expect(screen.getByRole('heading', { name: '组建协作团队' })).toBeVisible()
    expect(screen.getByRole('region', { name: '团队信息' })).toBeVisible()
    expect(screen.getByRole('region', { name: '协作方式' })).toBeVisible()
    const codex = screen.getByRole('group', { name: 'Codex成员设置' })
    expect(codex).not.toHaveClass('is-selected')
    await user.click(within(codex).getByRole('checkbox', { name: 'Codex' }))
    expect(codex).toHaveClass('is-selected')
    expect(within(codex).getByRole('checkbox', { name: 'Codex' })).toBeChecked()
    expect(screen.getByRole('heading', { name: '参与者（2/8）' })).toBeVisible()

    await user.type(screen.getByLabelText('会话名称（可选）'), '  设计评审  ')
    await user.selectOptions(screen.getByLabelText('阿墨模型'), 'profile-review')
    expect(within(screen.getByLabelText('Codex 模型')).getByRole('option', { name: 'review-model' })).toBeInTheDocument()
    await user.selectOptions(screen.getByLabelText('Codex 模型'), '@custom')
    await user.type(screen.getByLabelText('Codex 模型 ID'), 'custom/model-1')
    await user.click(within(codex).getByRole('button', { name: '设为主持' }))
    expect(screen.getByLabelText('群聊主持')).toHaveValue('cli:codex')
    expect(within(codex).getByRole('button', { name: '主持人' })).toHaveAttribute('aria-pressed', 'true')
    await user.selectOptions(screen.getByLabelText('默认路由'), 'host')
    expect(screen.getByText('只发给主持人 Codex')).toBeVisible()
    fireEvent.change(screen.getByLabelText('轮次预算'), { target: { value: '12' } })
    await user.click(screen.getByRole('checkbox', { name: '保存为常用团队（同名覆盖，仅本机）' }))
    await user.click(screen.getByRole('button', { name: '创建群聊' }))

    const expected: NewSessionInput = {
      title: '设计评审',
      personal: false,
      workspaceRoot: '/repo',
      kind: 'group',
      modelId: 'profile-review',
      participants: [
        { agent_id: 'builtin:amo', name: '阿墨', role: 'member' },
        { agent_id: 'cli:codex', name: 'Codex', model: 'custom/model-1', role: 'host' },
      ],
      routing: 'host',
      turnBudget: 12,
    }
    await waitFor(() => expect(onRemember).toHaveBeenCalledWith(expected))
    expect(onCreate).toHaveBeenCalledExactlyOnceWith(expected)
    expect(onRemember).toHaveBeenCalledTimes(1)
    expect(screen.getByRole('button', { name: '创建中…' })).toBeDisabled()
  })

  it('无外部成员时保留发现入口、成员与轮次校验，以及创建失败后的重试', async () => {
    const user = userEvent.setup()
    const onOpenAgents = vi.fn()
    const onRefreshAgents = vi.fn().mockResolvedValue(undefined)
    const onCreate = vi.fn().mockRejectedValue(new Error('创建失败，请重试'))
    render(
      <NewSessionDialog
        initialKind="group"
        workspacePath="/repo"
        onClose={vi.fn()}
        onCreate={onCreate}
        onOpenAgents={onOpenAgents}
        onRefreshAgents={onRefreshAgents}
      />,
    )

    expect(screen.getByText(/没有探测到已启用的外部智能体/)).toBeVisible()
    await user.click(screen.getByRole('button', { name: '智能体面板…' }))
    expect(onOpenAgents).toHaveBeenCalledTimes(1)
    await user.click(screen.getByRole('button', { name: '重新探测' }))
    expect(onRefreshAgents).toHaveBeenCalledTimes(1)
    await user.click(screen.getByRole('checkbox', { name: '阿墨' }))
    expect(screen.getByRole('status')).toHaveTextContent('还没有选择成员')
    expect(screen.getByLabelText('群聊主持')).toBeDisabled()
    await user.click(screen.getByRole('button', { name: '创建群聊' }))
    expect(screen.getByRole('alert')).toHaveTextContent('至少选择一位参与者')
    expect(onCreate).not.toHaveBeenCalled()

    await user.click(screen.getByRole('checkbox', { name: '阿墨' }))
    fireEvent.change(screen.getByLabelText('轮次预算'), { target: { value: '0' } })
    await user.click(screen.getByRole('button', { name: '创建群聊' }))
    expect(screen.getByRole('alert')).toHaveTextContent('轮次预算需为 1–200 的整数')
    expect(onCreate).not.toHaveBeenCalled()
    fireEvent.change(screen.getByLabelText('轮次预算'), { target: { value: '24' } })
    await user.click(screen.getByRole('button', { name: '创建群聊' }))
    await waitFor(() => expect(screen.getByRole('alert')).toHaveTextContent('创建失败，请重试'))
    expect(onCreate).toHaveBeenCalledTimes(1)
    expect(screen.getByRole('button', { name: '创建群聊' })).toBeEnabled()
  })

  it('复用预设时保留模型与协作设置，过滤不可用成员并支持切换和选择工作区', async () => {
    const user = userEvent.setup()
    const onCreate = vi.fn().mockResolvedValue(undefined)
    render(
      <NewSessionDialog
        initialKind="group"
        agents={[CLAUDE]}
        workspacePath="/repo"
        preset={{
          title: '复用团队',
          participants: [
            { agent_id: 'cli:claude-code', model: 'claude-saved', role: 'host' },
            { agent_id: 'cli:offline', role: 'member' },
          ],
          routing: 'parallel',
          turnBudget: 16,
        }}
        onClose={vi.fn()}
        onCreate={onCreate}
      />,
    )

    expect(screen.getByRole('status')).toHaveTextContent('部分预设成员不可用')
    expect(screen.getByRole('checkbox', { name: '阿墨' })).not.toBeChecked()
    expect(screen.getByRole('checkbox', { name: 'Claude Code' })).toBeChecked()
    expect(screen.getByLabelText('Claude Code 模型')).toHaveValue('claude-saved')
    expect(screen.getByLabelText('群聊主持')).toHaveValue('cli:claude-code')
    expect(screen.getByLabelText('默认路由')).toHaveValue('parallel')
    expect(screen.getByLabelText('轮次预算')).toHaveValue(16)
    await screen.findByRole('option', { name: '/other' })
    await user.selectOptions(screen.getByLabelText('群聊工作区'), '/other')
    await user.click(screen.getByRole('button', { name: '选择文件夹…' }))
    await waitFor(() => expect(screen.getByLabelText('群聊工作区')).toHaveValue('/picked'))
    expect(apiMocks.pickWorkspaceFolder).toHaveBeenCalledWith('/other')
    expect(apiMocks.addWorkspace).toHaveBeenCalledWith('/picked')
    await user.click(screen.getByRole('button', { name: '创建群聊' }))

    expect(onCreate).toHaveBeenCalledExactlyOnceWith({
      title: '复用团队',
      personal: false,
      workspaceRoot: '/picked',
      kind: 'group',
      participants: [
        { agent_id: 'cli:claude-code', name: 'Claude Code', model: 'claude-saved', role: 'host' },
      ],
      routing: 'parallel',
      turnBudget: 16,
    })
  })

  it('普通会话默认界面不变，切回后保留名称且 Enter 仅提交个人会话参数', async () => {
    const user = userEvent.setup()
    const onCreate = vi.fn().mockResolvedValue(undefined)
    render(<NewSessionDialog agents={[CODEX]} onClose={vi.fn()} onCreate={onCreate} />)

    const dialog = screen.getByRole('dialog', { name: '新建会话' })
    expect(dialog).toHaveClass('newsession__box')
    expect(dialog).not.toHaveClass('team-create')
    expect(screen.getByRole('button', { name: '创建会话' })).toBeVisible()
    await user.click(screen.getByRole('button', { name: '多智能体群聊' }))
    expect(dialog).toHaveClass('team-create')
    await user.click(screen.getByRole('checkbox', { name: 'Codex' }))
    await user.selectOptions(screen.getByLabelText('默认路由'), 'parallel')
    fireEvent.change(screen.getByLabelText('轮次预算'), { target: { value: '8' } })
    await user.type(screen.getByLabelText('会话名称（可选）'), '普通会话沿用名称')
    await user.click(screen.getByRole('button', { name: '普通会话' }))

    expect(dialog).toHaveClass('newsession__box')
    expect(dialog).not.toHaveClass('team-create')
    expect(screen.queryByLabelText('群聊工作区')).not.toBeInTheDocument()
    expect(screen.queryByRole('region', { name: '协作方式' })).not.toBeInTheDocument()
    const name = screen.getByLabelText('会话名称（可选）')
    expect(name).toHaveValue('普通会话沿用名称')
    await user.type(name, '{enter}')
    expect(onCreate).toHaveBeenCalledExactlyOnceWith({ title: '普通会话沿用名称', personal: true })
  })
})
