/**
 * 待审批项的元信息补齐。
 *
 * 后端 `GET /sessions/{id}/approvals` 只返回 {tool_call_id, tool, danger, reason, arguments}，
 * 不含 `must_confirm`（重放守卫 / always_confirm / 后台执行守卫要求逐次确认）。
 * 该字段在会话事件 `approval/asked` 里是权威落盘的——前端从详情事件里取出它，
 * 用于：
 *   1. 禁止“全自动档位”自动批准 must_confirm 的请求（E2E-02）；
 *   2. 审批弹窗对 must_confirm 隐藏“本会话全部允许”（该按钮只扩大权限档位，
 *      后端仍会逐次询问，留着按钮只会误导用户）。
 *
 * 取不到对应事件时返回 false（保守不宣称它必须确认），弹窗仍会展示服务端原因。
 */

import type { ApprovalRequest, SessionEvent } from '../contracts/types'

/** 从事件日志提取 tool_call_id → must_confirm（同一 call 以最后一次 asked 为准）。 */
export function approvalMetaFromEvents(events: SessionEvent[]): Map<string, boolean> {
  const meta = new Map<string, boolean>()
  for (const event of events) {
    if (event.type !== 'approval/asked') continue
    const callId = typeof event.data.tool_call_id === 'string' ? event.data.tool_call_id : ''
    if (!callId) continue
    meta.set(callId, event.data.must_confirm === true)
  }
  return meta
}

/** 用事件元信息补齐待审批列表；缺元信息的项不臆造 must_confirm。 */
export function enrichApprovals(
  list: ApprovalRequest[],
  meta: Map<string, boolean>,
): ApprovalRequest[] {
  return list.map((item) => {
    const known = meta.get(item.tool_call_id)
    if (known === undefined) return item
    return { ...item, must_confirm: known }
  })
}
