import { fireEvent, render, screen } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'

import { ApiError, api } from '../src/core/api/client'
import type { Goal, SessionEvent } from '../src/core/contracts/types'
import { noticeHint, rebuild } from '../src/core/state/chat'
import { conditionText, goalPhaseLabel, parseGoal } from '../src/core/state/goal'
import { GoalBar } from '../src/features/chat/GoalBar'
import {
  GoalEditor,
  buildAmendInput,
  buildConditions,
  draftFromGoal,
  goalMutationError,
  validateDraft,
} from '../src/features/chat/GoalEditor'
import { TokenGuardCard } from '../src/features/settings/SettingsDialog'

function goal(overrides: Partial<Goal> = {}): Goal {
  return {
    id: 'g1',
    objective: '整理周报并写入 outputs/report.md',
    phase: 'active',
    revision: 2,
    rounds_started: 1,
    max_rounds: 32,
    blocker: null,
    verification: null,
    acceptance: {
      conditions: [{ kind: 'file_exists', path: 'outputs/report.md', value: null }],
      source: 'user:api',
      version: 1,
    },
    created_by: 'user',
    created_at: '2026-12-17T08:00:00Z',
    updated_at: '2026-12-17T08:05:00Z',
    ...overrides,
  }
}

function ev(seq: number, type: string, data: Record<string, unknown>): SessionEvent {
  return { seq, ts: `2026-12-17T08:00:0${seq}Z`, type, data: data as SessionEvent['data'] }
}

describe('client：后端新增用户入口的真实封装', () => {
  afterEach(() => {
    vi.restoreAllMocks()
  })

  it('createGoal POST /sessions/{id}/goal，带 source=user:api、条件与备注', async () => {
    const fetchMock = vi.fn(async () => ({
      ok: true,
      status: 200,
      json: async () => ({ goal: goal() }),
    }))
    vi.stubGlobal('fetch', fetchMock)
    const result = await api.createGoal('s 1', {
      objective: '整理周报',
      max_rounds: 8,
      conditions: [{ kind: 'file_exists', path: 'outputs/report.md' }],
      note: '验收看文件',
    })
    expect(result.goal.id).toBe('g1')
    const [url, init] = fetchMock.mock.calls[0] as unknown as [string, RequestInit]
    expect(url).toBe('/sessions/s%201/goal')
    expect(init.method).toBe('POST')
    const body = JSON.parse(String(init.body))
    expect(body).toMatchObject({
      objective: '整理周报',
      max_rounds: 8,
      source: 'user:api',
      note: '验收看文件',
    })
    expect(body.conditions).toEqual([{ kind: 'file_exists', path: 'outputs/report.md' }])
  })

  it('amendGoal POST /sessions/{id}/goal/acceptance，只带实际给出的字段（CAS 必带）', async () => {
    const fetchMock = vi.fn(async () => ({
      ok: true,
      status: 200,
      json: async () => ({ goal: goal({ revision: 3 }) }),
    }))
    vi.stubGlobal('fetch', fetchMock)
    await api.amendGoal('s1', {
      goal_id: 'g1',
      revision: 2,
      conditions: [],
    })
    const [url, init] = fetchMock.mock.calls[0] as unknown as [string, RequestInit]
    expect(url).toBe('/sessions/s1/goal/acceptance')
    const body = JSON.parse(String(init.body))
    expect(body).toMatchObject({ goal_id: 'g1', revision: 2, source: 'user:api' })
    expect('objective' in body).toBe(false)
    expect('max_rounds' in body).toBe(false)
    expect(body.conditions).toEqual([])
  })

  it('skillErrors GET /skills/errors', async () => {
    const fetchMock = vi.fn(async () => ({
      ok: true,
      status: 200,
      json: async () => [{ path: '.ua/skills/x/SKILL.md', message: '缺少 name' }],
    }))
    vi.stubGlobal('fetch', fetchMock)
    const list = await api.skillErrors()
    expect(list[0].message).toBe('缺少 name')
    const [url] = fetchMock.mock.calls[0] as unknown as [string]
    expect(url).toBe('/skills/errors')
  })
})

describe('goal 状态：流式解析不丢核验与验收条件，完成声明≠已完成', () => {
  it('parseGoal 保留 verification / acceptance / created_by', () => {
    const parsed = parseGoal({
      id: 'g1',
      objective: 'x',
      phase: 'complete',
      revision: 4,
      rounds_started: 2,
      max_rounds: 16,
      blocker: null,
      created_at: '2026-12-17T08:00:00Z',
      updated_at: '2026-12-17T08:10:00Z',
      created_by: 'user',
      verification: {
        state: 'unverified',
        reason: '没有权威验收条件',
        checked_at: '2026-12-17T08:10:00Z',
        evidence: [],
        source: 'program',
      },
      acceptance: {
        conditions: [{ kind: 'file_contains', path: 'a.md', value: 'done' }],
        source: 'user:api',
        version: 2,
      },
    })
    expect(parsed).not.toBeUndefined()
    expect(parsed?.created_by).toBe('user')
    expect(parsed?.verification?.state).toBe('unverified')
    expect(parsed?.acceptance?.conditions[0]).toMatchObject({ kind: 'file_contains', path: 'a.md', value: 'done' })
    expect(parsed?.acceptance?.version).toBe(2)
  })

  it('parseGoal / conditionText 支持 command_exit_zero（command、timeout_s、cwd）', () => {
    const parsed = parseGoal({
      id: 'g1',
      objective: '跑通测试',
      phase: 'active',
      revision: 1,
      rounds_started: 0,
      max_rounds: 8,
      blocker: null,
      created_at: '',
      updated_at: '',
      acceptance: {
        conditions: [
          { kind: 'command_exit_zero', path: '.', value: null, command: 'pytest -q', timeout_s: 300 },
          { kind: 'command_exit_zero', path: 'sub', command: 'make check' },
        ],
        source: 'user:api',
        version: 1,
      },
    })
    const conditions = parsed?.acceptance?.conditions ?? []
    expect(conditions).toHaveLength(2)
    expect(conditions[0]).toMatchObject({
      kind: 'command_exit_zero',
      path: '.',
      command: 'pytest -q',
      timeout_s: 300,
    })
    expect(conditionText(conditions[0])).toBe('命令退出码为 0：pytest -q（cwd .，超时 300s）')
    expect(conditionText(conditions[1])).toBe('命令退出码为 0：make check（cwd sub，超时 120s）')
  })

  it('goalPhaseLabel：only 明确 verified 才是已完成（已核验）；未核验/未通过分别显示', () => {
    expect(goalPhaseLabel(goal({ phase: 'complete', verification: null }))).toBe('已声明完成（待核验）')
    expect(
      goalPhaseLabel(
        goal({
          phase: 'complete',
          verification: { state: 'unverified', reason: '', checked_at: '', evidence: [], source: 'program' },
        }),
      ),
    ).toBe('已声明完成（未通过核验）')
    expect(
      goalPhaseLabel(
        goal({
          phase: 'complete',
          verification: { state: 'verified', reason: '', checked_at: '', evidence: [], source: 'program' },
        }),
      ),
    ).toBe('已完成（已核验）')
    expect(goalPhaseLabel(goal({ phase: 'active' }))).toBe('进行中')
    // 落盘仍是 declared，但 task 投影实时核验通过：统一显示为已完成（已核验）。
    expect(
      goalPhaseLabel(
        goal({
          phase: 'complete',
          verification: { state: 'declared', reason: '模型声明完成，尚未核验', checked_at: '', evidence: [], source: 'program' },
        }),
        { status: 'complete', drivable: false, reason: '目标在 turn 1 内声明完成，并通过 1 项权威验收条件核验', completion_verified: true },
      ),
    ).toBe('已完成（已核验）')
    expect(
      goalPhaseLabel(
        goal({
          phase: 'complete',
          verification: { state: 'declared', reason: '模型声明完成，尚未核验', checked_at: '', evidence: [], source: 'program' },
        }),
        { status: 'unverified', drivable: false, reason: '验收条件未满足：文件不存在：a.txt', completion_verified: false },
      ),
    ).toBe('已声明完成（未通过核验）')
  })
})

describe('GoalBar：用户侧目标入口与核验/验收展示', () => {
  it('无目标且提供 onCreate 时显示设定目标入口', () => {
    const onCreate = vi.fn()
    render(<GoalBar goal={null} onCreate={onCreate} />)
    fireEvent.click(screen.getByRole('button', { name: /设定目标/ }))
    expect(onCreate).toHaveBeenCalledTimes(1)
  })

  it('无目标且未提供入口时保持不占行', () => {
    const { container } = render(<GoalBar goal={null} />)
    expect(container.firstChild).toBeNull()
  })

  it('已声明完成但核验未通过显示未通过核验；展开可见验收条件、核验来源与证据', () => {
    const onEdit = vi.fn()
    const target = goal({
      phase: 'complete',
      verification: {
        state: 'unverified',
        reason: '条件未满足',
        checked_at: '2026-12-17T08:10:00Z',
        evidence: ['outputs/report.md 不存在'],
        source: 'program',
      },
    })
    render(<GoalBar goal={target} onEdit={onEdit} />)
    expect(screen.getByText('已声明完成（未通过核验）')).toBeTruthy()
    fireEvent.click(screen.getByRole('button', { name: /展开目标详情/ }))
    expect(screen.getByText(/权威验收条件/)).toBeTruthy()
    expect(screen.getByText(/file_exists/)).toBeTruthy()
    expect(screen.getByText(/条件未满足/)).toBeTruthy()
    expect(screen.getByText(/证据：outputs\/report.md 不存在/)).toBeTruthy()
    expect(screen.getByText(/创建者 用户/)).toBeTruthy()
    fireEvent.click(screen.getByRole('button', { name: /修改/ }))
    expect(onEdit).toHaveBeenCalledWith(target)
  })
})

describe('GoalEditor：校验、只提交变化字段、错误解释', () => {
  it('validateDraft 拦住空目标、非法轮次、缺路径、绝对路径与缺期望文本', () => {
    expect(validateDraft({ objective: ' ', maxRounds: '', rows: [], note: '' })).toMatch(/目标内容不能为空/)
    expect(validateDraft({ objective: 'x', maxRounds: '0', rows: [], note: '' })).toMatch(/1–1000/)
    expect(validateDraft({ objective: 'x', maxRounds: '', rows: [{ kind: 'file_exists', path: '', value: '' }], note: '' })).toBeNull()
    expect(
      validateDraft({ objective: 'x', maxRounds: '', rows: [{ kind: 'file_equals', path: 'a.md', value: '' }], note: '' }),
    ).toMatch(/用于比对/)
    expect(
      validateDraft({ objective: 'x', maxRounds: '', rows: [{ kind: 'file_exists', path: '/etc/passwd', value: '' }], note: '' }),
    ).toMatch(/相对路径/)
    expect(
      validateDraft({ objective: 'x', maxRounds: '', rows: [{ kind: 'file_exists', path: '../a', value: '' }], note: '' }),
    ).toMatch(/相对路径/)
  })

  it('buildConditions 过滤空行并去掉 file_exists 的 value', () => {
    const conditions = buildConditions([
      { kind: 'file_exists', path: ' a.md ', value: 'ignored' },
      { kind: 'file_contains', path: 'b.md', value: 'ok' },
      { kind: 'file_exists', path: '   ', value: '' },
    ])
    expect(conditions).toEqual([
      { kind: 'file_exists', path: 'a.md' },
      { kind: 'file_contains', path: 'b.md', value: 'ok' },
    ])
  })

  it('buildAmendInput：没有变化返回 null；只带变化字段并保留 CAS', () => {
    const target = goal()
    const base = draftFromGoal(target)
    expect(buildAmendInput(target, base)).toBeNull()

    const changed = buildAmendInput(target, { ...base, objective: '新目标', note: '改原文' })
    expect(changed).toEqual({ goal_id: 'g1', revision: 2, objective: '新目标', note: '改原文' })

    const condChanged = buildAmendInput(target, {
      ...base,
      rows: [...base.rows, { kind: 'file_contains', path: 'outputs/report.md', value: '总结' }],
    })
    expect(condChanged?.conditions).toHaveLength(2)
    expect(condChanged?.objective).toBeUndefined()

    const rounds = buildAmendInput(target, { ...base, maxRounds: '64' })
    expect(rounds).toEqual({ goal_id: 'g1', revision: 2, max_rounds: 64 })
  })

  it('goalMutationError：回环限制、CAS 冲突（触发刷新）、运行中各有明确文案', () => {
    const onStale = vi.fn()
    const loopback = goalMutationError(
      new ApiError(403, '仅本机回环', { code: 'LOCAL_LOOPBACK_ONLY', message: '仅本机回环' }),
      onStale,
    )
    expect(loopback.message).toMatch(/本机回环/)
    expect(onStale).not.toHaveBeenCalled()

    const stale = goalMutationError(
      new ApiError(409, '目标修订号已变化', { code: 'GOAL_REVISION_MISMATCH', message: '目标修订号已变化' }),
      onStale,
    )
    expect(stale.stale).toBe(true)
    expect(onStale).toHaveBeenCalledTimes(1)

    const running = goalMutationError(new ApiError(409, 'session is already running a turn'), onStale)
    expect(running.message).toMatch(/正在运行/gu)
  })

  it('组件：空目标提交给出校验错误，不发请求', () => {
    const onSaved = vi.fn()
    render(
      <GoalEditor
        sessionId="s1"
        mode="create"
        onSaved={onSaved}
        onClose={() => undefined}
      />,
    )
    fireEvent.click(screen.getByRole('button', { name: /创建目标/ }))
    expect(screen.getByRole('alert').textContent).toMatch(/目标内容不能为空/)
    expect(onSaved).not.toHaveBeenCalled()
  })

  it('命令型验收条件：校验、构建字段、草稿往返与选择类型后的输入', () => {
    expect(
      validateDraft({
        objective: 'x',
        maxRounds: '',
        rows: [{ kind: 'command_exit_zero', path: '.', value: '', command: ' ', timeoutS: '' }],
        note: '',
      }),
    ).toMatch(/需要填写要执行的命令/)
    expect(
      validateDraft({
        objective: 'x',
        maxRounds: '',
        rows: [{ kind: 'command_exit_zero', path: '.', value: '', command: 'echo 1', timeoutS: '601' }],
        note: '',
      }),
    ).toMatch(/1–600/)
    expect(
      validateDraft({
        objective: 'x',
        maxRounds: '',
        rows: [{ kind: 'command_exit_zero', path: '../out', value: '', command: 'echo 1', timeoutS: '' }],
        note: '',
      }),
    ).toMatch(/相对路径/)
    expect(
      validateDraft({
        objective: 'x',
        maxRounds: '',
        rows: [{ kind: 'command_exit_zero', path: '.', value: '', command: 'pytest -q', timeoutS: '300' }],
        note: '',
      }),
    ).toBeNull()

    expect(
      buildConditions([
        { kind: 'command_exit_zero', path: ' ', value: '', command: ' pytest -q ', timeoutS: '300' },
        { kind: 'command_exit_zero', path: 'sub', value: '', command: 'make', timeoutS: '' },
        { kind: 'file_contains', path: 'a.md', value: 'ok' },
      ]),
    ).toEqual([
      { kind: 'command_exit_zero', path: '.', command: 'pytest -q', timeout_s: 300 },
      { kind: 'command_exit_zero', path: 'sub', command: 'make' },
      { kind: 'file_contains', path: 'a.md', value: 'ok' },
    ])

    const target = goal({
      acceptance: {
        conditions: [
          { kind: 'command_exit_zero', path: '.', value: null, command: 'pytest -q', timeout_s: 300 },
        ],
        source: 'user:api',
        version: 1,
      },
    })
    const draft = draftFromGoal(target)
    expect(draft.rows[0]).toMatchObject({
      kind: 'command_exit_zero',
      path: '.',
      command: 'pytest -q',
      timeoutS: '300',
    })
    expect(buildAmendInput(target, draft)).toBeNull()

    render(
      <GoalEditor sessionId="s1" mode="create" onSaved={vi.fn()} onClose={() => undefined} />,
    )
    fireEvent.click(screen.getByRole('button', { name: /添加验收条件/ }))
    fireEvent.change(screen.getByLabelText('验收条件 1 类型'), {
      target: { value: 'command_exit_zero' },
    })
    const pathInput = screen.getByLabelText('验收条件 1 路径') as HTMLInputElement
    expect(pathInput.value).toBe('.')
    const commandInput = screen.getByLabelText('验收条件 1 命令') as HTMLInputElement
    fireEvent.change(commandInput, { target: { value: 'pytest -q' } })
    expect(commandInput.value).toBe('pytest -q')
    expect(screen.getByLabelText('验收条件 1 超时秒数')).toBeTruthy()
  })
})

describe('chat 事件重建：预算裁剪/重试/审批/后台轮次都留下可读注记', () => {
  it('context/trimmed、llm/retry、approval 配对与驱动轮次', () => {
    const events: SessionEvent[] = [
      ev(1, 'turn/start', { turn: 1, trigger: 'driver', task_id: 'g1' }),
      ev(2, 'developer/message', {
        message: { role: 'developer', content: [{ type: 'text', text: '继续推进目标\n完整说明' }] },
        source: 'driver',
      }),
      ev(3, 'llm/retry', { attempt: 2, delay: 1.5, code: 'rate_limit', message: '限流', turn: 1, step: 1 }),
      ev(4, 'context/trimmed', {
        message: { role: 'assistant', content: [] },
        start_seq: 1,
        end_seq: 3,
        before_chars: 120000,
        after_chars: 80000,
        units: 6,
      }),
      ev(5, 'approval/asked', {
        tool_call_id: 'c1',
        tool: 'shell',
        danger: 'exec',
        reason: '需要确认命令',
        arguments: {},
        must_confirm: false,
      }),
      ev(6, 'approval/decided', { tool_call_id: 'c1', approved: true, note: 'allowed' }),
      ev(7, 'turn/end', { turn: 1, reason: 'completed' }),
    ]
    const { items } = rebuild(events)
    const notes = items.filter((item) => item.kind === 'note').map((item) => item.text)
    expect(notes).toContain('后台任务自动续跑')
    expect(notes.some((text) => text.startsWith('后台任务续跑指令：继续推进目标'))).toBe(true)
    expect(notes.some((text) => text.includes('模型请求重试（第 2 次 · rate_limit）'))).toBe(true)
    expect(notes.some((text) => text.includes('模型上下文已按预算裁剪') && text.includes('120.0k') && text.includes('80.0k'))).toBe(true)
    // 审批 asked + decided 合成一条注记（不出现两条）
    expect(notes.filter((text) => text.includes('审批'))).toEqual(['审批结果：已允许（allowed）'])
  })

  it('仅审批询问、无结果时保留等待审批注记', () => {
    const { items } = rebuild([
      ev(1, 'turn/start', { turn: 1 }),
      ev(2, 'approval/asked', { tool_call_id: 'c9', tool: 'write_file', danger: 'write', reason: '写文件', arguments: {} }),
    ])
    const notes = items.filter((item) => item.kind === 'note').map((item) => item.text)
    expect(notes).toEqual(['等待审批：write_file（写文件）'])
  })

  it('提醒到点写回的 developer/message（source=reminder）渲染为独立提醒注记', () => {
    const { items } = rebuild([
      ev(1, 'developer/message', {
        message: {
          role: 'developer',
          content: [
            {
              type: 'text',
              text: '定时提醒已触发：吃饭（计划 2026-12-17 09:00:00，实际触发 09:00:01，第 1 次）',
            },
          ],
        },
        source: 'reminder',
      }),
      ev(2, 'developer/message', {
        message: { role: 'developer', content: [{ type: 'text', text: '继续推进目标' }] },
        source: 'driver',
      }),
    ])
    const notes = items.filter((item) => item.kind === 'note')
    const reminder = notes.find((item) => item.text.startsWith('定时提醒已触发：吃饭'))
    expect(reminder).toBeDefined()
    expect(reminder?.turn).toBe(-1)
    expect(reminder?.text).not.toContain('后台任务续跑指令')
    // 既有 driver 注记不受影响
    expect(notes.some((item) => item.text === '后台任务续跑指令：继续推进目标')).toBe(true)
  })

  it('noticeHint 展示提醒类通知的调度字段', () => {
    expect(
      noticeHint({
        text: '该喝水了',
        source: 'reminder',
        scheduled_for: '2026-12-17T09:00:00Z',
        fire_count: 2,
        next_due_at: '2026-12-17T10:00:00Z',
      }),
    ).toBe('来源：reminder · 计划 2026-12-17T09:00:00Z · 第 2 次触发 · 下次 2026-12-17T10:00:00Z')
    expect(noticeHint({ text: 'ok' })).toBeUndefined()
  })
})

describe('TokenGuardCard：只读展示后端 token 保护判定', () => {
  it('启用时显示窗口、预算、预留与压力', () => {
    render(
      <TokenGuardCard
        guard={{
          enabled: true,
          reason: 'ok',
          context_window: 128000,
          source: 'declared',
          effective_input_budget: 112000,
          output_reserve: 8192,
          last_estimated_input: 1200,
          last_prompt_tokens: 1310,
          context_pressure: 0.42,
        }}
      />,
    )
    expect(screen.getByText('上下文保护 已启用')).toBeTruthy()
    expect(screen.getByText('窗口：128000')).toBeTruthy()
    expect(screen.getByText('输入预算：112000')).toBeTruthy()
    expect(screen.getByText('当前压力：42%')).toBeTruthy()
  })

  it('未启用时说明原因', () => {
    render(
      <TokenGuardCard
        guard={{
          enabled: false,
          reason: 'context window unknown',
          context_window: null,
          source: 'unknown',
          effective_input_budget: null,
          output_reserve: null,
          last_estimated_input: null,
          last_prompt_tokens: 500,
          context_pressure: null,
        }}
      />,
    )
    expect(screen.getByText('上下文保护 未启用')).toBeTruthy()
    expect(screen.getByText(/context window unknown/)).toBeTruthy()
  })
})
