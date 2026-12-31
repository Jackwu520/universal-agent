/**
 * Virtual Home 的统一请求层。
 *
 * 只有两个入口：`homeApi.*`（HTTP）和 `subscribeHome`（SSE 订阅）。
 * 组件不直接 fetch，也不直接接触 MQTT——浏览器到 broker 没有任何通路，
 * 设备状态唯一来源是后端 Home World 的缓存快照。
 */

import { request } from '../../core/api/request'
export { ApiError } from '../../core/api/request'
import type {
  Entity,
  HomeActionName,
  HomeActionResponse,
  HomeSnapshot,
  HomeStatus,
} from './homeTypes'

export const homeApi = {
  entities: () => request<HomeSnapshot>('/api/home/entities'),
  entity: (entityId: string) =>
    request<Entity>(`/api/home/entities/${encodeURIComponent(entityId)}`),
  status: () => request<HomeStatus>('/api/home/status'),
  action: (entityId: string, action: HomeActionName, parameters: Record<string, unknown> = {}) =>
    request<HomeActionResponse>(`/api/home/entities/${encodeURIComponent(entityId)}/actions`, {
      method: 'POST',
      body: JSON.stringify({ action, parameters }),
    }),
}

export type ConnectionState = 'live' | 'polling' | 'down'

/**
 * 订阅实时快照。EventSource 断线会自动重连；重连期间由调用方决定是否轮询。
 * 返回取消函数。
 */
export function subscribeHome(
  onSnapshot: (snapshot: HomeSnapshot) => void,
  onState: (state: ConnectionState) => void,
): () => void {
  let source: EventSource
  try {
    source = new EventSource('/api/home/stream')
  } catch {
    onState('polling')
    return () => undefined
  }
  source.onopen = () => onState('live')
  source.onerror = () => onState('polling')
  source.onmessage = (event: MessageEvent<string>) => {
    try {
      const frame = JSON.parse(event.data) as { type: string; data: HomeSnapshot }
      if (frame.type === 'snapshot') {
        onState('live')
        onSnapshot(frame.data)
      }
    } catch {
      // 一帧坏消息不至于让订阅失效，跳过即可。
    }
  }
  return () => source.close()
}
