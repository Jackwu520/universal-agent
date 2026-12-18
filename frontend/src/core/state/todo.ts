/**
 * 计划的两种来源，收敛成一个数组。
 *
 * 历史（`GET /sessions/{id}` 的 `todos`）与流式（`agent/tool-finish` 里的
 * `outcome.value.todos`）形状不同：前者是后端投影过的干净列表，后者是工具原始
 * payload。放在这里统一，App 里就只需要 `setTodos(next)` 一行。
 *
 * 为什么不从 `tool/result` 事件里扫：那要求每个读日志的人都先知道
 * "去找 name === todo_write 的那条结果"，而 `todo/update` 事件和 `/sessions`
 * 的 `todos` 字段已经把这份知识收在了一处。
 */

import type { JsonValue, StreamFrame, Todo, TodoStatus } from '../contracts/types'

const STATUSES: readonly TodoStatus[] = ['pending', 'in_progress', 'completed']

/** 工具执行完 → 新计划。不是 todo_write、失败了、或值不合法时返回 null（保持原状）。 */
export function todosFromFrame(frame: StreamFrame): Todo[] | null {
  if (frame.type !== 'agent/tool-finish') return null
  const payload = frame.data as { name?: unknown; outcome?: { is_error?: unknown; value?: JsonValue } }
  if (payload.name !== 'todo_write') return null
  const outcome = payload.outcome
  if (!outcome || outcome.is_error) return null
  return parseTodos(outcome.value)
}

export function parseTodos(value: JsonValue | undefined): Todo[] | null {
  if (!value || typeof value !== 'object' || Array.isArray(value)) return null
  const raw = (value as { todos?: JsonValue }).todos
  if (!Array.isArray(raw)) return null
  const todos: Todo[] = []
  for (const item of raw) {
    if (!item || typeof item !== 'object' || Array.isArray(item)) return null
    const { content, status } = item as { content?: JsonValue; status?: JsonValue }
    if (typeof content !== 'string' || !STATUSES.includes(status as TodoStatus)) return null
    todos.push({ content, status: status as TodoStatus })
  }
  return todos
}

export function progress(todos: Todo[]): { done: number; total: number } {
  return {
    done: todos.filter((item) => item.status === 'completed').length,
    total: todos.length,
  }
}
