import { render, screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { describe, expect, it } from 'vitest'

import { Markdown } from '../src/shared/Markdown'
import { OPEN_FILE_EVENT } from '../src/shared/bus'

/** 收集 ua:open-file 派发的路径，返回卸载函数。 */
function captureOpenFile(): { paths: () => string[]; stop: () => void } {
  const paths: string[] = []
  const listener = (event: Event) => {
    paths.push((event as CustomEvent<string>).detail)
  }
  window.addEventListener(OPEN_FILE_EVENT, listener)
  return { paths: () => paths, stop: () => window.removeEventListener(OPEN_FILE_EVENT, listener) }
}

describe('Markdown 正文里的文件路径（点击 → 右侧文件抽屉）', () => {
  it('独立的中文文档路径显示为文件卡片，行内路径保持原位', async () => {
    const capture = captureOpenFile()
    render(<Markdown text={'`学习指南.html` `文档/学习指南.md`\n\n另见 `README.md`'} />)
    expect(document.querySelectorAll('.md__files .md__fileref')).toHaveLength(2)
    const md = screen.getByRole('button', { name: '预览文件 文档/学习指南.md' })
    expect(md).toHaveAttribute('data-format', 'MD')
    await userEvent.click(md)
    expect(capture.paths()).toEqual(['文档/学习指南.md'])
    capture.stop()
  })

  it('行内 code 是文件路径 → 渲染为按钮，点击派发 open-file', async () => {
    const capture = captureOpenFile()
    render(<Markdown text={'已写好 `two_sum.py` 并运行通过'} />)
    const button = screen.getByRole('button', { name: /two_sum\.py/ })
    await userEvent.click(button)
    expect(capture.paths()).toEqual(['two_sum.py'])
    capture.stop()
  })

  it('带子目录的路径整条派发，不截断文件名', async () => {
    const capture = captureOpenFile()
    render(<Markdown text={'补丁在 `src/universal_agent/fold.py`'} />)
    await userEvent.click(screen.getByRole('button', { name: /fold\.py/ }))
    expect(capture.paths()).toEqual(['src/universal_agent/fold.py'])
    capture.stop()
  })

  it('Windows 绝对路径可点，反斜杠归一化为正斜杠', async () => {
    const capture = captureOpenFile()
    render(<Markdown text={'文件落在 `E:\\proj\\two_sum.py`'} />)
    await userEvent.click(screen.getByRole('button', { name: /two_sum\.py/ }))
    expect(capture.paths()).toEqual(['E:/proj/two_sum.py'])
    capture.stop()
  })

  it('普通行内 code（数学、表达式、标识符）不渲染文件链接', () => {
    render(<Markdown text={'满足 `n ≤ 10⁹` 且 `need in seen`，方法 `twoSum(nums, target)`'} />)
    expect(document.querySelector('.md__fileref')).toBeNull()
  })

  it('URL 不是文件路径', () => {
    render(<Markdown text={'见 `https://example.com/run.py` 说明'} />)
    expect(document.querySelector('.md__fileref')).toBeNull()
  })

  it('未知扩展名不渲染文件链接', () => {
    render(<Markdown text={'产物是 `artifact.zyx`'} />)
    expect(document.querySelector('.md__fileref')).toBeNull()
  })

  it('代码块整体不受影响：即使内容长得像文件路径也不变链接', () => {
    render(<Markdown text={'```\ntwo_sum.py\n```'} />)
    // fenced 块自带「复制」按钮，只断言文件链接没出现。
    expect(document.querySelector('.md__fileref')).toBeNull()
    expect(screen.getByText(/two_sum\.py/)).toBeTruthy()
  })
})
