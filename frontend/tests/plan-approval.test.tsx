import { render, screen, within } from '@testing-library/react'
import { describe, expect, it, vi } from 'vitest'

import type { ApprovalRequest, JsonValue } from '../src/core/contracts/types'
import { ApprovalDialog } from '../src/features/chat/ApprovalDialog'

function planApproval(overrides: Partial<ApprovalRequest> = {}): ApprovalRequest {
  return {
    tool_call_id: 'call_plan',
    tool: 'submit_plan',
    danger: 'destructive',
    reason: 'risk R4 requires approval',
    arguments: {
      summary: '先读入现有实现，再补测试',
      steps: [
        { id: 's1', title: '读现有实现', depends_on: [] },
        { id: 's2', title: '补齐测试', depends_on: ['s1', 's1'] },
        { title: '无显式 id 的步骤' },
      ],
    },
    must_confirm: true,
    rememberable: false,
    rememberable_known: true,
    ...overrides,
  }
}

describe('submit_plan 执行计划审批卡', () => {
  it('展示 summary 与各步骤 id / title / 依赖，且 must_confirm 不提供「本会话全部允许」', () => {
    render(<ApprovalDialog request={planApproval()} queued={1} onDecide={vi.fn()} />)

    const card = screen.getByTestId('plan-approval')
    expect(card.getAttribute('role')).toBe('region')
    expect(card.getAttribute('aria-label')).toBe('执行计划')
    expect(screen.getByRole('region', { name: '执行计划' })).toBe(card)

    const list = within(card).getByText('执行计划（批准后退出规划模式并写入任务 DAG）')
    expect(list).toBeTruthy()
    expect(card.textContent).toContain('先读入现有实现，再补测试')

    const items = card.querySelectorAll('.approval-plan__step')
    expect(items.length).toBe(3)
    expect(items[0]?.textContent).toContain('s1')
    expect(items[0]?.textContent).toContain('读现有实现')
    expect(items[0]?.textContent).not.toContain('依赖：')
    expect(items[1]?.textContent).toContain('补齐测试')
    expect(items[1]?.textContent).toContain('依赖：')
    expect(items[1]?.querySelectorAll('.approval-plan__deps').length).toBe(1)
    // 未提供 id 的步骤按序号补 s{index+1}
    expect(items[2]?.querySelector('.approval-plan__id')?.textContent).toBe('s3')
    expect(items[2]?.textContent).toContain('无显式 id 的步骤')
    expect(card.textContent).toContain('批准前写/执行类工具仍被规划模式闸门拒绝')

    // 原「参数」JSON 区块原样保留
    expect(screen.getByText('参数')).toBeTruthy()
    expect(document.body.textContent).toContain('"summary": "先读入现有实现，再补测试"')

    // must_confirm=true 隐藏「本会话全部允许」，保留拒绝/允许
    expect(screen.queryByRole('button', { name: '本会话全部允许' })).toBeNull()
    expect(screen.getByRole('button', { name: '允许' })).toBeTruthy()
    expect(screen.getByRole('button', { name: '拒绝' })).toBeTruthy()
  })

  it('submit_plan 的 steps 结构异常或为空时不渲染执行计划区域（安全守卫）', () => {
    const cases: JsonValue[] = [
      'not-an-array',
      null,
      [],
      [null, 'x', 1, { title: '   ' }],
    ]
    for (const steps of cases) {
      const { unmount } = render(
        <ApprovalDialog
          request={planApproval({ arguments: { summary: '只有摘要', steps } })}
          queued={1}
          onDecide={vi.fn()}
        />,
      )
      expect(screen.queryByTestId('plan-approval')).toBeNull()
      expect(screen.queryByRole('region', { name: '执行计划' })).toBeNull()
      unmount()
    }
  })

  it('非 submit_plan 工具即使参数里带 steps 也不渲染执行计划区域', () => {
    render(
      <ApprovalDialog
        request={planApproval({
          tool: 'write_file',
          danger: 'write',
          arguments: {
            path: 'a.txt',
            steps: [{ id: 's1', title: '伪装成计划的写文件参数' }],
          },
          must_confirm: false,
          rememberable: true,
        })}
        queued={1}
        onDecide={vi.fn()}
      />,
    )
    expect(screen.queryByRole('region', { name: '执行计划' })).toBeNull()
    expect(screen.getByText('需要确认工具调用')).toBeTruthy()
    // 可记忆时仍渲染「本会话全部允许」（普通审批不回归）
    expect(screen.getByRole('button', { name: '本会话全部允许' })).toBeTruthy()
  })
})
