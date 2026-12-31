import { describe, expect, it } from 'vitest'

import type { Goal, SessionMeta, SessionStatus, TaskProjection } from '../src/core/contracts/types'
import {
  buildTaskView,
  confirmConflictMessage,
  deriveTaskStatus,
  isTaskCandidate,
  matchesFilter,
  sortTasks,
  taskBucket,
  taskTitle,
} from '../src/features/tasks/taskModel'

const meta = (id: string, created = '2026-12-17T00:00:00Z'): SessionMeta => ({
  session_id: id,
  title: '会话',
  created,
  cwd: null,
  parent_session: null,
  format_version: 1,
})

const goal = (patch: Partial<Goal> = {}): Goal => ({
  id: 'g1',
  objective: '整理清单',
  phase: 'active',
  revision: 3,
  rounds_started: 1,
  max_rounds: 5,
  blocker: null,
  created_at: '2026-12-17T00:00:00Z',
  updated_at: '2026-12-17T00:00:00Z',
  ...patch,
})

const proj = (patch: Partial<TaskProjection> = {}): TaskProjection => ({
  status: 'active',
  drivable: true,
  reason: null,
  completion_verified: null,
  ...patch,
})

const idle: SessionStatus = {
  resident: true,
  status: 'idle',
  pending_next_turn: 0,
  pending_next_step: 0,
}
const running: SessionStatus = { ...idle, status: 'running' }

describe('正式任务按业务和步骤证据展示，不借用会话相位', () => {
  it.each([
    ['active', 'running', 'running'], ['pending', 'idle', 'queued'],
    ['active', 'wait_approval', 'waiting_approval'], ['active', 'wait_input', 'waiting_input'],
    ['active', 'wait_child', 'waiting_child'], ['active', 'wait_verify', 'unverified'],
    ['active', 'blocked', 'blocked'], ['paused', 'running', 'paused'],
    ['active', 'unknown', 'unknown'], ['cancelled', 'running', 'cancelled'],
    ['completed', 'running', 'unverified'], ['archived', 'wait_approval', 'archived'],
  ])('%s + %s → %s', (taskStatus, runState, expected) => {
    const view = buildTaskView(meta('s'), null, proj({ status: 'complete', completion_verified: true }), [], running, [], {
      source: 'unified', taskStatus, runState, notifyState: 'failed',
    })
    expect(view.status).toBe(expected)
    expect(view.canCancelTurn).toBe(false)
    expect(view.canConfirm).toBe(false)
  })

  it('失败、中断和普通阻塞分开；同任务独立节点仍可待批', () => {
    const view = (patch: Partial<TaskProjection>) => buildTaskView(meta('s'), null,
      proj({ status: 'blocked', ...patch }), [], null, [], {
        source: 'unified', taskStatus: 'blocked', pendingApprovals: 1, running: true,
      })
    const failed = view({ blocker: '步骤 A' })
    expect(taskBucket(failed)).toBe('attention')
    expect(matchesFilter(failed, 'failed')).toBe(true)
    expect(matchesFilter(failed, 'running')).toBe(true)
    expect(matchesFilter(failed, 'waiting_approval')).toBe(true)
    expect(matchesFilter(failed, 'interrupted')).toBe(false)
    expect(view({ blocker: '步骤 B', status: 'needs_repair' }).status).toBe('interrupted')
    expect(view({}).status).toBe('blocked')
    expect(view({ blocker: '其他目标', goal_id: 'g' }).status).toBe('blocked')
  })

  it('终态不因同会话运行、待批或通知失败而进入待处理；模型声明不能变成核验通过', () => {
    const view = (source: string) => buildTaskView(meta('s'), null, proj({ verification_source: source }), [], running, [], {
      source: 'unified', taskStatus: 'completed', verificationState: 'verified', notifyState: 'failed',
      pendingApprovals: 5, running: true,
    })
    expect(view('model').status).toBe('unverified')
    expect(view('user').status).toBe('verified')
    expect(view('user').pendingApprovals).toBe(0)
    expect(taskBucket(view('user'))).toBe('done')
    expect(matchesFilter(view('user'), 'running')).toBe(false)
  })
})

describe('deriveTaskStatus：后端相位 → 界面状态', () => {
  it('无目标且未运行 → no_goal', () => {
    expect(deriveTaskStatus({ goal: null, projection: proj({ status: 'no_goal' }), status: idle, approvals: [] })).toBe('no_goal')
  })

  it('正在跑的会话优先显示执行中，有审批时为等待审批', () => {
    expect(deriveTaskStatus({ goal: goal(), projection: proj(), status: running, approvals: [] })).toBe('running')
    const approval = {
      tool_call_id: 'c1',
      tool: 'shell',
      danger: 'exec',
      reason: 'needs approval',
      arguments: {},
    }
    expect(
      deriveTaskStatus({ goal: goal(), projection: proj(), status: running, approvals: [approval] }),
    ).toBe('waiting_approval')
  })

  it('未在运行但后端判定 complete 且核验通过 → verified', () => {
    const g = goal({ phase: 'complete', verification: { state: 'verified', reason: 'ok', checked_at: '', evidence: [], source: 'program' } })
    expect(
      deriveTaskStatus({
        goal: g,
        projection: proj({ status: 'complete', drivable: false, completion_verified: true }),
        status: idle,
        approvals: [],
      }),
    ).toBe('verified')
  })

  it('complete 但 completion_verified=false → unverified（绝不显示成已完成）', () => {
    const g = goal({ phase: 'complete' })
    expect(
      deriveTaskStatus({
        goal: g,
        projection: proj({ status: 'complete', drivable: false, completion_verified: false }),
        status: idle,
        approvals: [],
      }),
    ).toBe('unverified')
    expect(
      deriveTaskStatus({
        goal: g,
        projection: proj({ status: 'unverified', drivable: false, completion_verified: false }),
        status: idle,
        approvals: [],
      }),
    ).toBe('unverified')
  })

  it('active 且可驱动但空闲 → background；不可驱动 → paused', () => {
    expect(deriveTaskStatus({ goal: goal(), projection: proj({ drivable: true }), status: idle, approvals: [] })).toBe('background')
    expect(deriveTaskStatus({ goal: goal(), projection: proj({ drivable: false }), status: idle, approvals: [] })).toBe('paused')
  })

  it('blocked / paused / exhausted / needs_repair 映射', () => {
    expect(deriveTaskStatus({ goal: goal({ phase: 'blocked', blocker: '等待凭据' }), projection: proj({ status: 'blocked' }), status: idle, approvals: [] })).toBe('blocked')
    expect(deriveTaskStatus({ goal: goal({ phase: 'paused' }), projection: proj({ status: 'paused', drivable: false }), status: idle, approvals: [] })).toBe('paused')
    expect(deriveTaskStatus({ goal: goal(), projection: proj({ status: 'exhausted', drivable: false }), status: idle, approvals: [] })).toBe('exhausted')
    expect(deriveTaskStatus({ goal: goal(), projection: proj({ status: 'needs_repair' }), status: idle, approvals: [] })).toBe('interrupted')
  })
})

describe('buildTaskView：人工确认与操作权限', () => {
  it('仅「已完成未核验且未在运行」才允许人工确认，并带出真实 goal id / revision', () => {
    const g = goal({
      id: 'g-42',
      revision: 7,
      phase: 'complete',
      verification: {
        state: 'unverified',
        reason: '没有权威验收条件',
        checked_at: '',
        evidence: [],
        source: 'program',
      },
    })
    const view = buildTaskView(
      meta('s_1'),
      g,
      proj({ status: 'unverified', drivable: false, completion_verified: false, reason: '没有权威验收条件' }),
      [],
      idle,
      [],
    )
    expect(view.status).toBe('unverified')
    expect(view.canConfirm).toBe(true)
    expect(view.canStop).toBe(false)
    expect(view.reason).toContain('没有权威验收条件')
    expect(view.goal?.id).toBe('g-42')
    expect(view.goal?.revision).toBe(7)
  })

  it('已核验 / 仍在运行 / 未完成声明都不允许人工确认', () => {
    const verified = goal({
      phase: 'complete',
      verification: { state: 'verified', reason: 'ok', checked_at: '', evidence: [], source: 'manual' },
    })
    expect(
      buildTaskView(meta('s'), verified, proj({ status: 'complete', drivable: false, completion_verified: true }), [], idle, [])
        .canConfirm,
    ).toBe(false)
    expect(
      buildTaskView(meta('s'), goal({ phase: 'complete' }), proj({ status: 'unverified', drivable: false, completion_verified: false }), [], running, [])
        .canConfirm,
    ).toBe(false)
    expect(buildTaskView(meta('s'), goal(), proj(), [], idle, []).canConfirm).toBe(false)
  })

  it('阻塞原因优先取 goal.blocker，其次投影 reason', () => {
    const view = buildTaskView(
      meta('s'),
      goal({ phase: 'blocked', blocker: '等待用户提供 API Key' }),
      proj({ status: 'blocked', drivable: false }),
      [],
      idle,
      [],
    )
    expect(view.status).toBe('blocked')
    expect(view.reason).toBe('等待用户提供 API Key')
  })

  it('运行中时可停止，且等待审批的视图如实带出待审批项', () => {
    const approval = { tool_call_id: 'call_1', tool: 'shell', danger: 'exec', reason: '写文件', arguments: {} }
    const view = buildTaskView(meta('s'), goal(), proj(), [], running, [approval])
    expect(view.status).toBe('waiting_approval')
    expect(view.canStop).toBe(true)
    expect(view.approvals).toHaveLength(1)
  })

  it('普通闲聊会话不算任务候选；有目标或正在跑的才算', () => {
    const plain = buildTaskView(meta('s'), null, proj({ status: 'no_goal' }), [], idle, [])
    expect(isTaskCandidate(plain)).toBe(false)
    const live = buildTaskView(meta('s'), null, proj({ status: 'no_goal' }), [], running, [])
    expect(isTaskCandidate(live)).toBe(true)
  })
})

describe('排序 / 标题 / 冲突文案', () => {
  it('需要人处理的任务排在前面，同组新的在前', () => {
    const mk = (id: string, status: Parameters<typeof buildTaskView>[1], p: TaskProjection, created: string) =>
      buildTaskView(meta(id, created), status, p, [], idle, [])
    const verified = mk('a', goal({ phase: 'complete', verification: { state: 'verified', reason: '', checked_at: '', evidence: [], source: 'manual' } }), proj({ status: 'complete', completion_verified: true, drivable: false }), '2026-12-17T03:00:00Z')
    const blocked = mk('b', goal({ phase: 'blocked', blocker: 'x' }), proj({ status: 'blocked', drivable: false }), '2026-12-17T01:00:00Z')
    const unverified = mk('c', goal({ phase: 'complete' }), proj({ status: 'unverified', completion_verified: false, drivable: false }), '2026-12-17T02:00:00Z')
    const sorted = sortTasks([verified, blocked, unverified])
    expect(sorted.map((item) => item.sessionId)).toEqual(['b', 'c', 'a'])
  })

  it('任务标题优先目标原文', () => {
    const view = buildTaskView(meta('s'), goal({ objective: '修好登录' }), proj(), [], idle, [])
    expect(taskTitle(view)).toBe('修好登录')
  })

  it('409 冲突码映射为可读原因', () => {
    expect(confirmConflictMessage('GOAL_REVISION_MISMATCH')).toContain('版本已过期')
    expect(confirmConflictMessage('GOAL_ID_MISMATCH')).toContain('ID 不一致')
    expect(confirmConflictMessage('GOAL_ALREADY_VERIFIED')).toContain('已经通过核验')
    expect(confirmConflictMessage('GOAL_STATE_CONFLICT')).toContain('尚未核验')
    expect(confirmConflictMessage(null)).toContain('未通过后端校验')
  })
})
