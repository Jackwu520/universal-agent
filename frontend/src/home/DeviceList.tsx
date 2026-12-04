import type { Entity, HomeSnapshot } from '../lib/homeTypes'
import { describe, formatTime, iconFor, StatusBadge } from './Dashboard'

/** 设备列表：按类型分组。分组由实体的 type 决定，不是由页面决定——
 * 后端出现新实体类型时，未知类型也会落入"其他"组展示，不会消失。 */

interface Props {
  snapshot: HomeSnapshot
  onOpenDevice: (entityId: string) => void
}

const GROUPS: Array<{ type: string; title: string }> = [
  { type: 'light', title: '灯具' },
  { type: 'sensor', title: '环境传感器' },
  { type: 'lock', title: '门锁' },
]

export function DeviceList({ snapshot, onOpenDevice }: Props) {
  const byType = new Map<string, Entity[]>()
  for (const entity of snapshot.entities) {
    const bucket = byType.get(entity.type) ?? []
    bucket.push(entity)
    byType.set(entity.type, bucket)
  }
  const knownTypes = new Set(GROUPS.map((g) => g.type))
  const others = [...byType.keys()].filter((t) => !knownTypes.has(t))

  return (
    <div className="device-groups">
      {GROUPS.map((group) => {
        const items = byType.get(group.type) ?? []
        return (
          <section className="card" key={group.type}>
            <h3 className="card__title">
              {group.title} <span className="muted small">（{items.length}）</span>
            </h3>
            {items.length === 0 ? (
              <p className="muted small">暂无此类实体</p>
            ) : (
              <table className="device-table">
                <thead>
                  <tr>
                    <th>设备</th>
                    <th>Entity ID</th>
                    <th>状态</th>
                    <th>房间</th>
                    <th>更新时间</th>
                  </tr>
                </thead>
                <tbody>
                  {items.map((entity) => (
                    <tr
                      key={entity.entity_id}
                      className={entity.state.available ? '' : 'row--offline'}
                      onClick={() => onOpenDevice(entity.entity_id)}
                    >
                      <td>
                        <span className="device-table__icon">{iconFor(entity)}</span>
                        {entity.name}
                      </td>
                      <td className="mono">{entity.entity_id}</td>
                      <td>
                        <StatusBadge available={entity.state.available} />
                        <span className="device-table__desc">{describe(entity)}</span>
                      </td>
                      <td>{entity.metadata.room ?? '—'}</td>
                      <td className="small muted">
                        {formatTime(snapshot.updated_at[entity.entity_id])}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            )}
          </section>
        )
      })}
      {others.map((type) => (
        <section className="card" key={type}>
          <h3 className="card__title">
            {type} <span className="muted small">（{(byType.get(type) ?? []).length}）</span>
          </h3>
          <p className="muted small">该类型暂无专用展示组件，点击查看原始状态。</p>
        </section>
      ))}
      {snapshot.entities.length === 0 && (
        <section className="card">
          <p className="muted">还没有任何设备上报状态。</p>
        </section>
      )}
    </div>
  )
}
