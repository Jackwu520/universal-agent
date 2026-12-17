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

import type { Goal, GoalPhase, JsonValue, StreamFrame } from '../contracts/types'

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
    created_at: typeof raw.created_at === 'string' ? raw.created_at : '',
    updated_at: typeof raw.updated_at === 'string' ? raw.updated_at : '',
  }
}
