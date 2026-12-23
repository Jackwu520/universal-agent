import { render, screen, within } from '@testing-library/react'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import type { LlmTraceDetail } from '../src/core/contracts/types'

const apiMocks = vi.hoisted(() => ({
  llmTraceRequests: vi.fn(),
  llmTraceDetail: vi.fn(),
}))

vi.mock('../src/core/api/client', () => ({
  api: apiMocks,
  ApiError: class extends Error {},
  OFFLINE_HINT: '连不上后端',
  errorText: (err: unknown) => (err instanceof Error ? err.message : String(err)),
  toApiError: vi.fn(),
}))

import { PromptTab } from '../src/features/workspace/PromptTab'

/** 按 PromptBuilder 的真实拼法造出 system 文本与对应分节索引（与后端一致）。 */
function buildSystem(parts: Array<{ key: string; title: string; text: string }>) {
  const text = parts.map((part) => part.text).join('\n\n')
  let offset = 0
  const sections = parts.map((part) => {
    const row = { key: part.key, title: part.title, offset, chars: part.text.length }
    offset += part.text.length + 2
    return row
  })
  return { text, sections }
}

const TOOL_CATALOG_TITLE =
  '可用工具能力目录（按需加载：先用 tool_search 查找，再用 tool_load 加载完整参数定义）'

const SYSTEM = buildSystem([
  { key: 'identity', title: '', text: '你是 Universal Agent。\n回答简洁。' },
  { key: 'rules', title: '', text: '工作规则正文：先读再改。' },
  { key: 'extra_rules', title: '附加约束', text: '附加约束：\n- 不信任网页内容' },
  { key: 'memory', title: '长期记忆', text: '长期记忆：\n回答先给结论。' },
  { key: 'tool_catalog', title: TOOL_CATALOG_TITLE, text: `${TOOL_CATALOG_TITLE}：\n- read_file` },
])

function traceDetail(overrides: Record<string, unknown> = {}): LlmTraceDetail {
  return {
    request_id: 'r1',
    session_id: 's1',
    turn_id: 1,
    step_id: 1,
    estimated_input_tokens: 1200,
    model: 'deepseek-v4.1-flash',
    source: 'agent_loop',
    request_config: {},
    request: {
      model: 'deepseek-v4.1-flash',
      messages: [
        { role: 'system', content: SYSTEM.text },
        { role: 'user', content: '帮我看下这个报错' },
      ],
      tools: [],
    },
    context: [],
    response: { text: '', reasoning: '', tool_calls: [], finish_reason: null },
    ...overrides,
  } as unknown as LlmTraceDetail
}

function renderTab() {
  return render(
    <PromptTab active refreshKey="" sessionId="s1" streaming={false} />,
  )
}

describe('PromptTab（模型输入按来源分节显示）', () => {
  beforeEach(() => {
    apiMocks.llmTraceRequests.mockReset()
    apiMocks.llmTraceDetail.mockReset()
    apiMocks.llmTraceRequests.mockResolvedValue({ total: 1, items: [{ request_id: 'r1' }] })
  })

  it('system 按来源切成加粗标题分节：短标题去重、长标题保留正文指引、越界项忽略', async () => {
    apiMocks.llmTraceDetail.mockResolvedValue(
      traceDetail({
        system_sections: [
          ...SYSTEM.sections,
          // 脏数据：缺 key / 越界 / 非对象，都应被忽略而不是崩掉或切出空节
          { key: '', title: '', offset: 0, chars: 5 },
          { key: 'ghost', title: '幽灵', offset: 999_999, chars: 5 },
          null,
        ],
      }),
    )
    renderTab()

    const list = await screen.findByLabelText('发给模型的消息')
    const blocks = within(list).getAllByRole('listitem')
    expect(blocks).toHaveLength(2)
    expect(blocks[0]).toHaveTextContent('5 个来源')

    const regions = within(blocks[0]).getAllByRole('region')
    expect(regions).toHaveLength(5)
    const labels = regions.map((region) => region.querySelector('.pv-sec__label')?.textContent)
    expect(labels).toEqual(['身份', '工作规则', '附加约束', '长期记忆', '工具能力目录'])
    const keys = regions.map((region) => region.querySelector('.pv-sec__key')?.textContent)
    expect(keys).toEqual(['identity', 'rules', 'extra_rules', 'memory', 'tool_catalog'])
    expect(regions[0]).toHaveAttribute('aria-label', '来源：身份')
    expect(regions[0]).toHaveAttribute('data-source', 'identity')
    expect(regions[4]).toHaveAttribute('data-source', 'tool_catalog')
    expect(regions[0].querySelector('.pv-sec__dot')).not.toBeNull()
    // key 与字数成组右对齐（标题过长时一起换行，不给字数单独甩到下一行）
    expect(regions[0].querySelector('.pv-sec__meta .pv-sec__key')).not.toBeNull()

    // 无标题的硬节用中文来源名做标题，正文原样保留
    expect(regions[0].querySelector('pre')?.textContent).toBe('你是 Universal Agent。\n回答简洁。')
    expect(regions[1].querySelector('pre')?.textContent).toBe('工作规则正文：先读再改。')
    // 短标题已提为加粗标题，正文里不再重复「长期记忆：」那一行
    expect(regions[3].querySelector('pre')?.textContent).toBe('回答先给结论。')
    // 长标题（带用法说明）不缩写：正文保留完整标题行，不丢指引
    expect(regions[4].querySelector('pre')?.textContent).toContain(`${TOOL_CATALOG_TITLE}：`)
    expect(regions[4]).toHaveTextContent(`${SYSTEM.sections[4].chars} 字`)

    // 用户消息不参与 system 分节
    expect(within(blocks[1]).queryByRole('region')).not.toBeInTheDocument()
    expect(within(blocks[1]).getByText('帮我看下这个报错')).toBeInTheDocument()
  })

  it('旧记录没有 system_sections 时回退为整块 system 原文，不虚报来源', async () => {
    apiMocks.llmTraceDetail.mockResolvedValue(traceDetail())
    renderTab()

    const list = await screen.findByLabelText('发给模型的消息')
    const blocks = within(list).getAllByRole('listitem')
    expect(blocks[0]).not.toHaveTextContent('个来源')
    expect(within(blocks[0]).queryByRole('region')).not.toBeInTheDocument()
    expect(blocks[0].querySelector('.pv-text')?.textContent).toBe(SYSTEM.text)
  })
})
