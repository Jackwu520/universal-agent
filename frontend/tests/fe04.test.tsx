import { fireEvent, render, screen, within } from '@testing-library/react'
import { describe, expect, it, vi } from 'vitest'

import type {
  ApprovalRequest,
  Goal,
  NoticeHistoryItem,
  TaskProjection,
} from '../src/core/contracts/types'
import { ApprovalDialog } from '../src/features/chat/ApprovalDialog'
import { NoticeCenter } from '../src/features/chat/NoticeCenter'
import { fallbackActions } from '../src/features/tasks/taskModel'

function approval(overrides: Partial<ApprovalRequest> = {}): ApprovalRequest {
  return {
    tool_call_id: 'call_1',
    tool: 'shell',
    danger: 'exec',
    reason: 'mode=ask exec tool needs approval',
    arguments: { command: 'ls' },
    ...overrides,
  }
}

describe('ApprovalDialog（FE-04 审批元信息门控）', () => {
  it('must_confirm=false 但 rememberable=false：不显示「本会话全部允许」并说明不支持记忆授权', () => {
    const onDecide = vi.fn()
    render(
      <ApprovalDialog
        request={approval({ must_confirm: false, rememberable: false, rememberable_known: true })}
        queued={1}
        onDecide={onDecide}
      />,
    )
    expect(screen.getByRole('note').textContent).toContain('不支持记忆授权')
    expect(screen.queryByRole('button', { name: '本会话全部允许' })).toBeNull()
    fireEvent.click(screen.getByRole('button', { name: '允许' }))
    expect(onDecide).toHaveBeenCalledWith(true, false)
  })

  it('must_confirm=true：即使 rememberable=true 也不显示「本会话全部允许」', () => {
    const onDecide = vi.fn()
    render(
      <ApprovalDialog
        request={approval({ must_confirm: true, rememberable: true, rememberable_known: true })}
        queued={1}
        onDecide={onDecide}
      />,
    )
    expect(screen.getByRole('note').textContent).toContain('必须逐次确认')
    expect(screen.queryByRole('button', { name: '本会话全部允许' })).toBeNull()
  })

  it('timeout_at 已过期：禁用按钮并提示已超时，点击不回调', () => {
    const onDecide = vi.fn()
    const past = new Date(Date.now() - 5000).toISOString()
    render(
      <ApprovalDialog
        request={approval({
          approval_id: 'call_1',
          requested_at: new Date(Date.now() - 60000).toISOString(),
          timeout_at: past,
          must_confirm: false,
          rememberable: true,
          rememberable_known: true,
        })}
        queued={1}
        onDecide={onDecide}
      />,
    )
    const notes = screen.getAllByRole('note').map((node) => node.textContent ?? '')
    expect(notes.some((text) => text.includes('已超时'))).toBe(true)
    const allow = screen.getByRole('button', { name: '允许' })
    const deny = screen.getByRole('button', { name: '拒绝' })
    expect(allow).toBeDisabled()
    expect(deny).toBeDisabled()
    fireEvent.click(allow)
    fireEvent.click(deny)
    expect(onDecide).not.toHaveBeenCalled()
  })

  it('展示审批 ID / 发起时间 / 超时时间', () => {
    const future = new Date(Date.now() + 60_000).toISOString()
    render(
      <ApprovalDialog
        request={approval({
          approval_id: 'call_9',
          requested_at: new Date().toISOString(),
          timeout_at: future,
          must_confirm: true,
        })}
        queued={1}
        onDecide={() => undefined}
      />,
    )
    expect(screen.getByText('call_9')).toBeInTheDocument()
    expect(screen.getByText(/剩余 \d+s/)).toBeInTheDocument()
  })
})

describe('NoticeCenter（FE-04 后端通知历史）', () => {
  it('持久记录按反馈计数；审批先回会话，标记已读既不导航也不确认临时动态', () => {
    const onAck = vi.fn()
    const onOpenSession = vi.fn()
    const onOpenTask = vi.fn()
    const onMarkRead = vi.fn()
    const item = { id: 'n1', created_at: '2026-12-30T05:00:00Z', source: 'approval',
      type: 'approval_requested', title: '有待办', body: '请检查变更', task_id: 't1', session_id: 's1', feedback: { read: false } }
    render(<NoticeCenter items={[]} inbox={[item, { ...item, id: 'n2', body: '另一条', feedback: { read: true } }]}
      historyAvailable history={[{ id: 20, at: 1, source: 'task', type: 'task/changed', text: '临时活动' }]}
      unread={9} onAck={onAck} onMarkRead={onMarkRead} onOpenSession={onOpenSession} onOpenTask={onOpenTask} />)
    fireEvent.click(screen.getByRole('button', { name: '通知中心（1 条未读）' }))
    expect(onAck).not.toHaveBeenCalled()
    expect(screen.queryByText('临时活动')).toBeNull()
    fireEvent.click(screen.getByRole('button', { name: '标为已读' }))
    expect(onMarkRead).toHaveBeenCalledExactlyOnceWith('n1', true)
    expect(onOpenSession).not.toHaveBeenCalled()
    fireEvent.click(screen.getByRole('button', { name: /请检查变更.*打开会话/ }))
    expect(onOpenSession).toHaveBeenCalledExactlyOnceWith('s1')
    expect(onOpenTask).not.toHaveBeenCalled()
    expect(onAck).not.toHaveBeenCalled()
    expect(screen.queryByRole('dialog')).toBeNull()
  })

  const history: NoticeHistoryItem[] = [
    {
      id: 1,
      type: 'task/changed',
      text: '任务状态更新：paused',
      source: 'task',
      at: '2026-12-17T10:00:00.000Z',
      session_id: 's1',
    },
    {
      id: 2,
      type: 'task/approval-requested',
      text: '工具 shell 请求授权 · exec（必须逐次确认）',
      source: 'approval',
      at: '2026-12-17T10:01:00.000Z',
    },
  ]

  it('以后端历史为权威：显示未读数、打开时上报最后一条 id 作为已读游标', () => {
    const onAck = vi.fn()
    render(
      <NoticeCenter
        items={[]}
        history={history}
        historyAvailable
        ackId={0}
        unread={2}
        persistent={false}
        onAck={onAck}
      />,
    )
    const button = screen.getByRole('button', { name: '通知中心（2 条未读）' })
    fireEvent.click(button)
    const panel = screen.getByRole('dialog', { name: '通知中心' })
    expect(within(panel).getByText(/后端历史/)).toBeInTheDocument()
    expect(within(panel).getByText('任务状态更新：paused')).toBeInTheDocument()
    expect(within(panel).getByText(/工具 shell 请求授权/)).toBeInTheDocument()
    expect(onAck).toHaveBeenCalledWith(2)
    // 进程内历史如实标注非持久化
    expect(within(panel).getByText(/进程内|重启清空/)).toBeInTheDocument()
  })

  it('按来源筛选并点击带会话的通知跳转', () => {
    const onOpenSession = vi.fn()
    render(
      <NoticeCenter
        items={[]}
        history={history}
        historyAvailable
        ackId={2}
        unread={0}
        onAck={() => undefined}
        onOpenSession={onOpenSession}
      />,
    )
    fireEvent.click(screen.getByRole('button', { name: '通知中心' }))
    const panel = screen.getByRole('dialog', { name: '通知中心' })
    fireEvent.click(within(panel).getByRole('button', { name: '审批' }))
    expect(within(panel).queryByText('任务状态更新：paused')).toBeNull()
    expect(within(panel).getByText(/工具 shell 请求授权/)).toBeInTheDocument()
    // 审批那条没有 session_id，切回「全部」后点任务那条
    fireEvent.click(within(panel).getByRole('button', { name: '全部' }))
    fireEvent.click(within(panel).getByText('任务状态更新：paused'))
    expect(onOpenSession).toHaveBeenCalledWith('s1')
  })

  it('旧后端（无历史接口）：使用本次打开页面期间的内存记录并可按来源筛选', () => {
    render(
      <NoticeCenter
        items={[
          { id: 1, text: '提醒：喝水', source: 'reminder', at: Date.now(), channel: 'notices' },
          { id: 2, text: '审批：shell', source: 'approval', at: Date.now(), channel: 'notices' },
        ]}
        onClear={() => undefined}
      />,
    )
    expect(screen.getByRole('button', { name: '通知中心（2 条未读）' })).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: '通知中心（2 条未读）' }))
    expect(screen.getByText(/本次打开页面期间/)).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: '提醒' }))
    expect(screen.getByText('提醒：喝水')).toBeInTheDocument()
    expect(screen.queryByText('审批：shell')).toBeNull()
  })
})

describe('fallbackActions（后端未给出 actions 时的保守推导）', () => {
  const goal = (overrides: Partial<Goal> = {}): Goal => ({
    id: 'g1',
    objective: '目标',
    phase: 'active',
    revision: 1,
    rounds_started: 0,
    max_rounds: 3,
    blocker: null,
    verification: null,
    acceptance: null,
    created_at: '2026-12-17T10:00:00.000Z',
    updated_at: '2026-12-17T10:00:00.000Z',
    ...overrides,
  })

  it('active 相位：可暂停、可取消后台驱动，不可恢复/确认/重新核验', () => {
    const actions = fallbackActions(goal(), null, false)
    expect(actions).toMatchObject({
      pause: true,
      resume: false,
      clear: true,
      confirm: false,
      reverify: false,
      cancel_driver: true,
    })
  })

  it('paused / blocked 相位：可恢复', () => {
    expect(fallbackActions(goal({ phase: 'paused' }), null, false).resume).toBe(true)
    expect(fallbackActions(goal({ phase: 'blocked' }), null, false).resume).toBe(true)
  })

  it('complete 且未核验：开放人工确认与重新核验；已核验则关闭', () => {
    const declared = fallbackActions(
      goal({ phase: 'complete', verification: null }),
      {
        status: 'complete',
        drivable: false,
        reason: null,
        completion_verified: false,
        verification_state: 'declared',
      } as TaskProjection,
      false,
    )
    expect(declared.confirm).toBe(true)
    expect(declared.reverify).toBe(true)
    const verified = fallbackActions(
      goal({ phase: 'complete' }),
      {
        status: 'complete',
        drivable: false,
        reason: null,
        completion_verified: true,
        verification_state: 'verified',
      } as TaskProjection,
      false,
    )
    expect(verified.confirm).toBe(false)
    expect(verified.reverify).toBe(false)
  })
})
