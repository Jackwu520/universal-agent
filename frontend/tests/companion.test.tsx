import { render, screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { describe, expect, it, vi } from 'vitest'

import { PET_LINES } from '../src/avatar/fishBrain'
import { CompanionView, STATUS_TEXT } from '../src/features/companion/CompanionView'

function renderStage(over: Partial<Parameters<typeof CompanionView>[0]> = {}) {
  const props: Parameters<typeof CompanionView>[0] = {
    title: '周五巡检',
    mood: 'idle',
    active: false,
    onExit: vi.fn(),
    ...over,
  }
  return {
    ...render(<CompanionView {...props}>thread-slot</CompanionView>),
    props,
  }
}

describe('阿墨会话', () => {
  it('左侧立绘 + 右侧会话流：页眉显示状态与标题，消息区照常渲染', () => {
    const { container } = renderStage({ mood: 'streaming', active: true })
    expect(screen.getByRole('region', { name: '阿墨' })).toBeInTheDocument()
    expect(screen.getByText('正在回复')).toBeInTheDocument()
    expect(screen.getByText('周五巡检')).toBeInTheDocument()
    expect(screen.getByText('thread-slot')).toBeInTheDocument()
    expect(container.querySelector('.companion__voice')).not.toBeNull()
    expect(container.querySelector('.companion__sprite')).not.toBeNull()
  })

  it('点人物给一句摸头台词，摸头气泡短暂出现', async () => {
    const user = userEvent.setup()
    renderStage({ mood: 'done' })
    await user.click(screen.getByRole('button', { name: '摸摸阿墨' }))
    expect(PET_LINES.some((line) => screen.queryByText(line) !== null)).toBe(true)
  })

  it('点「完整对话」退出阿墨会话，回到同一会话的普通视图', async () => {
    const user = userEvent.setup()
    const { props } = renderStage()
    await user.click(screen.getByRole('button', { name: /完整对话/ }))
    expect(props.onExit).toHaveBeenCalledTimes(1)
  })

  it('各姿势给出对应状态标签', () => {
    const { rerender } = renderStage({ mood: 'error' })
    expect(screen.getByText('出了点问题')).toBeInTheDocument()
    rerender(
      <CompanionView title="周五巡检" mood="approval" active={false} onExit={vi.fn()}>
        thread-slot
      </CompanionView>,
    )
    expect(screen.getByText('等你批准')).toBeInTheDocument()
    expect(STATUS_TEXT.tool).toBe('正在调用工具')
  })
})
