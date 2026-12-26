/**
 * 轻量类型守卫：把事件/结果里的 unknown-ish 字段收成前端要的形状。
 * 只做 `typeof` 判断，不做 trim / 取整等改写——调用方看到的永远是原值或空值。
 */

import type { JsonValue } from '../core/contracts/types'

/** 是字符串就原样返回，否则当空串。 */
export function asString(raw: JsonValue | undefined): string {
  return typeof raw === 'string' ? raw : ''
}

/** 是数字就原样返回，否则当没有（null）。 */
export function asNumber(raw: JsonValue | undefined): number | null {
  return typeof raw === 'number' ? raw : null
}
