/**
 * 目标的两条来源，收敛成同一份 `Goal | null`。
 *
 * 历史（`GET /sessions/{id}` 的 `goal`）是后端投影过的干净对象；流式是
 * `agent/tool-finish` 里 `outcome.value.goal` 的原始 payload。和 `todo.ts`
 * 同一个理由：把"去哪儿找"这件事收在一处，App 里只剩 `setGoal(next)`。
 *
 * 为什么不订阅 `goal/change` 事件：那类事件是**控制面**的，不进 surface，
 * 也不在 `/sessions/{id}/stream` 的转发白名单里。工具结果是它唯一的出口，
 * 前端顺着工具结果走就不会出现"两种通道各更新一半"的分裂状态。
 */

import type {
  AcceptanceCondition,
  Goal,
  GoalAcceptance,
  GoalPhase,
  GoalVerification,
  JsonValue,
  StreamFrame,
  TaskProjection,
} from '../contracts/types'

const PHASES: readonly GoalPhase[] = ['active', 'paused', 'blocked', 'complete']
const GOAL_TOOLS = new Set(['get_goal', 'update_goal'])

/** 相位 → 界面上的中文标签。 */
export const PHASE_LABEL: Record<GoalPhase, string> = {
  active: '进行中',
  paused: '已暂停',
  blocked: '受阻',
  complete: '已完成',
}

/** 工具执行完 → 新目标。不是 goal 工具、失败了、或值不合法时返回 null（保持原状）。 */
export function goalFromFrame(frame: StreamFrame): Goal | null | undefined {
  if (frame.type !== 'agent/tool-finish') return undefined
  const payload = frame.data as {
    name?: unknown
    outcome?: { is_error?: unknown; value?: JsonValue }
  }
  if (typeof payload.name !== 'string' || !GOAL_TOOLS.has(payload.name)) return undefined
  // 失败不动界面：失败时 value 里只有 error，没有 goal。把它当"清空"会让一次
  // 修订号冲突把徽章抹掉，用户看到的反而是"目标消失了"。
  const outcome = payload.outcome
  if (!outcome || outcome.is_error) return undefined
  return parseGoal((outcome.value as { goal?: JsonValue } | undefined)?.goal)
}

export function parseGoal(value: JsonValue | undefined): Goal | null | undefined {
  // `clear` 之后后端明确给 null：这是"确实没有目标"，必须和"不知道"区分开。
  if (value === null) return null
  if (!value || typeof value !== 'object' || Array.isArray(value)) return undefined
  const raw = value as Record<string, JsonValue>
  const { id, objective, phase } = raw
  if (typeof id !== 'string' || typeof objective !== 'string') return undefined
  if (!PHASES.includes(phase as GoalPhase)) return undefined
  return {
    id,
    objective,
    phase: phase as GoalPhase,
    revision: typeof raw.revision === 'number' ? raw.revision : 1,
    rounds_started: typeof raw.rounds_started === 'number' ? raw.rounds_started : 0,
    max_rounds: typeof raw.max_rounds === 'number' ? raw.max_rounds : 0,
    blocker: typeof raw.blocker === 'string' ? raw.blocker : null,
    verification: parseVerification(raw.verification),
    acceptance: parseAcceptance(raw.acceptance),
    created_by: typeof raw.created_by === 'string' ? raw.created_by : undefined,
    created_at: typeof raw.created_at === 'string' ? raw.created_at : '',
    updated_at: typeof raw.updated_at === 'string' ? raw.updated_at : '',
  }
}

const VERIFICATION_STATES = new Set(['declared', 'verified', 'unverified'])
const ACCEPTANCE_KINDS = new Set([
  'file_exists',
  'file_equals',
  'file_contains',
  'command_exit_zero',
])

function asObject(value: JsonValue | undefined): Record<string, JsonValue> | null {
  if (!value || typeof value !== 'object' || Array.isArray(value)) return null
  return value as Record<string, JsonValue>
}

/**
 * 流式 `update_goal` 结果里也带 verification / acceptance。
 *
 * 早先这里只取了基础字段，于是一次工具调用之后界面上的验收条件与核验状态
 * 会"凭空消失"（直到刷新重新拉详情才回来）——流式与历史看到的不一致。
 */
function parseVerification(value: JsonValue | undefined): GoalVerification | null {
  const raw = asObject(value)
  if (!raw) return null
  const state = typeof raw.state === 'string' ? raw.state : ''
  if (!VERIFICATION_STATES.has(state)) return null
  return {
    state: state as GoalVerification['state'],
    reason: typeof raw.reason === 'string' ? raw.reason : '',
    checked_at: typeof raw.checked_at === 'string' ? raw.checked_at : '',
    evidence: Array.isArray(raw.evidence)
      ? raw.evidence.filter((entry): entry is string => typeof entry === 'string')
      : [],
    source: typeof raw.source === 'string' ? raw.source : 'program',
    confirmed_goal_id: typeof raw.confirmed_goal_id === 'string' ? raw.confirmed_goal_id : null,
    confirmed_revision: typeof raw.confirmed_revision === 'number' ? raw.confirmed_revision : null,
  }
}

/** 验收条件（最多 20 条，与后端一致）：字段不合法的那条丢弃，不让一条坏数据拖垮整个对象。 */
export function parseConditions(value: JsonValue | undefined): AcceptanceCondition[] {
  if (!Array.isArray(value)) return []
  const conditions: AcceptanceCondition[] = []
  for (const entry of value) {
    const raw = asObject(entry)
    if (!raw) continue
    const kind = typeof raw.kind === 'string' ? raw.kind : ''
    const path = typeof raw.path === 'string' ? raw.path : ''
    if (!ACCEPTANCE_KINDS.has(kind) || !path) continue
    const condition: AcceptanceCondition = {
      kind: kind as AcceptanceCondition['kind'],
      path,
      value: typeof raw.value === 'string' ? raw.value : null,
    }
    if (kind === 'command_exit_zero') {
      condition.command = typeof raw.command === 'string' ? raw.command : null
      condition.timeout_s = typeof raw.timeout_s === 'number' ? raw.timeout_s : null
    }
    conditions.push(condition)
  }
  return conditions
}

function parseAcceptance(value: JsonValue | undefined): GoalAcceptance | null {
  const raw = asObject(value)
  if (!raw) return null
  return {
    conditions: parseConditions(raw.conditions),
    source: typeof raw.source === 'string' ? raw.source : '',
    version: typeof raw.version === 'number' ? raw.version : 1,
    note: typeof raw.note === 'string' ? raw.note : null,
    created_at: typeof raw.created_at === 'string' ? raw.created_at : undefined,
    updated_at: typeof raw.updated_at === 'string' ? raw.updated_at : undefined,
  }
}

export type EffectiveVerificationState = 'verified' | 'unverified' | 'declared'

/**
 * 统一核验结论（GoalBar / 任务中心 / 检视面板共用同一份推导，避免三处各说各话）。
 *
 * 两个后端事实源要合起来看：
 *   - `goal.verification`：落盘的核验结论（driver 路径会写 verified/unverified，
 *     前台模型声明完成只会写 declared）；
 *   - `task` 投影：`GET /sessions/{id}` 的 assess_task 按当前工作区**实时**核验，
 *     `status=complete` 且 `completion_verified=true` 即已通过（即使 verify 事件
 *     尚未落盘）。
 * 只有以上任一明确判定 verified 才显示已核验；仅有模型 complete 声明一律是待核验；
 * 明确判定不通过则显示未通过核验。
 */
export interface VerificationSummary {
  state: EffectiveVerificationState
  label: string
  source: string
  reason: string
  evidence: string[]
  checkedAt: string
  /** true = 结论来自 task 投影的实时核验（goal.verification 尚未落盘 verify）。 */
  live: boolean
}

const VERIFICATION_LABEL: Record<EffectiveVerificationState, string> = {
  verified: '已完成（已核验）',
  unverified: '已声明完成（未通过核验）',
  declared: '已声明完成（待核验）',
}

export function verificationSummary(
  goal: Goal | null | undefined,
  task?: TaskProjection | null,
): VerificationSummary | null {
  if (!goal) return null
  const v = goal.verification ?? null
  const proj = task ?? null
  const base = {
    source: v?.source ?? 'program',
    evidence: v?.evidence ?? [],
    checkedAt: v?.checked_at ?? '',
  }

  if (v?.state === 'verified') {
    return {
      ...base,
      state: 'verified',
      label: VERIFICATION_LABEL.verified,
      reason: v.reason || (proj?.status === 'complete' ? proj.reason ?? '' : ''),
      live: false,
    }
  }

  if (goal.phase !== 'complete') {
    // 非 complete 目标上残留的旧核验（例如修订后未清空的旧记录）：如实透传，不升级。
    if (!v) return null
    return {
      ...base,
      state: v.state,
      label: VERIFICATION_LABEL[v.state],
      reason: v.reason,
      live: false,
    }
  }

  const liveVerified =
    proj?.status === 'complete' && proj.completion_verified === true
  if (liveVerified) {
    return {
      ...base,
      state: 'verified',
      label: VERIFICATION_LABEL.verified,
      reason: proj.reason || v?.reason || '',
      // 走到这里说明落盘的 verification 不是 verified（前面已提前返回）→ 结论来自实时投影。
      live: true,
    }
  }

  // 任务投影已经是 complete 但 `completion_verified` 不是 true（false 或缺失）：一律按未通过核验处理，
  // 与任务中心 `deriveTaskStatus` 的判定保持一致——绝不把「只是声明完成」显示成待核验/已验证。
  const failed =
    v?.state === 'unverified' ||
    proj?.status === 'unverified' ||
    proj?.completion_verified === false ||
    (proj?.status === 'complete' && proj.completion_verified !== true)
  if (failed) {
    return {
      ...base,
      state: 'unverified',
      label: VERIFICATION_LABEL.unverified,
      reason:
        (proj?.status === 'unverified' || proj?.status === 'complete'
          ? proj.reason
          : null) ||
        v?.reason ||
        proj?.reason ||
        '完成声明尚未通过核验',
      live: false,
    }
  }

  return {
    ...base,
    state: 'declared',
    label: VERIFICATION_LABEL.declared,
    reason: v?.reason || proj?.reason || '完成声明尚未核验',
    live: false,
  }
}

export function verificationSourceLabel(source: string): string {
  return source === 'manual' ? '人工确认' : '程序核验'
}

/**
 * 目标相位的界面标签。
 *
 * `complete` 只是模型/入口**声明**完成：没通过核验时必须显式区分「待核验」与
 * 「未通过核验」，否则"已声明完成"和"核验通过"在界面上一模一样，正好抹掉了
 * 后端刻意区分的那条线。判定权仍在后端，这里只换文案。
 */
export function goalPhaseLabel(goal: Goal, task?: TaskProjection | null): string {
  if (goal.phase !== 'complete') return PHASE_LABEL[goal.phase]
  return verificationSummary(goal, task)?.label ?? VERIFICATION_LABEL.declared
}

/** 验收条件的一行可读描述（列表与预览共用）。 */
export function conditionText(condition: AcceptanceCondition): string {
  if (condition.kind === 'file_exists') return `文件存在：${condition.path}`
  if (condition.kind === 'file_equals') return `${condition.path} 等于 ${JSON.stringify(condition.value ?? '')}`
  if (condition.kind === 'command_exit_zero') {
    const timeout = condition.timeout_s ?? 120
    return `命令退出码为 0：${condition.command ?? ''}（cwd ${condition.path || '.'}，超时 ${timeout}s）`
  }
  return `${condition.path} 包含 ${JSON.stringify(condition.value ?? '')}`
}
