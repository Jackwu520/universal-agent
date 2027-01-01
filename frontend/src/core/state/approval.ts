/**
 * 待审批项的元信息补齐。
 *
 * 当前待办接口的明确字段优先。仅为旧接口从 approval/asked 补齐缺失字段，
 * 不把缺值当作 false，也不允许历史快照覆盖当前的逐次确认要求。
 */

import type { ApprovalRecordView, ApprovalRequest, ApprovalStatus, SessionEvent } from '../contracts/types'

const STATUS_LABELS: Record<ApprovalStatus, string> = {
  pending: '仍待审批', approved: '已批准', rejected: '已拒绝', expired: '已过期', cancelled: '已取消', consumed: '已领取批准凭据',
}

export type ApprovalRef = Pick<ApprovalRecordView,
  'id' | 'session_id' | 'task_id' | 'version' | 'tool' | 'tool_call_id' | 'requested_at' | 'timeout_at' | 'schedule_trigger_id'>
export type ApprovalCheck = { target: ApprovalRef; phase: 'saving' | 'checking' | 'unknown' }

export function approvalStatusLabel(status: ApprovalStatus) {
  return STATUS_LABELS[status]
}

const nonEmpty = (value: unknown): value is string => typeof value === 'string' && value.trim().length > 0
const validTime = (value: unknown): value is string => nonEmpty(value) && Number.isFinite(Date.parse(value))

export function isRecordApproval(item: ApprovalRequest): item is ApprovalRecordView {
  return nonEmpty(item.id) && nonEmpty(item.session_id) && Number.isSafeInteger(item.version) && (item.version ?? 0) > 0 &&
    validTime(item.server_now) && typeof item.status === 'string' && Object.hasOwn(STATUS_LABELS, item.status) &&
    nonEmpty(item.tool) && nonEmpty(item.tool_call_id) && nonEmpty(item.danger) && typeof item.reason === 'string' &&
    !!item.arguments && typeof item.arguments === 'object' && !Array.isArray(item.arguments) &&
    (item.task_id == null || nonEmpty(item.task_id)) && (item.risk == null || nonEmpty(item.risk)) &&
    (item.source_member == null || typeof item.source_member === 'string') &&
    (item.schedule_trigger_id == null || (nonEmpty(item.schedule_trigger_id) && item.must_confirm === true &&
      item.rememberable === false && item.task_id == null)) &&
    (item.execution_root == null || typeof item.execution_root === 'string') &&
    validTime(item.requested_at) && (item.timeout_at === null || validTime(item.timeout_at))
}

export function approvalExpired(item: ApprovalRequest) {
  return item.timeout_at != null && (item.localDeadline ?? Date.parse(item.timeout_at)) <= Date.now()
}

/** 旧会话协议不具备版本和终态；半份现代记录绝不回退成按工具号写入。 */
export function readApprovalRows(rows: ApprovalRequest[], started: number, mode: 'session' | 'inbox' | 'exact', session?: string): ApprovalRequest[] {
  const invalid = '审批记录不完整，无法确认操作对象。请刷新或核对服务版本。'
  if (!Array.isArray(rows) || (mode === 'exact' && rows.length !== 1)) throw new Error(invalid)
  const seen = new Set<string>()
  return rows.map(item => {
    if (!item || typeof item !== 'object') throw new Error(invalid)
    if (mode === 'session' && !('version' in item || 'status' in item || 'server_now' in item ||
        'source_member' in item || 'execution_root' in item || 'schedule_trigger_id' in item)) {
      if (!nonEmpty(item.tool_call_id) || (item.timeout_at != null && !validTime(item.timeout_at))) throw new Error(invalid)
      // 无服务端时钟的旧协议仅用于提前撤下失效项，不能凭本地时间扩大授权。
      return { ...item, localDeadline: item.timeout_at ? Date.parse(item.timeout_at) : undefined }
    }
    if (!isRecordApproval(item) || seen.has(item.id) || (mode !== 'exact' && item.status !== 'pending') ||
      (mode === 'session' && (item.output_session ? item.output_session !== item.session_id : item.session_id !== session))) {
      throw new Error(invalid)
    }
    seen.add(item.id)
    const localDeadline = item.timeout_at ? started + Date.parse(item.timeout_at) - Date.parse(item.server_now) : undefined
    return { ...item, localDeadline }
  })
}

/** 旧事件没有授权记录 id。调用号重复时保留逐次确认，不能凭历史 false 扩权。 */
export function approvalMetaFromEvents(events: SessionEvent[]): Map<string, boolean> {
  const meta = new Map<string, boolean>()
  const seen = new Set<string>()
  for (const event of events) {
    if (event.type !== 'approval/asked') continue
    const callId = typeof event.data.tool_call_id === 'string' ? event.data.tool_call_id : ''
    if (!callId) continue
    const flag = event.data.must_confirm
    if (flag === true || (flag === false && !seen.has(callId))) meta.set(callId, flag)
    else meta.delete(callId)
    seen.add(callId)
  }
  return meta
}

export function needsLegacyMeta(item: ApprovalRequest): boolean {
  return item.must_confirm === undefined && !item.id && !item.approval_id && !item.output_session
}

/** 用事件元信息补齐待审批列表；缺元信息的项不臆造 must_confirm。 */
export function enrichApprovals(
  list: ApprovalRequest[],
  meta: Map<string, boolean>,
): ApprovalRequest[] {
  const counts = new Map<string, number>()
  for (const { tool_call_id: id } of list) counts.set(id, (counts.get(id) ?? 0) + 1)
  return list.map((item) => {
    if (!needsLegacyMeta(item) || counts.get(item.tool_call_id) !== 1) return item
    const known = meta.get(item.tool_call_id)
    if (known === undefined) return item
    return { ...item, must_confirm: known }
  })
}

/** 决定动作与弹窗共用同一套“本会话全部允许”条件。 */
export function canRememberApproval(request: ApprovalRequest): boolean {
  return request.schedule_trigger_id == null && request.tool !== 'delete_path' && request.must_confirm === false &&
    request.rememberable === true && request.rememberable_known !== false
}
