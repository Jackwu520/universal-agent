import { render } from '@testing-library/react'
import { describe, expect, it } from 'vitest'

import { Markdown, normalizeOrderedLists } from '../src/shared/Markdown'

describe('Markdown 有序列表紧贴段落时的排版兜底', () => {
  it('段落后面直接跟 4. 开头的列表：补空行后渲染成真正的列表', () => {
    const text = [
      '**仅见标题/摘要（未取到原文正文）**',
      '4. OSCHINA｜第一条',
      '5. OSCHINA｜第二条',
    ].join('\n')
    render(<Markdown text={text} />)

    const items = [...document.querySelectorAll('.md ol li')].map((li) => li.textContent)
    expect(items).toEqual(['OSCHINA｜第一条', 'OSCHINA｜第二条'])
    expect(document.querySelector('.md ol')?.getAttribute('start')).toBe('4')
    // 不再糊成一段正文
    const paragraph = document.querySelector('.md p')?.textContent ?? ''
    expect(paragraph).not.toContain('4. OSCHINA')
  })

  it('1. 开头与连续的列表项保持原样，不被拆成多个列表', () => {
    const text = ['**核心**', '1. 第一条', '2. 第二条', '3. 第三条'].join('\n')
    render(<Markdown text={text} />)

    expect(document.querySelectorAll('.md ol').length).toBe(1)
    expect(document.querySelectorAll('.md ol li').length).toBe(3)
  })

  it('代码块里的数字行不补空行、不变成列表', () => {
    const text = ['```text', '标题', '4. 这是代码内容', '```'].join('\n')
    render(<Markdown text={text} />)

    expect(document.querySelectorAll('.md ol li').length).toBe(0)
    expect(document.querySelector('.md pre')?.textContent).toContain('4. 这是代码内容')
  })

  it('normalizeOrderedLists 幂等：已补过空行的文本再处理不变', () => {
    const once = normalizeOrderedLists('说明\n4. 条目')
    expect(once).toBe('说明\n\n4. 条目')
    expect(normalizeOrderedLists(once)).toBe(once)
  })
})
