import { render, screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { describe, expect, it, vi } from 'vitest'

import { PET_LINES } from '../src/avatar/fishBrain'
import { CompanionView } from '../src/features/companion/CompanionView'

function renderStage(over: Partial<Parameters<typeof CompanionView>[0]> = {}) {
  const props: Parameters<typeof CompanionView>[0] = {
    title: '周五巡检',
    mood: 'idle',
    reply: '',
    active: false,
    onExit: vi.fn(),
    ...over,
  }
  return { ...render(<CompanionView {...props}>composer-slot</CompanionView>), props }
}

describe('角色模式舞台', () => {
  it('有回复时气泡显示正文与当前姿势，流式中带声波和光标', () => {
    const { container } = renderStage({
      mood: 'streaming',
      reply: '目录看完了，下一步统计文件数。',
      active: true,
    })
    expect(screen.getByText('正在回复')).toBeInTheDocument()
    expect(screen.getByText('目录看完了，下一步统计文件数。')).toBeInTheDocument()
    expect(container.querySelector('.companion__voice')).not.toBeNull()
    expect(container.querySelector('.companion__caret')).not.toBeNull()
    expect(screen.getByText('composer-slot')).toBeInTheDocument()
  })

  it('空会话显示起手式，点击即透传 onPrompt', async () => {
    const user = userEvent.setup()
    const onPrompt = vi.fn()
    renderStage({ prompts: ['统计 Python 文件数', '总结 README'], onPrompt })
    expect(screen.getByText('待命中')).toBeInTheDocument()
    expect(screen.getByText('我在。直接说你想做什么，我来动手。')).toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: '总结 README' }))
    expect(onPrompt).toHaveBeenCalledWith('总结 README')
  })

  it('只有思考摘要时用弱化样式显示，不把摘要当成正文', () => {
    const { container } = renderStage({ mood: 'streaming', thinking: '先列一下目录…', active: true })
    const text = container.querySelector('.companion__text')
    expect(text?.classList.contains('is-thinking')).toBe(true)
    expect(screen.getByText('先列一下目录…')).toBeInTheDocument()
    // 没有正文就不应有流式光标
    expect(container.querySelector('.companion__caret')).toBeNull()
  })

  it('点人物给一句摸头台词；点完整对话退出角色模式', async () => {
    const user = userEvent.setup()
    const { props } = renderStage({ mood: 'done', reply: '好了。' })
    await user.click(screen.getByRole('button', { name: '摸摸阿墨' }))
    expect(PET_LINES.some((line) => screen.queryByText(line) !== null)).toBe(true)
    await user.click(screen.getByRole('button', { name: /完整对话/ }))
    expect(props.onExit).toHaveBeenCalledTimes(1)
  })

  it('空闲时已完成的回复按 Markdown 排版，流式中保持纯文本', () => {
    const { rerender } = renderStage({ mood: 'idle', reply: '## 结论\n\n- 第一项' })
    expect(screen.getByRole('heading', { name: '结论' })).toBeInTheDocument()
    expect(screen.getByText('第一项')).toBeInTheDocument()
    rerender(
      <CompanionView title="周五巡检" mood="streaming" reply="## 结论" active onExit={vi.fn()}>
        composer-slot
      </CompanionView>,
    )
    expect(screen.queryByRole('heading', { name: '结论' })).toBeNull()
    expect(screen.getByText('## 结论')).toBeInTheDocument()
  })

  it('出错与待批准给出对应状态标签', () => {
    const { rerender } = renderStage({ mood: 'error' })
    expect(screen.getByText('出了点问题')).toBeInTheDocument()
    expect(screen.getByText('这一步没走通。可以让我再试一次，或者换个说法。')).toBeInTheDocument()
    rerender(
      <CompanionView title="周五巡检" mood="approval" reply="" active onExit={vi.fn()}>
        composer-slot
      </CompanionView>,
    )
    expect(screen.getByText('等你批准')).toBeInTheDocument()
    expect(screen.getByText('有个操作需要你确认，同意后我就继续。')).toBeInTheDocument()
  })
})
