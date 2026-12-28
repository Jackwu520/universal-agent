import { fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import type { AgentCard } from '../src/core/contracts/types'

const apiMocks = vi.hoisted(() => ({
  models: vi.fn(),
  skills: vi.fn(),
  settings: vi.fn(),
  usage: vi.fn(),
}))

vi.mock('../src/core/api/client', () => ({
  api: apiMocks,
}))

import { Composer } from '../src/features/chat/Composer'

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

const baseProps = {
  streaming: false,
  disabled: false,
  permission: 'ask' as const,
  fishMood: 'idle' as const,
  avatarId: 'amo' as const,
  avatarEnabled: false,
  onPermissionChange: () => undefined,
  onSend: () => undefined,
  onSteer: () => undefined,
  onStop: () => undefined,
  sessionId: 's1',
}

describe('Composer 外部智能体选择（Agent Hub M1）', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    apiMocks.models.mockRejectedValue(new Error('offline'))
    apiMocks.skills.mockResolvedValue([])
  })

  it('选择器列出内置阿墨与已适配的外部智能体，选中后回调并提示', async () => {
    const onAgentChange = vi.fn(async () => undefined)
    render(
      <Composer
        {...baseProps}
        agents={[CLAUDE]}
        agentId={null}
        onAgentChange={onAgentChange}
      />,
    )
    // 默认内置模式仍显示权限档位。
    expect(screen.getByRole('radiogroup', { name: '权限档位' })).toBeInTheDocument()

    fireEvent.click(screen.getByTitle('切换当前会话由谁回答（下一轮生效）'))
    const listbox = screen.getByRole('listbox', { name: '选择当前会话使用的智能体' })
    expect(within(listbox).getByText('阿墨（内置）')).toBeInTheDocument()
    expect(within(listbox).getByText('Claude Code')).toBeInTheDocument()

    fireEvent.click(within(listbox).getByText('Claude Code'))
    await waitFor(() => expect(onAgentChange).toHaveBeenCalledWith('claude-code'))
    expect(
      await screen.findByText('已切换到 Claude Code，下一轮生效'),
    ).toBeInTheDocument()
    expect(
      screen.queryByRole('listbox', { name: '选择当前会话使用的智能体' }),
    ).toBeNull()
  })

  it('绑定外部智能体后隐藏阿墨专属控件并给出凭据/权限提示', () => {
    render(
      <Composer
        {...baseProps}
        agents={[CLAUDE]}
        agentId="claude-code"
        onAgentChange={vi.fn()}
      />,
    )
    expect(screen.queryByRole('radiogroup', { name: '权限档位' })).toBeNull()
    expect(screen.getByLabelText('输入消息')).toHaveAttribute(
      'placeholder',
      expect.stringContaining('给 Claude Code 发消息'),
    )
    expect(screen.getByText(/凭据与权限由 Claude Code 自己管理/)).toBeInTheDocument()
    // 选择器按钮显示当前绑定的外部智能体并标注「外部」。
    expect(screen.getByText('外部')).toBeInTheDocument()
  })

  it('外部智能体运行中不提供插话，回车不触发 onSteer，停止按钮仍可用', async () => {
    const user = userEvent.setup()
    const onSteer = vi.fn()
    const onSend = vi.fn()
    const onStop = vi.fn()
    render(
      <Composer
        {...baseProps}
        streaming
        agents={[CLAUDE]}
        agentId="claude-code"
        onAgentChange={vi.fn()}
        onSteer={onSteer}
        onSend={onSend}
        onStop={onStop}
      />,
    )
    const input = screen.getByLabelText('输入消息')
    expect(screen.queryByRole('button', { name: '发送插话' })).toBeNull()
    expect(input).toHaveAttribute('placeholder', expect.stringContaining('Claude Code 运行中'))

    await user.type(input, '插一句{Enter}')
    expect(onSteer).not.toHaveBeenCalled()
    expect(onSend).not.toHaveBeenCalled()

    await user.click(screen.getByRole('button', { name: '停止生成' }))
    expect(onStop).toHaveBeenCalledTimes(1)
  })

  it('可从外部智能体切回内置阿墨（回调 null）', async () => {
    const onAgentChange = vi.fn(async () => undefined)
    render(
      <Composer
        {...baseProps}
        agents={[CLAUDE]}
        agentId="claude-code"
        onAgentChange={onAgentChange}
      />,
    )
    fireEvent.click(screen.getByTitle('切换当前会话由谁回答（下一轮生效）'))
    const listbox = screen.getByRole('listbox', { name: '选择当前会话使用的智能体' })
    fireEvent.click(within(listbox).getByText('阿墨（内置）'))
    await waitFor(() => expect(onAgentChange).toHaveBeenCalledWith(null))
    expect(await screen.findByText('已切换到 阿墨，下一轮生效')).toBeInTheDocument()
  })

  it('没有任何外部智能体时不显示选择器', () => {
    render(<Composer {...baseProps} agents={[]} agentId={null} onAgentChange={vi.fn()} />)
    expect(screen.queryByTitle('切换当前会话由谁回答（下一轮生效）')).toBeNull()
    expect(screen.queryByText('阿墨', { selector: '.composer__model-name' })).toBeNull()
  })
})
