import { ApiError } from '../lib/homeApi'
import type { Entity } from '../lib/homeTypes'

/** 家里各组件共用的小工具：展示文案、房间名、时间格式、错误翻译。 */

const ROOM_LABEL: Record<string, string> = {
  living_room: '客厅',
  bedroom: '主卧',
  kitchen: '厨房',
  entrance: '玄关',
  study: '书房',
  bathroom: '卫生间',
  balcony: '阳台',
  dining_room: '餐厅',
}

export function roomLabel(room: string | undefined): string {
  if (!room) return ''
  return ROOM_LABEL[room] ?? room
}

export function iconFor(entity: Entity): string {
  if (entity.type === 'light') return entity.state.power === 'on' ? '💡' : '🌙'
  if (entity.type === 'sensor') return '🌡️'
  return entity.state.locked ? '🔒' : '🔓'
}

export function describe(entity: Entity): string {
  if (entity.state.available === false) return '最后已知状态'
  if (entity.type === 'light') {
    const power = entity.state.power === 'on' ? '开启' : '关闭'
    return entity.state.brightness != null ? `${power} · ${entity.state.brightness}%` : power
  }
  if (entity.type === 'sensor') {
    const t = entity.state.temperature
    const h = entity.state.humidity
    if (t == null && h == null) return '暂无读数'
    return `${t != null ? `${t.toFixed(1)}°C` : ''}${t != null && h != null ? ' / ' : ''}${
      h != null ? `${h.toFixed(1)}%RH` : ''
    }`
  }
  return entity.state.locked ? '已上锁' : '未上锁'
}

export function formatTime(unixSeconds?: number | null): string {
  if (unixSeconds == null || unixSeconds <= 0) return '时间未知'
  return new Date(unixSeconds * 1000).toLocaleTimeString('zh-CN', { hour12: false })
}

/** HTTP 状态 → 人话。分类来自世界层，前端只翻译不猜测。 */
export function explainHomeError(err: unknown): string {
  if (err instanceof ApiError) {
    if (err.status === 504) return '设备没有回应（命令可能已送达但未执行），请稍后重试'
    if (err.status === 502) return '无法连接设备链路（broker 或设备不可达）'
    if (err.status === 404) return '实体不存在（可能刚离线未上报）'
    if (err.status === 409) return '命令未被接受'
    if (err.status === 405) return '该设备不接受此操作'
    return err.message
  }
  return err instanceof Error ? err.message : String(err)
}
