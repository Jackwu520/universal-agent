import { describe, expect, it } from 'vitest'

import { toolSummary } from '../src/shared/summary'

describe('toolSummary code_outline 摘要', () => {
  it('read：带分节与符号计数', () => {
    expect(
      toolSummary('code_outline', { path: 'app.py' }, { sections_count: 4, symbols_count: 12 }),
    ).toBe('查看大纲 app.py（分节 4 个，符号 12 个）')
  })

  it('read：缺字段时省略括号', () => {
    expect(toolSummary('code_outline', { path: 'app.py' }, null)).toBe('查看大纲 app.py')
  })

  it('maintain：显示插入的分节注释数', () => {
    expect(
      toolSummary('code_outline', { path: 'app.py', action: 'maintain' }, { inserted: 3 }),
    ).toBe('维护大纲 app.py（插入 3 处分节注释）')
  })

  it('maintain：缺 inserted 时省略括号', () => {
    expect(toolSummary('code_outline', { path: 'app.py', action: 'maintain' }, null)).toBe(
      '维护大纲 app.py',
    )
  })
})
