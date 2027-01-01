import type { ComponentProps } from 'react'
import { fireEvent, render, screen, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import type { SessionMeta } from '../src/core/contracts/types'
import { TeamHome } from '../src/features/chat/TeamWorkspace'

const SESSIONS: SessionMeta[] = [
  {
    session_id: 'team-research',
    title: '研究协作',
    created: '2026-12-30T10:00:00Z',
    cwd: '/research',
    parent_session: null,
    format_version: 2,
    kind: 'group',
  },
  {
    session_id: 'team-dev',
    title: '开发协作',
    created: '2026-12-30T11:00:00Z',
    cwd: '/dev',
    parent_session: null,
    format_version: 2,
    kind: 'group',
  },
]

function renderHome() {
  const props = {
    agents: [],
    sessions: SESSIONS,
    onSelect: vi.fn(),
    onRemove: vi.fn(),
    onNew: vi.fn(),
    onManage: vi.fn(),
    onToggle: vi.fn(),
    onExpand: vi.fn(),
    monitoring: false,
  } satisfies ComponentProps<typeof TeamHome>
  return { props, ...render(<TeamHome {...props}/>) }
}

function openMenu(title = '研究协作', position = { clientX: 120, clientY: 140 }) {
  const row = screen.getByRole('button', { name: new RegExp(title) })
  fireEvent.contextMenu(row, position)
  return row
}

beforeEach(() => {
  vi.spyOn(window, 'confirm').mockReturnValue(false)
})

describe('TeamHome 最近协作右键菜单', () => {
  it('保留左键打开，右键只显示 Portal 菜单，菜单打开复用 onSelect', async () => {
    const user = userEvent.setup()
    const { props, container } = renderHome()
    const row = screen.getByRole('button', { name: /研究协作/ })
    await user.click(row)
    expect(props.onSelect).toHaveBeenCalledWith('team-research')
    props.onSelect.mockClear()

    const allowNativeMenu = fireEvent.contextMenu(row, { clientX: 120, clientY: 140 })
    expect(allowNativeMenu).toBe(false)
    const menu = screen.getByRole('menu', { name: '研究协作 协作操作' })
    expect(document.body).toContainElement(menu)
    expect(container).not.toContainElement(menu)
    expect(row).toHaveAttribute('aria-expanded', 'true')
    expect(props.onSelect).not.toHaveBeenCalled()
    expect(props.onRemove).not.toHaveBeenCalled()

    await user.click(within(menu).getByRole('menuitem', { name: '打开协作' }))
    expect(props.onSelect).toHaveBeenCalledTimes(1)
    expect(props.onSelect).toHaveBeenCalledWith('team-research')
    expect(props.onRemove).not.toHaveBeenCalled()
    expect(window.confirm).not.toHaveBeenCalled()
    expect(screen.queryByRole('menu')).not.toBeInTheDocument()
  })

  it('移除复用统一确认文案并说明 _trash 恢复，只回调 onRemove', async () => {
    const user = userEvent.setup()
    vi.mocked(window.confirm).mockReturnValue(true)
    const { props } = renderHome()
    openMenu()

    await user.click(screen.getByRole('menuitem', { name: '移除协作' }))
    expect(window.confirm).toHaveBeenCalledTimes(1)
    expect(window.confirm).toHaveBeenCalledWith(
      '删除会话「研究协作」？\n会话会移入 _trash 目录，可手动恢复。',
    )
    expect(props.onRemove).toHaveBeenCalledTimes(1)
    expect(props.onRemove).toHaveBeenCalledWith('team-research')
    expect(props.onSelect).not.toHaveBeenCalled()
    expect(screen.queryByRole('menu')).not.toBeInTheDocument()
  })

  it('取消确认不移除，也不打开协作', async () => {
    const user = userEvent.setup()
    const { props } = renderHome()
    openMenu()

    await user.click(screen.getByRole('menuitem', { name: '移除协作' }))
    expect(window.confirm).toHaveBeenCalledTimes(1)
    expect(props.onRemove).not.toHaveBeenCalled()
    expect(props.onSelect).not.toHaveBeenCalled()
    expect(screen.queryByRole('menu')).not.toBeInTheDocument()
  })

  it('菜单内 pointerdown 不误关闭，点击外部关闭且无业务回调', () => {
    const { props } = renderHome()
    openMenu()
    fireEvent.pointerDown(screen.getByRole('menuitem', { name: '移除协作' }))
    expect(screen.getByRole('menu')).toBeInTheDocument()

    fireEvent.pointerDown(screen.getByRole('heading', { name: '最近协作' }))
    expect(screen.queryByRole('menu')).not.toBeInTheDocument()
    expect(props.onSelect).not.toHaveBeenCalled()
    expect(props.onRemove).not.toHaveBeenCalled()
    expect(window.confirm).not.toHaveBeenCalled()
  })

  it('Escape 关闭菜单并将焦点还给原列表项', async () => {
    const user = userEvent.setup()
    const { props } = renderHome()
    const row = openMenu()
    expect(screen.getByRole('menuitem', { name: '打开协作' })).toHaveFocus()

    await user.keyboard('{Escape}')
    expect(screen.queryByRole('menu')).not.toBeInTheDocument()
    expect(row).toHaveFocus()
    expect(props.onSelect).not.toHaveBeenCalled()
    expect(props.onRemove).not.toHaveBeenCalled()
  })

  it('切换右键目标后只移除当前协作，不复用旧目标', async () => {
    const user = userEvent.setup()
    vi.mocked(window.confirm).mockReturnValue(true)
    const { props } = renderHome()
    openMenu()
    openMenu('开发协作')
    expect(screen.getAllByRole('menu')).toHaveLength(1)
    expect(screen.getByRole('menu', { name: '开发协作 协作操作' })).toBeInTheDocument()

    await user.click(screen.getByRole('menuitem', { name: '移除协作' }))
    expect(props.onRemove).toHaveBeenCalledTimes(1)
    expect(props.onRemove).toHaveBeenCalledWith('team-dev')
    expect(props.onSelect).not.toHaveBeenCalled()
  })

  it('按实际菜单尺寸收进视口右下角，并限制左上角坐标', () => {
    vi.stubGlobal('innerWidth', 320)
    vi.stubGlobal('innerHeight', 240)
    vi.spyOn(HTMLElement.prototype, 'getBoundingClientRect').mockReturnValue({
      x: 0, y: 0, width: 196, height: 96,
      top: 0, left: 0, right: 196, bottom: 96,
      toJSON: () => ({}),
    })
    renderHome()
    openMenu('研究协作', { clientX: 319, clientY: 239 })
    expect(screen.getByRole('menu')).toHaveStyle({ left: '116px', top: '136px' })

    openMenu('开发协作', { clientX: -20, clientY: -10 })
    expect(screen.getByRole('menu')).toHaveStyle({ left: '8px', top: '8px' })
  })

  it('列表项从父级移除后关闭菜单，恢复列表也不会重开旧菜单', () => {
    const { props, rerender } = renderHome()
    openMenu()
    rerender(<TeamHome {...props} sessions={SESSIONS.slice(1)}/>)
    expect(screen.queryByRole('menu')).not.toBeInTheDocument()

    rerender(<TeamHome {...props}/>)
    expect(screen.queryByRole('menu')).not.toBeInTheDocument()
    expect(props.onRemove).not.toHaveBeenCalled()
    expect(props.onSelect).not.toHaveBeenCalled()
  })

  it.each(['resize', 'scroll', 'blur'] as const)('%s 时关闭菜单而不执行操作', eventName => {
    const { props } = renderHome()
    openMenu()
    fireEvent(window, new Event(eventName))
    expect(screen.queryByRole('menu')).not.toBeInTheDocument()
    expect(props.onRemove).not.toHaveBeenCalled()
    expect(props.onSelect).not.toHaveBeenCalled()
  })
})
