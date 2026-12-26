/**
 * `agent/tool-finish` 帧的公共取值：判断工具名是否命中目标白名单且执行成功，
 * 并取出 `outcome.value`。各状态模块只保留自己的解析与三态语义（undefined / null）。
 */

import type { JsonValue, StreamFrame } from '../contracts/types'

export interface ToolFinishValue {
  /** 是否为命中白名单且非错误的工具完成帧。 */
  matched: boolean
  /** 成功帧的 `outcome.value`；其余情况为 undefined。 */
  value: JsonValue | undefined
}

export function toolFinishValue(
  frame: StreamFrame,
  names: ReadonlySet<string>,
): ToolFinishValue {
  if (frame.type !== 'agent/tool-finish') return { matched: false, value: undefined }
  const payload = frame.data as {
    name?: unknown
    outcome?: { is_error?: unknown; value?: JsonValue }
  }
  const name = payload.name
  if (typeof name !== 'string' || !names.has(name)) return { matched: false, value: undefined }
  // 失败帧的 value 里只有 error，没有业务 payload；不能当作"清空"处理。
  const outcome = payload.outcome
  if (!outcome || outcome.is_error) return { matched: false, value: undefined }
  return { matched: true, value: outcome.value }
}
