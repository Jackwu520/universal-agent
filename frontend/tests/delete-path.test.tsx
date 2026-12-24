import { render, screen, within } from '@testing-library/react'
import { describe, expect, it, vi } from 'vitest'

import type { ApprovalRequest } from '../src/core/contracts/types'
import { ApprovalDialog } from '../src/features/chat/ApprovalDialog'
import { toolSummary } from '../src/shared/summary'

function deleteApproval(overrides: Partial<ApprovalRequest> = {}): ApprovalRequest {
  return {
    tool_call_id: 'call_delete',
    tool: 'delete_path',
    danger: 'destructive',
    reason: 'risk R4 requires approval',
    arguments: { paths: ['a.txt', 'sub'] },
    must_confirm: true,
    rememberable: false,
    rememberable_known: true,
    delete_entries: [
      {
        relPath: 'a.txt',
        impact: { isDir: false, entries: 0, truncated: false, size: 2048 },
        verdict: 'allow',
      },
      {
        relPath: 'sub',
        impact: { isDir: true, entries: 3, truncated: false, size: 64 },
        riskyPath: true,
        verdict: 'ask',
      },
    ],
    delete_impact: {
      entriesCount: 2,
      totalEntries: 4,
      totalSize: 2112,
      anyTruncated: false,
      risky: true,
      permanent: false,
    },
    delete_permanent: false,
    delete_risky: true,
    ...overrides,
  }
}

describe('delete_path 审批卡', () => {
  it('回收站措辞 + 逐条清单 + 影响面汇总 + destructive 徽标', () => {
    const onDecide = vi.fn()
    render(<ApprovalDialog request={deleteApproval()} queued={1} onDecide={onDecide} />)

    expect(screen.getByText('需要确认删除操作')).toBeTruthy()
    expect(document.querySelector('.badge--exec')?.textContent).toBe('destructive')
    const card = screen.getByRole('region', { name: '删除清单' })
    expect(within(card).getByText(/移入系统回收站：可在系统回收站还原/)).toBeTruthy()
    expect(within(card).getByText('a.txt')).toBeTruthy()
    expect(within(card).getByText('sub')).toBeTruthy()
    expect(within(card).getByText(/文件，2.0 KB/)).toBeTruthy()
    expect(within(card).getByText(/目录，3 项/)).toBeTruthy()
    expect(card.textContent).toContain('总大小 2.1 KB')
    expect(card.textContent).toContain('展开 4 项')
    expect(within(card).getByText(/风险条件命中：请逐条核对后再决定/)).toBeTruthy()
  })

  it('permanent=true：彻底删除不可恢复警告 + 无「记住」', () => {
    render(
      <ApprovalDialog
        request={deleteApproval({ delete_permanent: true, arguments: { path: 'junk.bin', permanent: true } })}
        queued={1}
        onDecide={vi.fn()}
      />,
    )
    expect(screen.getByText(/彻底删除：不进回收站，不可恢复/)).toBeTruthy()
    expect(screen.queryByRole('button', { name: '本会话全部允许' })).toBeNull()
    expect(screen.getByRole('button', { name: '允许' })).toBeTruthy()
    expect(screen.getByRole('button', { name: '拒绝' })).toBeTruthy()
  })

  it('后端透传的 delete_wording 决定卡面措辞，与 delete_channel 同源', () => {
    render(
      <ApprovalDialog
        request={deleteApproval({
          delete_wording: '彻底删除：不进回收站，不可恢复',
          delete_channel: 'permanent',
          delete_permanent: true,
        })}
        queued={1}
        onDecide={vi.fn()}
      />,
    )
    const card = screen.getByRole('region', { name: '删除清单' })
    expect(within(card).getByText('彻底删除：不进回收站，不可恢复')).toBeTruthy()
    expect(within(card).queryByText('移入系统回收站：可在系统回收站还原。')).toBeNull()
  })

  it('即使审批元信息缺失也不提供记忆授权', () => {
    render(
      <ApprovalDialog
        request={deleteApproval({
          must_confirm: false,
          rememberable: true,
          rememberable_known: true,
        })}
        queued={1}
        onDecide={vi.fn()}
      />,
    )
    expect(screen.queryByRole('button', { name: '本会话全部允许' })).toBeNull()
  })

  it('删除命令引导提示与截断标记', () => {
    render(
      <ApprovalDialog
        request={deleteApproval({
          delete_hint: '检测到删除命令：请改用 delete_path',
          delete_entries: [
            {
              relPath: 'big',
              impact: { isDir: true, entries: 400, truncated: true, size: 0 },
              outOfWorkspace: false,
            },
          ],
          delete_impact: {
            entriesCount: 1,
            totalEntries: 400,
            totalSize: 0,
            anyTruncated: true,
          },
        })}
        queued={1}
        onDecide={vi.fn()}
      />,
    )
    expect(screen.getByText(/检测到删除命令：请改用 delete_path/)).toBeTruthy()
    expect(screen.getByText(/删除命令引导/)).toBeTruthy()
    expect(screen.getByText(/目录，超过 400 项（枚举截断）/)).toBeTruthy()
    expect(screen.getByText(/目录树枚举已截断/)).toBeTruthy()
  })

  it('非 delete_path 审批卡不渲染删除分支（向后兼容）', () => {
    render(
      <ApprovalDialog
        request={deleteApproval({ tool: 'shell', danger: 'exec', arguments: { command: 'ls' } })}
        queued={1}
        onDecide={vi.fn()}
      />,
    )
    expect(screen.queryByRole('region', { name: '删除清单' })).toBeNull()
    expect(screen.getByText('需要确认工具调用')).toBeTruthy()
  })
})

describe('toolSummary delete_path 动词映射', () => {
  it('单条：回收站措辞', () => {
    expect(toolSummary('delete_path', { path: 'a.txt' }, { deleted: 1 })).toContain('删除（进回收站） a.txt')
  })
  it('批量 + permanent：彻底删除措辞', () => {
    const text = toolSummary(
      'delete_path',
      { paths: ['a.txt', 'b.txt'], permanent: true },
      { deleted: 2 },
    )
    expect(text).toContain('彻底删除 共 2 个条目')
    expect(text).toContain('成功 2 条')
  })
})
