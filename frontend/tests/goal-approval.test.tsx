import { render, screen, within } from '@testing-library/react'
import { describe, expect, it, vi } from 'vitest'

import type { ApprovalRequest, JsonValue } from '../src/core/contracts/types'
import { ApprovalDialog } from '../src/features/chat/ApprovalDialog'

function goalApproval(overrides: Partial<ApprovalRequest> = {}): ApprovalRequest {
  return {
    tool_call_id: 'call_goal',
    tool: 'update_goal',
    danger: 'destructive',
    reason: 'risk R4 requires approval',
    arguments: {
      action: 'create',
      objective: '生成 result.txt 并让检查通过',
      acceptance: [
        { kind: 'command_exit_zero', path: '.', command: 'pytest -q', timeout_s: 90 },
      ],
    },
    must_confirm: true,
    rememberable: false,
    rememberable_known: true,
    ...overrides,
  }
}

describe('update_goal 验收命令审批卡', () => {
  it('展示待批准的命令 / 目录 / 超时，且 must_confirm 时不提供「本会话全部允许」', () => {
    render(<ApprovalDialog request={goalApproval()} queued={1} onDecide={vi.fn()} />)

    const card = screen.getByRole('region', { name: '验收命令' })
    expect(
      within(card).getByText(/验收命令（批准后系统将自动执行，退出码为 0 视为达成）/),
    ).toBeTruthy()
    expect(within(card).getByText('pytest -q')).toBeTruthy()
    expect(within(card).getByText('cwd . · 超时 90s')).toBeTruthy()
    expect(card.textContent).toContain('批准后核验器会在目标完成时自动执行上述命令')
    expect(card.textContent).toContain('仍受超时、工作区与沙箱约束')

    // 原「参数」JSON 区块原样保留
    expect(screen.getByText('参数')).toBeTruthy()
    expect(document.body.textContent).toContain('"objective": "生成 result.txt 并让检查通过"')

    // must_confirm=true 仍然隐藏「本会话全部允许」
    expect(screen.queryByRole('button', { name: '本会话全部允许' })).toBeNull()
    expect(screen.getByRole('button', { name: '允许' })).toBeTruthy()
    expect(screen.getByRole('button', { name: '拒绝' })).toBeTruthy()
  })

  it('未提供 timeout_s 时按默认 120s 展示，多条命令逐条列出', () => {
    render(
      <ApprovalDialog
        request={goalApproval({
          arguments: {
            action: 'create',
            objective: 'x',
            acceptance: [
              { kind: 'command_exit_zero', path: '.', command: 'echo first' },
              { kind: 'command_exit_zero', path: 'sub', command: 'echo second', timeout_s: 30 },
            ],
          },
        })}
        queued={1}
        onDecide={vi.fn()}
      />,
    )
    const card = screen.getByRole('region', { name: '验收命令' })
    expect(within(card).getByText('echo first')).toBeTruthy()
    expect(within(card).getByText('echo second')).toBeTruthy()
    expect(within(card).getByText('cwd . · 超时 120s')).toBeTruthy()
    expect(within(card).getByText('cwd sub · 超时 30s')).toBeTruthy()
  })

  it('普通 update_goal（无 acceptance）不渲染验收命令区域', () => {
    render(
      <ApprovalDialog
        request={goalApproval({
          arguments: { action: 'create', objective: 'x' },
          must_confirm: false,
          rememberable: true,
          rememberable_known: true,
        })}
        queued={1}
        onDecide={vi.fn()}
      />,
    )
    expect(screen.queryByRole('region', { name: '验收命令' })).toBeNull()
    expect(screen.getByText('需要确认工具调用')).toBeTruthy()
  })

  it('acceptance 结构异常或非 command_exit_zero 时不渲染验收命令区域（安全守卫）', () => {
    const cases: JsonValue[] = [
      'not-an-array',
      null,
      42,
      [{ kind: 'file_exists', path: 'result.txt' }],
      [{ kind: 'command_exit_zero', path: '.', command: '   ' }],
      [null, 'x', 3],
    ]
    for (const acceptance of cases) {
      const { unmount } = render(
        <ApprovalDialog
          request={goalApproval({
            arguments: { action: 'create', objective: 'x', acceptance },
          })}
          queued={1}
          onDecide={vi.fn()}
        />,
      )
      expect(screen.queryByRole('region', { name: '验收命令' })).toBeNull()
      unmount()
    }
  })

  it('非 update_goal 工具即使参数里带 acceptance 也不渲染验收命令区域', () => {
    render(
      <ApprovalDialog
        request={goalApproval({
          tool: 'shell',
          danger: 'exec',
          arguments: {
            command: 'ls',
            acceptance: [{ kind: 'command_exit_zero', path: '.', command: 'echo x' }],
          },
        })}
        queued={1}
        onDecide={vi.fn()}
      />,
    )
    expect(screen.queryByRole('region', { name: '验收命令' })).toBeNull()
  })
})
