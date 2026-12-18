import { fireEvent, render, screen } from '@testing-library/react'
import { describe, expect, it, vi } from 'vitest'

import type {
  ApprovalRequest,
  Goal,
  SessionEvent,
  SessionMeta,
  TaskProjection,
} from '../src/core/contracts/types'
import { approvalMetaFromEvents, enrichApprovals } from '../src/core/state/approval'
import { goalPhaseLabel, verificationSummary } from '../src/core/state/goal'
import { ApprovalDialog } from '../src/features/chat/ApprovalDialog'
import { GoalBar } from '../src/features/chat/GoalBar'
import { buildTaskView, deriveTaskStatus } from '../src/features/tasks/taskModel'

function ev(seq: number, type: string, data: Record<string, unknown>): SessionEvent {
  return { seq, ts: `2026-12-17T08:00:0${seq}Z`, type, data: data as SessionEvent['data'] }
}

function goal(overrides: Partial<Goal> = {}): Goal {
  return {
    id: 'g1',
    objective: '创建 out.txt',
    phase: 'complete',
    revision: 3,
    rounds_started: 1,
    max_rounds: 2,
    blocker: null,
    verification: null,
    acceptance: {
      conditions: [{ kind: 'file_exists', path: 'out.txt', value: null }],
      source: 'user:api',
      version: 1,
    },
    created_by: 'user',
    created_at: '2026-12-17T08:00:00Z',
    updated_at: '2026-12-17T08:05:00Z',
    ...overrides,
  }
}

function pending(overrides: Partial<ApprovalRequest> = {}): ApprovalRequest {
  return {
    tool_call_id: 'call_1',
    tool: 'write_file',
    danger: 'write',
    reason: 'mode=ask, write tool needs approval',
    arguments: { path: 'out.txt', content: 'x' },
    ...overrides,
  }
}

const meta: SessionMeta = {
  session_id: 's1',
  title: '会话',
  created: '2026-12-17T00:00:00Z',
  cwd: null,
  parent_session: null,
  format_version: 1,
}

const proj = (patch: Partial<TaskProjection> = {}): TaskProjection => ({
  status: 'complete',
  drivable: false,
  reason: '目标在 turn 1 内声明完成，并通过 1 项权威验收条件核验',
  completion_verified: true,
  ...patch,
})

const idle = { resident: true, status: 'idle', pending_next_turn: 0, pending_next_step: 0 }

describe('approvalMetaFromEvents / enrichApprovals：用事件补齐 must_confirm', () => {
  it('只读取 approval/asked，缺失 call_id 的忽略，同一 call 以最后一次为准', () => {
    const events = [
      ev(1, 'approval/asked', { tool_call_id: 'c1', must_confirm: false }),
      ev(2, 'approval/asked', { tool_call_id: 'c2', must_confirm: true }),
      ev(3, 'approval/asked', { tool: 'x' }),
      ev(4, 'approval/decided', { tool_call_id: 'c1', approved: true }),
      ev(5, 'approval/asked', { tool_call_id: 'c1', must_confirm: true }),
    ]
    const map = approvalMetaFromEvents(events)
    expect(map.get('c1')).toBe(true)
    expect(map.get('c2')).toBe(true)
  })

  it('enrichApprovals 只补已知项，未知道的保持 undefined（不臆造）', () => {
    const map = new Map<string, boolean>([['c1', true], ['c2', false]])
    const list = enrichApprovals(
      [
        pending({ tool_call_id: 'c1' }),
        pending({ tool_call_id: 'c2' }),
        pending({ tool_call_id: 'c3' }),
      ],
      map,
    )
    expect(list[0].must_confirm).toBe(true)
    expect(list[1].must_confirm).toBe(false)
    expect(list[2].must_confirm).toBeUndefined()
  })
})

describe('ApprovalDialog：must_confirm 必须逐次确认', () => {
  it('must_confirm=true：显示说明、不渲染「本会话全部允许」，允许只本次生效', () => {
    const onDecide = vi.fn()
    render(<ApprovalDialog request={pending({ must_confirm: true })} queued={1} onDecide={onDecide} />)
    expect(screen.getByRole('note').textContent).toContain('必须逐次确认')
    expect(screen.queryByRole('button', { name: '本会话全部允许' })).toBeNull()
    fireEvent.click(screen.getByRole('button', { name: '允许' }))
    expect(onDecide).toHaveBeenCalledWith(true, false)
  })

  it('must_confirm=false 且 rememberable=true：展示「本会话全部允许」并传 applyToSession=true', () => {
    const onDecide = vi.fn()
    render(
      <ApprovalDialog
        request={pending({ must_confirm: false, rememberable: true, rememberable_known: true })}
        queued={1}
        onDecide={onDecide}
      />,
    )
    expect(screen.queryByRole('note')).toBeNull()
    fireEvent.click(screen.getByRole('button', { name: '本会话全部允许' }))
    expect(onDecide).toHaveBeenCalledWith(true, true)
  })

  it('元信息未知（must_confirm/rememberable 缺失）：隐藏「本会话全部允许」，只允许本次明确审批', () => {
    const onDecide = vi.fn()
    render(<ApprovalDialog request={pending()} queued={1} onDecide={onDecide} />)
    expect(screen.getByRole('note').textContent).toContain('审批元信息未知')
    expect(screen.queryByRole('button', { name: '本会话全部允许' })).toBeNull()
    fireEvent.click(screen.getByRole('button', { name: '允许' }))
    expect(onDecide).toHaveBeenCalledWith(true, false)
  })
})

describe('核验结论统一推导：声明完成 ≠ 核验通过', () => {
  it('落盘仍是 declared，但任务投影 complete + completion_verified=true → 实时 verified', () => {
    const g = goal({ verification: null })
    const summary = verificationSummary(g, proj())
    expect(summary?.state).toBe('verified')
    expect(summary?.label).toBe('已完成（已核验）')
    expect(summary?.live).toBe(true)
    expect(goalPhaseLabel(g, proj())).toBe('已完成（已核验）')
  })

  it('任务投影 complete 但 completion_verified 缺失/false → 一律未通过核验（不显示待核验或已验证）', () => {
    const g = goal({ verification: null })
    for (const value of [null, false]) {
      const summary = verificationSummary(g, proj({ completion_verified: value as boolean | null }))
      expect(summary?.state).toBe('unverified')
      expect(summary?.label).toBe('已声明完成（未通过核验）')
      expect(goalPhaseLabel(g, proj({ completion_verified: value as boolean | null }))).toBe(
        '已声明完成（未通过核验）',
      )
      expect(
        deriveTaskStatus({
          goal: g,
          projection: proj({ completion_verified: value as boolean | null }),
          status: idle,
          approvals: [],
        }),
      ).toBe('unverified')
    }
  })

  it('落盘 unverified 保留原因；任务投影缺失时按落盘结论展示', () => {
    const g = goal({
      verification: {
        state: 'unverified',
        reason: '文件不存在：out.txt',
        checked_at: '2026-12-17T08:06:00Z',
        evidence: [],
        source: 'program',
        confirmed_goal_id: null,
        confirmed_revision: null,
      },
    })
    const summary = verificationSummary(g, null)
    expect(summary?.state).toBe('unverified')
    expect(summary?.reason).toBe('文件不存在：out.txt')
    expect(goalPhaseLabel(g, null)).toBe('已声明完成（未通过核验）')
  })

  it('任务投影缺失完成核验，但 goal 尚未核验 → 待核验（declared）', () => {
    const g = goal({ verification: null })
    expect(goalPhaseLabel(g, null)).toBe('已声明完成（待核验）')
  })
})

describe('taskModel：completion_verified 缺失按待核验处理', () => {
  it('complete + completion_verified=true → verified，可核验入口关闭', () => {
    const view = buildTaskView(meta, goal(), proj(), [], idle, [])
    expect(view.status).toBe('verified')
    expect(view.canConfirm).toBe(false)
    expect(view.verification?.source).toBe('program')
  })

  it('complete + completion_verified=false → unverified，可人工确认且原因取实时核验', () => {
    const view = buildTaskView(
      meta,
      goal(),
      proj({ completion_verified: false, reason: '文件不存在：out.txt' }),
      [],
      idle,
      [],
    )
    expect(view.status).toBe('unverified')
    expect(view.canConfirm).toBe(true)
    expect(view.reason).toContain('文件不存在：out.txt')
    expect(view.verification?.evidence).toEqual([])
  })
})

describe('GoalBar：实时核验结论与任务中心同源', () => {
  it('declared + 投影 verified → 显示已完成（已核验）并注明结论来自实时核验', () => {
    render(<GoalBar goal={goal({ verification: null })} task={proj()} />)
    expect(screen.getByText('已完成（已核验）')).toBeTruthy()
    fireEvent.click(screen.getByRole('button', { name: '展开目标详情' }))
    const full = document.querySelector('.goal__full')?.textContent ?? ''
    expect(full).toContain('verified')
    expect(full).toContain('程序核验')
    expect(full).toContain('实时核验')
    // 实时投影不含 evidence 列表（只在落盘 verify 事件里），此处不应臆造证据行。
    expect(full).not.toContain('证据：')
  })

  it('投影 unverified → 不显示已完成（已核验）', () => {
    render(
      <GoalBar
        goal={goal({ verification: null })}
        task={proj({ completion_verified: false, reason: '文件不存在：out.txt' })}
      />,
    )
    expect(screen.getByText('已声明完成（未通过核验）')).toBeTruthy()
    expect(document.querySelector('.goal')?.textContent ?? '').not.toContain('已完成（已核验）')
  })
})
