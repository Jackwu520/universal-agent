/**
 * Virtual Home 的数据类型。
 *
 * 与后端一一对应：Entity / EntityState 对齐
 * `src/universal_agent/worlds/home/model.py`，快照对齐 `/api/home/entities` 的响应。
 * 前端不发明字段——后端没有的东西，这里也没有。
 */

export type EntityType = 'light' | 'lock' | 'sensor'

export interface EntityState {
  power?: 'on' | 'off' | null
  brightness?: number | null
  locked?: boolean | null
  temperature?: number | null
  humidity?: number | null
  available: boolean
}

export interface Entity {
  entity_id: string
  type: EntityType
  name: string
  metadata: Record<string, string>
  state: EntityState
  /** 最后一次回报状态的 Unix 秒；后端不支持时缺省。 */
  updated_at?: number | null
}

export interface HomeSnapshot {
  revision: number
  entities: Entity[]
  /** entity_id → 最后回报的 Unix 秒。 */
  updated_at: Record<string, number>
}

export interface HomeStatusEntity {
  entity_id: string
  type: EntityType
  name: string
  available: boolean
}

export interface HomeStatus {
  home_world: { enabled: boolean; kind: string }
  /** true/false 是真实检测结果；null 表示无法检测，页面必须显示"未知"。 */
  mqtt_connected: boolean | null
  revision: number
  counts: Record<string, number>
  online: number
  total: number
  entities: HomeStatusEntity[]
}

export type HomeActionName = 'turn_on' | 'turn_off' | 'set_brightness'

export interface HomeActionResponse {
  action: HomeActionName
  status: 'succeeded'
  entity: Entity
}

export interface HomeErrorBody {
  detail?: string
}
