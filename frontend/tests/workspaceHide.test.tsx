import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import type { SessionMeta, WorkspaceOption } from '../src/core/contracts/types'
import { SessionWorkspaceDialog } from '../src/features/chat/SessionWorkspaceDialog'
import { Sidebar } from '../src/features/chat/Sidebar'

const mocks = vi.hoisted(() => ({
  workspaces: vi.fn(),
  hideWorkspace: vi.fn(),
  deleteWorkspace: vi.fn(),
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
  vi.spyOn(window, 'confirm').mockReturnValue(true)
  mocks.deleteWorkspace.mockResolvedValue({
    current: '/repo',
    options: [OPTS[0]],
    hidden: [],
  })
  mocks.restoreWorkspace.mockResolvedValue({
    current: '/repo',
    options: OPTS,
    hidden: [],
  })
})

describe('SessionWorkspaceDialog 工作区删除与旧隐藏项恢复', () => {
  it('右键候选行 → 完整路径确认 → 删除目录并清除选中', async () => {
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

    expect(screen.getByRole('menuitem', { name: '删除工作区' })).toBeInTheDocument()
    expect(screen.getByRole('menuitem', { name: '复制路径' })).toBeInTheDocument()
    expect(screen.getByText(/永久删除目录及全部文件/)).toBeInTheDocument()

    expect(mocks.deleteWorkspace).not.toHaveBeenCalled()
    await user.click(screen.getByRole('menuitem', { name: '删除工作区' }))
    expect(window.confirm).toHaveBeenCalledWith(expect.stringContaining('/extra'))
    expect(window.confirm).toHaveBeenCalledWith(expect.stringContaining('无法撤销'))
    await waitFor(() => expect(mocks.deleteWorkspace).toHaveBeenCalledWith('/extra'))
    await waitFor(() => expect(screen.queryByRole('radio', { name: /extra/ })).not.toBeInTheDocument())
    expect(mocks.hideWorkspace).not.toHaveBeenCalled()
    expect(screen.getByRole('radio', { name: /repo/ })).toHaveAttribute('aria-checked', 'false')
    expect(screen.queryByRole('button', { name: /恢复已隐藏/ })).not.toBeInTheDocument()
  })

  it('⋮ 按钮触发同一菜单，当前工作区不能删除，并支持恢复旧隐藏项', async () => {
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
    expect(screen.getByRole('menuitem', { name: '删除工作区' })).toBeDisabled()
    await user.keyboard('{Escape}')
    expect(screen.queryByRole('menu')).not.toBeInTheDocument()

    await user.click(screen.getByRole('button', { name: '恢复已隐藏 1 项' }))
    await waitFor(() => expect(mocks.restoreWorkspace).toHaveBeenCalledWith())
    expect(await screen.findByRole('radio', { name: /extra/ })).toBeInTheDocument()
  })

  it('取消删除确认不调用接口，也不改变选中目录', async () => {
    vi.mocked(window.confirm).mockReturnValue(false)
    const user = userEvent.setup()
    render(<SessionWorkspaceDialog currentPath={null} onClose={vi.fn()} onApply={vi.fn()} />)
    const row = await screen.findByRole('radio', { name: /extra/ })
    await user.click(row)
    fireEvent.contextMenu(row)
    await user.click(screen.getByRole('menuitem', { name: '删除工作区' }))
    expect(mocks.deleteWorkspace).not.toHaveBeenCalled()
    expect(row).toHaveAttribute('aria-checked', 'true')
    expect(screen.queryByRole('menu')).not.toBeInTheDocument()
  })

  it('删除失败保留目录和选中状态，并显示服务端错误', async () => {
    mocks.deleteWorkspace.mockRejectedValue(new Error('工作区仍被会话使用'))
    const user = userEvent.setup()
    render(<SessionWorkspaceDialog currentPath={null} onClose={vi.fn()} onApply={vi.fn()} />)
    const row = await screen.findByRole('radio', { name: /extra/ })
    await user.click(row)
    fireEvent.contextMenu(row)
    await user.click(screen.getByRole('menuitem', { name: '删除工作区' }))
    expect(await screen.findByRole('alert')).toHaveTextContent('工作区仍被会话使用')
    expect(row).toHaveAttribute('aria-checked', 'true')
    expect(screen.getByRole('button', { name: '关闭工作区选择' })).toBeEnabled()
  })

  it('删除期间锁定选择和关闭操作，成功后再解锁', async () => {
    let resolve!: (value: unknown) => void
    mocks.deleteWorkspace.mockReturnValue(new Promise((done) => { resolve = done }))
    const user = userEvent.setup()
    const onClose = vi.fn()
    render(<SessionWorkspaceDialog currentPath={null} onClose={onClose} onApply={vi.fn()} />)
    fireEvent.contextMenu(await screen.findByRole('radio', { name: /extra/ }))
    await user.click(screen.getByRole('menuitem', { name: '删除工作区' }))
    expect(screen.getByRole('button', { name: '关闭工作区选择' })).toBeDisabled()
    expect(screen.getByRole('radio', { name: /repo/ })).toBeDisabled()
    await user.keyboard('{Escape}')
    expect(onClose).not.toHaveBeenCalled()
    resolve({ current: '/repo', options: [OPTS[0]], hidden: [] })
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
