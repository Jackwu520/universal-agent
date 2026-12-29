import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import type { AgentCard, AgentHubView } from '../src/core/contracts/types'

const apiMocks = vi.hoisted(() => ({
  agentHub: vi.fn(),
  scanAgentHub: vi.fn(),
  setAgentEnabled: vi.fn(),
  setAgentCommand: vi.fn(),
  addCustomAgent: vi.fn(),
  removeCustomAgent: vi.fn(),
  worktrees: vi.fn(),
}))

vi.mock('../src/core/api/client', () => ({
  api: apiMocks,
}))

import { AgentHubDialog } from '../src/features/agents/AgentHubDialog'
import { Sidebar } from '../src/features/chat/Sidebar'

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
}

const CODEX: AgentCard = {
  ...CLAUDE,
  id: 'codex',
  name: 'Codex',
  vendor: 'OpenAI',
  available: false,
  configured: false,
  enabled: false,
  version: null,
  executable: null,
}

const VIEW: AgentHubView = {
  items: [CLAUDE, CODEX],
  scanned_at: '2026-12-28T21:30:00+08:00',
  counts: { total: 2, available: 1, enabled: 1 },
}

describe('智能体发现（Agent Hub M0）', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    apiMocks.worktrees.mockResolvedValue({ items: [] })
    apiMocks.setAgentEnabled.mockResolvedValue({
      ...VIEW,
      items: [{ ...CLAUDE, enabled: false }, CODEX],
      counts: { total: 2, available: 1, enabled: 0 },
    })
  })

  it('智能体页展示探测结果、状态与启用操作', async () => {
    const onViewChange = vi.fn()
    render(<AgentHubDialog view={VIEW} onClose={vi.fn()} onViewChange={onViewChange} />)

    expect(screen.getByRole('dialog', { name: '智能体' })).toBeInTheDocument()
    expect(screen.getByText('Claude Code')).toBeInTheDocument()
    expect(screen.getByText('已就绪')).toBeInTheDocument()
    expect(screen.getByText('未安装')).toBeInTheDocument()

    fireEvent.click(screen.getByRole('button', { name: '已启用' }))
    await waitFor(() => expect(apiMocks.setAgentEnabled).toHaveBeenCalledWith('claude-code', false))
    expect(onViewChange).toHaveBeenCalledWith(
      expect.objectContaining({ counts: expect.objectContaining({ enabled: 0 }) }),
    )

    // 未安装的启用按钮禁用。
    const toggleButtons = screen.getAllByRole('button', { name: /启用|已启用/ })
    expect(toggleButtons[1]).toBeDisabled()
  })

  it('内置智能体可覆盖启动命令，留空保存则恢复自动探测', async () => {
    const onViewChange = vi.fn()
    const updated: AgentHubView = {
      ...VIEW,
      items: [
        CLAUDE,
        {
          ...CODEX,
          available: true,
          configured: true,
          version: '0.178.0',
          executable: 'C:/Tools/codex.exe',
          command: 'C:/Tools/codex.exe --profile work',
        },
      ],
      counts: { total: 2, available: 2, enabled: 1 },
    }
    apiMocks.setAgentCommand.mockResolvedValue(updated)
    const { rerender } = render(
      <AgentHubDialog view={VIEW} onClose={vi.fn()} onViewChange={onViewChange} />,
    )

    fireEvent.click(screen.getByRole('button', { name: '覆盖 Codex 的启动命令' }))
    const input = screen.getByLabelText('Codex 启动命令')
    expect(input).toHaveValue('')
    fireEvent.change(input, { target: { value: 'C:/Tools/codex.exe --profile work' } })
    fireEvent.click(screen.getByRole('button', { name: '保存' }))

    await waitFor(() =>
      expect(apiMocks.setAgentCommand).toHaveBeenCalledWith(
        'codex',
        'C:/Tools/codex.exe --profile work',
      ),
    )
    expect(onViewChange).toHaveBeenCalledWith(updated)

    // 已覆盖的卡片带标记，再次编辑时回填当前覆盖命令；留空保存即清除覆盖。
    rerender(<AgentHubDialog view={updated} onClose={vi.fn()} onViewChange={onViewChange} />)
    expect(screen.getByText('命令已覆盖')).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: '覆盖 Codex 的启动命令' }))
    const filled = screen.getByLabelText('Codex 启动命令')
    expect(filled).toHaveValue('C:/Tools/codex.exe --profile work')
    fireEvent.change(filled, { target: { value: '   ' } })
    apiMocks.setAgentCommand.mockResolvedValue(VIEW)
    fireEvent.click(screen.getByRole('button', { name: '保存' }))
    await waitFor(() => expect(apiMocks.setAgentCommand).toHaveBeenCalledWith('codex', null))
  })

  it('侧栏展示已启用智能体并可打开智能体页', () => {
    const onOpenAgents = vi.fn()
    render(
      <Sidebar
        sessions={[]}
        currentId={null}
        open
        onClose={vi.fn()}
        onSelect={vi.fn()}
        onCreate={vi.fn()}
        onRename={vi.fn()}
        onDelete={vi.fn()}
        agents={[CLAUDE]}
        onOpenAgents={onOpenAgents}
      />,
    )
    expect(screen.getByText('智能体')).toBeInTheDocument()
    expect(screen.getByText('Claude Code')).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: '发现更多' }))
    expect(onOpenAgents).toHaveBeenCalledTimes(1)
  })
})
