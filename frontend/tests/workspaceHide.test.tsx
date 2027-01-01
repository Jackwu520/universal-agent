import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import type { SessionMeta, WorkspaceOption } from '../src/core/contracts/types'
import { SessionWorkspaceDialog } from '../src/features/chat/SessionWorkspaceDialog'
import { Sidebar } from '../src/features/chat/Sidebar'

const mocks = vi.hoisted(() => ({
  workspaces: vi.fn(),
  hideWorkspace: vi.fn(),
  restoreWorkspace: vi.fn(),
  worktrees: vi.fn(),
  addWorkspace: vi.fn(),
  pickWorkspaceFolder: vi.fn(),
  createWorkspace: vi.fn(),
}))

vi.mock('../src/core/api/client', () => ({
  api: mocks,
  ApiError: class ApiError extends Error {
    readonly status: number
    readonly code: string | null
    constructor(status: number, message: string, code: string | null = null) {
      super(message)
      this.status = status
      this.code = code
    }
  },
}))

const OPTS: WorkspaceOption[] = [
  { path: '/repo', name: 'repo', current: true, exists: true },
  { path: '/extra', name: 'extra', current: false, exists: true },
]

const META: SessionMeta = {
  session_id: 's1',
  title: '已归属会话',
  created: '2026-12-30T10:00:00Z',
  cwd: '/repo',
  parent_session: null,
  personal: false,
  format_version: 2,
}

beforeEach(() => {
  for (const mock of Object.values(mocks)) mock.mockReset()
  mocks.workspaces.mockResolvedValue({ current: '/repo', options: OPTS, hidden: [] })
  mocks.worktrees.mockResolvedValue({ items: [] })
  mocks.hideWorkspace.mockResolvedValue({
    current: '/repo',
    options: [OPTS[0]],
    hidden: [OPTS[1]],
  })
  mocks.restoreWorkspace.mockResolvedValue({
    current: '/repo',
    options: OPTS,
    hidden: [],
  })
})

describe('SessionWorkspaceDialog 候选隐藏与恢复', () => {
  it('右键候选行 → 二次确认 → 调用 hideWorkspace 并清除选中', async () => {
    const user = userEvent.setup()
    render(
      <SessionWorkspaceDialog
        currentPath={null}
        onClose={() => undefined}
        onApply={vi.fn().mockResolvedValue(undefined)}
      />,
    )
    const row = await screen.findByRole('radio', { name: /extra/ })
    await user.click(row)
    fireEvent.contextMenu(row, { clientX: 120, clientY: 140 })

    expect(screen.getByRole('menuitem', { name: '移除登记（不删磁盘）' })).toBeInTheDocument()
    expect(screen.getByRole('menuitem', { name: '复制路径' })).toBeInTheDocument()
    expect(screen.getByText(/只从列表隐藏，不删磁盘文件/)).toBeInTheDocument()

    await user.click(screen.getByRole('menuitem', { name: '移除登记（不删磁盘）' }))
    expect(screen.getByRole('menuitem', { name: '确认从列表隐藏？' })).toBeInTheDocument()
    expect(mocks.hideWorkspace).not.toHaveBeenCalled()

    await user.click(screen.getByRole('menuitem', { name: '确认从列表隐藏？' }))
    await waitFor(() => expect(mocks.hideWorkspace).toHaveBeenCalledWith('/extra'))
    expect(screen.queryByRole('radio', { name: /extra/ })).not.toBeInTheDocument()
    expect(screen.getByRole('radio', { name: /repo/ })).toHaveAttribute('aria-checked', 'false')
    expect(screen.getByRole('button', { name: '恢复已隐藏 1 项' })).toBeInTheDocument()
  })

  it('悬停 ⋮ 按钮触发同一菜单，并支持恢复全部隐藏项', async () => {
    const user = userEvent.setup()
    mocks.workspaces.mockResolvedValue({
      current: '/repo',
      options: [OPTS[0]],
      hidden: [OPTS[1]],
    })
    render(
      <SessionWorkspaceDialog
        currentPath={null}
        onClose={() => undefined}
        onApply={vi.fn().mockResolvedValue(undefined)}
      />,
    )
    await user.click(await screen.findByRole('button', { name: '更多操作 repo' }))
    expect(screen.getByRole('menuitem', { name: '移除登记（不删磁盘）' })).toBeInTheDocument()
    expect(screen.getByRole('menuitem', { name: '移除登记（不删磁盘）' })).toBeDisabled()
    expect(screen.getByText(/当前执行根不可隐藏/)).toBeInTheDocument()
    await user.keyboard('{Escape}')
    expect(screen.queryByRole('menu')).not.toBeInTheDocument()

    await user.click(screen.getByRole('button', { name: '恢复已隐藏 1 项' }))
    await waitFor(() => expect(mocks.restoreWorkspace).toHaveBeenCalledWith())
    expect(await screen.findByRole('radio', { name: /extra/ })).toBeInTheDocument()
  })

  it('当前执行根不可隐藏，且提示只隐藏登记不删磁盘', async () => {
    const user = userEvent.setup()
    render(
      <SessionWorkspaceDialog
        currentPath="/repo"
        onClose={vi.fn()}
        onApply={vi.fn().mockResolvedValue(undefined)}
      />,
    )
    const row = await screen.findByRole('radio', { name: /repo/ })
    fireEvent.contextMenu(row, { clientX: 60, clientY: 80 })
    expect(screen.getByRole('menuitem', { name: '移除登记（不删磁盘）' })).toBeDisabled()
    expect(screen.getByText(/当前执行根不可隐藏/)).toBeInTheDocument()
    expect(screen.queryByRole('menuitem', { name: '确认从列表隐藏？' })).not.toBeInTheDocument()
    expect(mocks.hideWorkspace).not.toHaveBeenCalled()
  })

  it('恢复全部隐藏项失败时显示错误并保留现有候选与重试入口', async () => {
    const user = userEvent.setup()
    mocks.workspaces.mockResolvedValue({
      current: '/repo',
      options: [OPTS[0]],
      hidden: [OPTS[1]],
    })
    mocks.restoreWorkspace.mockRejectedValue(new Error('恢复隐藏登记失败'))
    render(<SessionWorkspaceDialog currentPath={null} onClose={vi.fn()} onApply={vi.fn()} />)
    await user.click(await screen.findByRole('button', { name: '恢复已隐藏 1 项' }))
    expect(await screen.findByRole('alert')).toHaveTextContent('恢复隐藏登记失败')
    expect(screen.getByRole('radio', { name: /repo/ })).toBeInTheDocument()
    expect(screen.getByRole('button', { name: '恢复已隐藏 1 项' })).toBeEnabled()
    expect(mocks.hideWorkspace).not.toHaveBeenCalled()
  })

  it('未完成二次确认不调用 hideWorkspace，也不改变选中目录', async () => {
    const user = userEvent.setup()
    render(<SessionWorkspaceDialog currentPath={null} onClose={vi.fn()} onApply={vi.fn()} />)
    const row = await screen.findByRole('radio', { name: /extra/ })
    await user.click(row)
    fireEvent.contextMenu(row)
    await user.click(screen.getByRole('menuitem', { name: '移除登记（不删磁盘）' }))
    expect(screen.getByRole('menuitem', { name: '确认从列表隐藏？' })).toBeInTheDocument()
    expect(mocks.hideWorkspace).not.toHaveBeenCalled()
    await user.keyboard('{Escape}')
    expect(screen.queryByRole('menu')).not.toBeInTheDocument()
    expect(row).toHaveAttribute('aria-checked', 'true')
  })

  it('隐藏失败保留目录和选中状态，并显示服务端错误', async () => {
    mocks.hideWorkspace.mockRejectedValue(new Error('隐藏登记失败'))
    const user = userEvent.setup()
    render(<SessionWorkspaceDialog currentPath={null} onClose={vi.fn()} onApply={vi.fn()} />)
    const row = await screen.findByRole('radio', { name: /extra/ })
    await user.click(row)
    fireEvent.contextMenu(row)
    await user.click(screen.getByRole('menuitem', { name: '移除登记（不删磁盘）' }))
    await user.click(screen.getByRole('menuitem', { name: '确认从列表隐藏？' }))
    expect(await screen.findByRole('alert')).toHaveTextContent('隐藏登记失败')
    expect(row).toHaveAttribute('aria-checked', 'true')
    expect(screen.getByRole('button', { name: '关闭工作区选择' })).toBeEnabled()
  })

  it('隐藏期间锁定选择和关闭操作，成功后再解锁', async () => {
    let resolve!: (value: unknown) => void
    mocks.hideWorkspace.mockReturnValue(new Promise((done) => { resolve = done }))
    const user = userEvent.setup()
    const onClose = vi.fn()
    render(<SessionWorkspaceDialog currentPath={null} onClose={onClose} onApply={vi.fn()} />)
    fireEvent.contextMenu(await screen.findByRole('radio', { name: /extra/ }))
    await user.click(screen.getByRole('menuitem', { name: '移除登记（不删磁盘）' }))
    await user.click(screen.getByRole('menuitem', { name: '确认从列表隐藏？' }))
    expect(screen.getByRole('button', { name: '关闭工作区选择' })).toBeDisabled()
    expect(screen.getByRole('radio', { name: /repo/ })).toBeDisabled()
    await user.keyboard('{Escape}')
    expect(onClose).not.toHaveBeenCalled()
    resolve({ current: '/repo', options: [OPTS[0]], hidden: [OPTS[1]] })
    await waitFor(() => expect(screen.getByRole('button', { name: '关闭工作区选择' })).toBeEnabled())
  })
})

describe('Sidebar 会话移出工作区归属', () => {
  const renderSidebar = (onDetachSession = vi.fn(), onViewFiles = vi.fn()) => {
    render(
      <Sidebar
        sessions={[
          META,
          { ...META, session_id: 's2', title: '个人会话项', personal: true, cwd: null },
        ]}
        currentId="s1"
        open
        onClose={() => undefined}
        onSelect={() => undefined}
        onCreate={() => undefined}
        onRename={() => undefined}
        onDelete={() => undefined}
        onViewFiles={onViewFiles}
        onDetachSession={onDetachSession}
      />,
    )
    return { onDetachSession, onViewFiles }
  }

  it('已归属会话右键显示「移出工作区归属」，个人会话与分组菜单保持原样', async () => {
    const user = userEvent.setup()
    const { onDetachSession, onViewFiles } = renderSidebar()
    const personal = screen.getByText('个人会话')
    expect(personal).toBeInTheDocument()

    fireEvent.contextMenu(screen.getByText('已归属会话'), { clientX: 60, clientY: 80 })
    const detach = await screen.findByRole('menuitem', { name: '移出工作区归属' })
    await user.click(detach)
    expect(onDetachSession).toHaveBeenCalledWith('s1')

    fireEvent.contextMenu(screen.getByText('repo'), {
      clientX: 60,
      clientY: 40,
    })
    await user.click(await screen.findByRole('menuitem', { name: '查看文件' }))
    expect(onViewFiles).toHaveBeenCalledWith('/repo')
  })


  it('群聊会话右键不提供「移出工作区归属」（群聊必须保留项目工作区）', () => {
    const onDetachSession = vi.fn()
    render(
      <Sidebar
        sessions={[{ ...META, session_id: 'g1', title: '测试群', kind: 'group' }]}
        currentId="g1"
        teamMode
        open
        onClose={() => undefined}
        onSelect={() => undefined}
        onCreate={() => undefined}
        onRename={() => undefined}
        onDelete={() => undefined}
        onDetachSession={onDetachSession}
      />,
    )
    fireEvent.contextMenu(screen.getByText('测试群'), { clientX: 60, clientY: 80 })
    expect(screen.queryByRole('menuitem', { name: '移出工作区归属' })).not.toBeInTheDocument()
  })
})

function dragTransfer() {
  const store: Record<string, string> = {}
  return {
    effectAllowed: '',
    dropEffect: '',
    setData(type: string, value: string) {
      store[type] = value
    },
    getData(type: string) {
      return store[type] ?? ''
    },
  }
}

describe('Sidebar 拖拽会话到其他工作区', () => {
  const OTHER: SessionMeta = {
    ...META,
    session_id: 's2',
    title: '另一个项目会话',
    cwd: '/other',
  }
  const PERSONAL: SessionMeta = {
    ...META,
    session_id: 's3',
    title: '个人会话项',
    cwd: null,
    personal: true,
  }

  const renderSidebar = (sessions: SessionMeta[], onMoveSession = vi.fn(), onDetachSession = vi.fn()) => {
    render(
      <Sidebar
        sessions={sessions}
        currentId="s1"
        open
        onClose={() => undefined}
        onSelect={() => undefined}
        onCreate={() => undefined}
        onRename={() => undefined}
        onDelete={() => undefined}
        onDetachSession={onDetachSession}
        onMoveSession={onMoveSession}
      />,
    )
    return { onMoveSession, onDetachSession }
  }

  it('拖到另一个工作区分组 → 调用 onMoveSession；拖回原分组不触发', () => {
    const { onMoveSession } = renderSidebar([META, OTHER])
    const transfer = dragTransfer()
    fireEvent.dragStart(screen.getByText('已归属会话'), { dataTransfer: transfer })

    const otherHead = screen.getByTitle('项目：other')
    fireEvent.dragOver(otherHead, { dataTransfer: transfer })
    expect(otherHead.parentElement?.className).toContain('is-drop-target')
    fireEvent.drop(otherHead, { dataTransfer: transfer })
    expect(onMoveSession).toHaveBeenCalledWith('s1', '/other')
    expect(onMoveSession).toHaveBeenCalledTimes(1)

    onMoveSession.mockClear()
    fireEvent.dragStart(screen.getByText('已归属会话'), { dataTransfer: transfer })
    const ownHead = screen.getByTitle('项目：repo')
    fireEvent.dragOver(ownHead, { dataTransfer: transfer })
    expect(ownHead.parentElement?.className).not.toContain('is-drop-target')
    fireEvent.drop(ownHead, { dataTransfer: transfer })
    expect(onMoveSession).not.toHaveBeenCalled()
  })

  it('拖到「个人会话」分组 → 走移出工作区归属；群聊不可拖出', () => {
    const GROUP: SessionMeta = { ...META, session_id: 'g1', title: '测试群', kind: 'group' }
    const { onDetachSession } = renderSidebar([META, GROUP, PERSONAL])
    const transfer = dragTransfer()
    fireEvent.dragStart(screen.getByText('已归属会话'), { dataTransfer: transfer })
    const personalGroup = screen.getByTitle('个人会话')
    fireEvent.dragOver(personalGroup, { dataTransfer: transfer })
    fireEvent.drop(personalGroup, { dataTransfer: transfer })
    expect(onDetachSession).toHaveBeenCalledWith('s1')

    onDetachSession.mockClear()
    fireEvent.dragStart(screen.getByText('测试群'), { dataTransfer: transfer })
    fireEvent.dragOver(personalGroup, { dataTransfer: transfer })
    fireEvent.drop(personalGroup, { dataTransfer: transfer })
    expect(onDetachSession).not.toHaveBeenCalled()
  })

  it('拖动时补出没有会话的其他工作区作为投放目标', async () => {
    const { onMoveSession } = renderSidebar([META])
    const transfer = dragTransfer()
    fireEvent.dragStart(screen.getByText('已归属会话'), { dataTransfer: transfer })
    const zone = await screen.findByLabelText('拖到其他工作区')
    expect(zone.textContent).toContain('extra')
    const target = document.querySelector('[data-workspace-drop="/extra"]') as HTMLElement
    fireEvent.dragOver(target, { dataTransfer: transfer })
    fireEvent.drop(target, { dataTransfer: transfer })
    expect(onMoveSession).toHaveBeenCalledWith('s1', '/extra')
  })
})

describe('工作区列表读取与恢复', () => {
  it('读取失败不是空列表，可重试并保留手动路径入口', async () => {
    const user = userEvent.setup()
    mocks.workspaces.mockRejectedValueOnce(new Error('workspace list unavailable'))
    render(<SessionWorkspaceDialog currentPath={null} onClose={vi.fn()} onApply={vi.fn()} />)
    expect(await screen.findByRole('alert')).toHaveTextContent('workspace list unavailable')
    expect(screen.queryByText(/还没有登记的工作区/)).not.toBeInTheDocument()
    expect(screen.getByLabelText('手动输入工作区路径')).toBeEnabled()
    let resolve!: (view: unknown) => void
    mocks.workspaces.mockImplementationOnce(() => new Promise(done => { resolve = done }))
    await user.click(screen.getByRole('button', { name: '重试读取工作区' }))
    expect(screen.getByRole('button', { name: '正在重试读取工作区' })).toBeDisabled()
    resolve({ current: '/repo', options: OPTS, hidden: [] })
    expect(await screen.findByRole('radio', { name: /extra/ })).toBeInTheDocument()
    expect(screen.queryByText('workspace list unavailable')).not.toBeInTheDocument()
    expect(mocks.workspaces).toHaveBeenCalledTimes(2)
  })

  it('重新读取失败保留上次列表，而不是丢失已登记工作区', async () => {
    const { rerender } = render(
      <SessionWorkspaceDialog currentPath={null} onClose={vi.fn()} onApply={vi.fn()} />,
    )
    expect(await screen.findByRole('radio', { name: /extra/ })).toBeInTheDocument()
    mocks.workspaces.mockRejectedValueOnce(new Error('temporary reload failure'))
    rerender(<SessionWorkspaceDialog currentPath="/extra" onClose={vi.fn()} onApply={vi.fn()} />)
    expect(await screen.findByRole('alert')).toHaveTextContent('temporary reload failure')
    expect(screen.getByRole('radio', { name: /repo/ })).toBeInTheDocument()
    expect(screen.getByRole('radio', { name: /extra/ })).toBeInTheDocument()
    expect(screen.queryByText(/还没有登记的工作区/)).not.toBeInTheDocument()
  })

  it('旧读取失败不能覆盖新路径已成功加载的列表', async () => {
    let reject!: (error: Error) => void
    mocks.workspaces.mockImplementationOnce(() => new Promise((_resolve, fail) => { reject = fail }))
    const { rerender } = render(
      <SessionWorkspaceDialog currentPath={null} onClose={vi.fn()} onApply={vi.fn()} />,
    )
    await waitFor(() => expect(mocks.workspaces).toHaveBeenCalledTimes(1))
    rerender(<SessionWorkspaceDialog currentPath="/repo" onClose={vi.fn()} onApply={vi.fn()} />)
    expect(await screen.findByRole('radio', { name: /extra/ })).toBeInTheDocument()
    reject(new Error('stale list failure'))
    await waitFor(() => expect(mocks.workspaces).toHaveBeenCalledTimes(2))
    expect(screen.queryByText('stale list failure')).not.toBeInTheDocument()
    expect(screen.getByRole('radio', { name: /extra/ })).toBeInTheDocument()
    expect(screen.queryByRole('alert')).not.toBeInTheDocument()
  })
})
