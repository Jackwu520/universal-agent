import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import { beforeEach, describe, expect, it, vi } from 'vitest'

const apiMocks = vi.hoisted(() => ({
  listChanges: vi.fn(),
  applyChange: vi.fn(),
  revertChange: vi.fn(),
  revertAllChanges: vi.fn(),
}))

vi.mock('../src/core/api/client', () => ({
  api: apiMocks,
  ApiError: class extends Error {},
  OFFLINE_HINT: '连不上后端',
  errorText: (err: unknown) => (err instanceof Error ? err.message : String(err)),
  toApiError: vi.fn(),
}))

import type { ChangeRecord, ChangeStatus } from '../src/core/contracts/types'
import type { ToolItem } from '../src/core/state/chat'
import { RevertAllChanges } from '../src/features/chat/RevertAllChanges'
import { ToolCard } from '../src/features/chat/ToolCard'

const CHANGE_ID = 'chg_aaaaaaaaaaaa'

function item(overrides: Partial<ToolItem> = {}): ToolItem {
  return {
    key: 'k1',
    kind: 'tool',
    callId: 'c1',
    name: 'read_file',
    args: { path: 'code.py' },
    status: 'ok',
    content: 'ok',
    images: [],
    widgets: [],
    value: null,
    durationMs: 12,
    decision: '',
    turn: 1,
    ...overrides,
  }
}

function record(status: ChangeStatus, id: string = CHANGE_ID): ChangeRecord {
  return {
    id,
    path: 'code.py',
    tool: 'propose_patch',
    status,
    existed: true,
    backup: true,
    created_at: '2026-01-01T00:00:00Z',
    bytes_before: 18,
    bytes_after: 19,
    sha_before: 'a'.repeat(64),
    sha_after: 'b'.repeat(64),
  }
}

function patchItem(status: ChangeStatus = 'pending', id: string = CHANGE_ID): ToolItem {
  return item({
    name: 'propose_patch',
    args: { path: 'code.py', old_string: 'b = 2', new_string: 'b = 20' },
    content: `proposed patch for code.py (change ${id}) (pending)`,
    value: {
      change_id: id,
      path: 'code.py',
      status,
      replacements: 1,
      diff: '--- a/code.py\n+++ b/code.py\n@@ -1,3 +1,3 @@\n-b = 2\n+b = 20\n',
      diff_truncated: false,
    },
  })
}

function editItem(status: ChangeStatus | undefined = undefined): ToolItem {
  return item({
    name: 'edit_file',
    args: { path: 'code.py', old_string: 'b = 2', new_string: 'b = 20' },
    content: 'edited code.py',
    value: {
      change_id: CHANGE_ID,
      path: 'code.py',
      ...(status ? { status } : {}),
      diff: '--- a/code.py\n+++ b/code.py\n@@ -1,3 +1,3 @@\n-b = 2\n+b = 20\n',
      diff_truncated: false,
    },
  })
}

describe('ToolCard 变更审阅', () => {
  beforeEach(() => {
    for (const mock of Object.values(apiMocks)) mock.mockReset()
  })

  it('propose_patch 待审阅时显示 应用/丢弃，应用后按服务端状态切换为 撤销', async () => {
    let status: ChangeStatus = 'pending'
    apiMocks.listChanges.mockImplementation(async () => ({ changes: [record(status)] }))
    apiMocks.applyChange.mockImplementation(async () => {
      status = 'applied'
      return { change_id: CHANGE_ID, path: 'code.py', applied: true, status: 'applied' }
    })
    apiMocks.revertChange.mockImplementation(async () => {
      status = 'reverted'
      return {
        change_id: CHANGE_ID,
        path: 'code.py',
        reverted: true,
        removed: false,
        status: 'reverted',
        action: 'restored',
      }
    })

    render(<ToolCard item={patchItem('pending')} sessionId="s1" />)
    const apply = await screen.findByRole('button', { name: '应用' })
    expect(screen.getByRole('button', { name: '丢弃' })).toBeTruthy()
    // 挂载时向服务端核对状态，只查当前会话。
    await waitFor(() => expect(apiMocks.listChanges).toHaveBeenCalledWith('s1'))

    fireEvent.click(apply)
    await waitFor(() => expect(apiMocks.applyChange).toHaveBeenCalledWith('s1', CHANGE_ID))
    const undo = await screen.findByRole('button', { name: '撤销' })
    expect(screen.queryByRole('button', { name: '应用' })).toBeNull()
    expect(screen.queryByRole('button', { name: '丢弃' })).toBeNull()

    fireEvent.click(undo)
    await waitFor(() => expect(apiMocks.revertChange).toHaveBeenCalledWith('s1', CHANGE_ID))
    expect(await screen.findByText('已撤销')).toBeTruthy()
    expect(screen.queryByRole('button', { name: '撤销' })).toBeNull()
  })

  it('propose_patch 丢弃后显示 已丢弃 且不可再点', async () => {
    let status: ChangeStatus = 'pending'
    apiMocks.listChanges.mockImplementation(async () => ({ changes: [record(status)] }))
    apiMocks.revertChange.mockImplementation(async () => {
      status = 'discarded'
      return {
        change_id: CHANGE_ID,
        path: 'code.py',
        reverted: false,
        removed: false,
        discarded: true,
        status: 'discarded',
        action: 'discarded',
      }
    })

    render(<ToolCard item={patchItem('pending')} sessionId="s1" />)
    fireEvent.click(await screen.findByRole('button', { name: '丢弃' }))
    await waitFor(() => expect(apiMocks.revertChange).toHaveBeenCalledWith('s1', CHANGE_ID))
    expect(await screen.findByText('已丢弃')).toBeTruthy()
    expect(screen.queryByRole('button', { name: '应用' })).toBeNull()
    expect(screen.queryByRole('button', { name: '丢弃' })).toBeNull()
    expect(apiMocks.applyChange).not.toHaveBeenCalled()
  })

  it('edit_file 结果有 change_id 时显示 撤销；页面刷新后以服务端状态为准', async () => {
    // 模拟刷新后的页面：本地结果只说明"写过"，服务端台账显示它已经被回滚过。
    apiMocks.listChanges.mockResolvedValue({ changes: [record('reverted')] })
    render(<ToolCard item={editItem()} sessionId="s1" />)
    expect(await screen.findByText('已撤销')).toBeTruthy()
    expect(screen.queryByRole('button', { name: '撤销' })).toBeNull()
    expect(apiMocks.listChanges).toHaveBeenCalledWith('s1')
  })

  it('edit_file 卡片点 撤销 调 revertChange 并按服务端刷新', async () => {
    let status: ChangeStatus = 'applied'
    apiMocks.listChanges.mockImplementation(async () => ({ changes: [record(status)] }))
    apiMocks.revertChange.mockImplementation(async () => {
      status = 'reverted'
      return {
        change_id: CHANGE_ID,
        path: 'code.py',
        reverted: true,
        removed: false,
        status: 'reverted',
        action: 'restored',
      }
    })

    render(<ToolCard item={editItem('applied')} sessionId="s1" />)
    fireEvent.click(await screen.findByRole('button', { name: '撤销' }))
    await waitFor(() => expect(apiMocks.revertChange).toHaveBeenCalledWith('s1', CHANGE_ID))
    expect(await screen.findByText('已撤销')).toBeTruthy()
    expect(screen.queryByRole('button', { name: '撤销' })).toBeNull()
  })

  it('409 FS_STALE_VERSION 时在卡片内显示中文错误并保留可重试状态', async () => {
    apiMocks.listChanges.mockResolvedValue({ changes: [record('pending')] })
    apiMocks.applyChange.mockRejectedValue(
      Object.assign(new Error('stale version'), { code: 'FS_STALE_VERSION', status: 409 }),
    )

    render(<ToolCard item={patchItem('pending')} sessionId="s1" />)
    fireEvent.click(await screen.findByRole('button', { name: '应用' }))
    const alert = await screen.findByRole('alert')
    expect(alert.textContent).toContain('文件在变更之后又被修改过')
    expect(alert.textContent).not.toContain('stale version')
    // 冲突后仍是待审阅：可以重新读取文件后再决定，不自动落盘。
    expect(screen.getByRole('button', { name: '应用' })).toBeTruthy()
    expect(apiMocks.revertChange).not.toHaveBeenCalled()
  })

  it('没有 change_id 的旧结果不显示任何变更按钮', () => {
    render(<ToolCard item={item({ value: { diff: '' } })} sessionId="s1" />)
    expect(screen.queryByRole('group', { name: '变更操作' })).toBeNull()
    expect(screen.queryByRole('button', { name: '撤销' })).toBeNull()
    expect(apiMocks.listChanges).not.toHaveBeenCalled()
  })

  it('会话级 全部撤销 入口：有已应用变更才出现，失败时如实显示剩余数量', async () => {
    let records: ChangeRecord[] = [record('applied', 'chg_aaaaaaaaaaaa'), record('applied', 'chg_bbbbbbbbbbbb')]
    apiMocks.listChanges.mockImplementation(async () => ({ changes: records }))
    apiMocks.revertAllChanges.mockImplementation(async () => {
      records = [record('reverted', 'chg_aaaaaaaaaaaa'), record('applied', 'chg_bbbbbbbbbbbb')]
      return {
        reverted: [
          {
            change_id: 'chg_aaaaaaaaaaaa',
            path: 'code.py',
            reverted: true,
            removed: false,
            status: 'reverted',
            action: 'restored',
          },
        ],
        failed: {
          change_id: 'chg_bbbbbbbbbbbb',
          code: 'FS_STALE_VERSION',
          message: 'file changed since the change was recorded',
        },
        remaining: 1,
      }
    })

    render(<RevertAllChanges sessionId="s1" />)
    const button = await screen.findByRole('button', { name: '全部撤销（2）' })
    fireEvent.click(button)
    await waitFor(() => expect(apiMocks.revertAllChanges).toHaveBeenCalledWith('s1'))
    const alert = await screen.findByRole('alert')
    expect(alert.textContent).toContain('已撤销 1 项')
    expect(alert.textContent).toContain('剩余 1 项未撤销')
    expect(alert.textContent).toContain('文件在变更之后又被修改过')
  })

  it('没有已应用变更时不渲染 全部撤销 入口', async () => {
    apiMocks.listChanges.mockResolvedValue({ changes: [record('pending'), record('reverted')] })
    render(<RevertAllChanges sessionId="s1" />)
    await waitFor(() => expect(apiMocks.listChanges).toHaveBeenCalledWith('s1'))
    expect(screen.queryByRole('button', { name: /全部撤销/ })).toBeNull()
  })
})
