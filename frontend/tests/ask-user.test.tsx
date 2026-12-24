import { fireEvent, render, screen, within } from '@testing-library/react'
import { describe, expect, it, vi } from 'vitest'

import type { PendingQuestion } from '../src/core/contracts/types'
import { AskUserDialog } from '../src/features/chat/AskUserDialog'

function pending(overrides: Partial<PendingQuestion> = {}): PendingQuestion {
  return {
    session_id: 'sess_1',
    question_id: 'q_abc',
    questions: [
      {
        header: '语言',
        question: '你希望用哪种语言实现？',
        options: [
          { label: 'Python', description: '后端与脚本' },
          { label: 'TypeScript', description: '前端代码' },
        ],
      },
      {
        header: '范围',
        question: '需要覆盖哪些模块？',
        multi_select: true,
        options: [{ label: '后端' }, { label: '前端' }, { label: '部署' }],
      },
      {
        header: '备注',
        question: '还有什么补充要求？',
      },
    ],
    ...overrides,
  }
}

describe('AskUserDialog 结构化问答弹窗', () => {
  it('渲染问题、header 与选项说明，未答完时提交按钮禁用', () => {
    render(<AskUserDialog question={pending()} onSubmit={vi.fn()} onDismiss={vi.fn()} />)

    const dialog = screen.getByRole('dialog', { name: '需要你的回答' })
    expect(dialog).toBeTruthy()
    expect(within(dialog).getByText('共 3 个问题')).toBeTruthy()

    const first = screen.getByTestId('ask-question-0')
    expect(first.textContent).toContain('语言')
    expect(first.textContent).toContain('你希望用哪种语言实现？')
    expect(first.textContent).toContain('Python')
    expect(first.textContent).toContain('后端与脚本')

    const second = screen.getByTestId('ask-question-1')
    expect(second.textContent).toContain('（可多选）')

    const third = screen.getByTestId('ask-question-2')
    expect(within(third).getByLabelText('还有什么补充要求？').tagName).toBe('TEXTAREA')

    expect((screen.getByRole('button', { name: '提交' }) as HTMLButtonElement).disabled).toBe(
      true,
    )
  })

  it('单选题点选后切换选中态，多选题可累加与取消，自由文本 trim 后提交', () => {
    const onSubmit = vi.fn()
    render(<AskUserDialog question={pending()} onSubmit={onSubmit} onDismiss={vi.fn()} />)

    fireEvent.click(screen.getByRole('button', { name: /Python/ }))
    let option = screen.getByRole('button', { name: /Python/ })
    expect(option.getAttribute('aria-pressed')).toBe('true')
    expect(option.className).toContain('ask-option--selected')
    expect(screen.getByRole('button', { name: /TypeScript/ }).getAttribute('aria-pressed')).toBe(
      'false',
    )

    fireEvent.click(screen.getByRole('button', { name: /前端代码/ }))
    expect(screen.getByRole('button', { name: /Python/ }).getAttribute('aria-pressed')).toBe(
      'false',
    )
    expect(screen.getByRole('button', { name: /TypeScript/ }).getAttribute('aria-pressed')).toBe(
      'true',
    )

    const group = screen.getByRole('group', { name: '需要覆盖哪些模块？' })
    const backend = within(group).getByRole('button', { name: '后端' })
    const frontend = within(group).getByRole('button', { name: '前端' })
    const deploy = within(group).getByRole('button', { name: '部署' })
    fireEvent.click(frontend)
    fireEvent.click(backend)
    fireEvent.click(deploy)
    fireEvent.click(deploy)
    expect(frontend.getAttribute('aria-pressed')).toBe('true')
    expect(backend.getAttribute('aria-pressed')).toBe('true')
    expect(deploy.getAttribute('aria-pressed')).toBe('false')

    const submit = screen.getByRole('button', { name: '提交' }) as HTMLButtonElement
    expect(submit.disabled).toBe(true)
    fireEvent.change(screen.getByLabelText('还有什么补充要求？'), {
      target: { value: '  别改依赖  ' },
    })
    expect(submit.disabled).toBe(false)

    fireEvent.click(submit)
    expect(onSubmit).toHaveBeenCalledTimes(1)
    expect(onSubmit).toHaveBeenCalledWith(['TypeScript', '前端、后端', '别改依赖'])
  })

  it('纯自由文本与单选/多选组合：全部作答才启用提交；未提供 onDismiss 不渲染「稍后回答」', () => {
    const onSubmit = vi.fn()
    render(
      <AskUserDialog
        question={pending({
          questions: [
            { question: '目标目录？' },
            {
              question: '是否运行测试？',
              options: [{ label: '是' }, { label: '否' }],
            },
          ],
        })}
        onSubmit={onSubmit}
      />,
    )

    expect(screen.queryByRole('button', { name: '稍后回答' })).toBeNull()
    const submit = screen.getByRole('button', { name: '提交' }) as HTMLButtonElement
    expect(submit.disabled).toBe(true)

    fireEvent.change(screen.getByLabelText('目标目录？'), { target: { value: 'src/feature' } })
    expect(submit.disabled).toBe(true)
    fireEvent.click(screen.getByRole('button', { name: '是' }))
    expect(submit.disabled).toBe(false)
    // 单选再点另一项替换而非累加
    fireEvent.click(screen.getByRole('button', { name: '否' }))
    fireEvent.click(submit)
    expect(onSubmit).toHaveBeenCalledWith(['src/feature', '否'])
  })

  it('点「稍后回答」触发 onDismiss 而不提交', () => {
    const onSubmit = vi.fn()
    const onDismiss = vi.fn()
    render(<AskUserDialog question={pending()} onSubmit={onSubmit} onDismiss={onDismiss} />)
    fireEvent.click(screen.getByRole('button', { name: '稍后回答' }))
    expect(onDismiss).toHaveBeenCalledTimes(1)
    expect(onSubmit).not.toHaveBeenCalled()
  })
})
