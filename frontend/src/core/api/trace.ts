import type { LlmTraceDetail } from '../contracts/types'
import { api } from './client'

/** 取会话最近一次（或指定轮次最近一次）模型请求详情；无记录返回 null，错误由调用方处理。 */
export async function latestTraceDetail(
  sessionId: string,
  { turnId }: { turnId?: number | null } = {},
): Promise<LlmTraceDetail | null> {
  const list = await api.llmTraceRequests({
    session_id: sessionId,
    ...(turnId && turnId > 0 ? { turn_id: turnId } : {}),
    limit: 1,
  })
  const latest = list?.items?.[0]
  return latest ? api.llmTraceDetail(latest.request_id) : null
}
