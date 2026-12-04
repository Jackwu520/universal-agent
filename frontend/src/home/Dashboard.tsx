import type { Entity, HomeSnapshot } from '../lib/homeTypes'

/** 首页概览：环境 + 设备统计 + 快捷设备卡。全部来自快照，不硬编码设备。 */

interface Props {
  snapshot: HomeSnapshot
  onOpenDevice: (entityId: string) => void
}

export function Dashboard({ snapshot, onOpenDevice }: Props) {
  const entities = snapshot.entities
  const sensors = entities.filter((e) => e.type === 'sensor')
  const lights = entities.filter((e) => e.type === 'light')
  const online = entities.filter((e) => e.state.available).length
  const offline = entities.length - online

  const primarySensor = sensors.find((e) => e.state.available) ?? sensors[0] ?? null
  const sensorAt = primarySensor ? snapshot.updated_at[primarySensor.entity_id] : undefined

  return (
    <div className="home__grid">
      <section className="card card--span2">
        <h3 className="card__title">环境概览</h3>
        {primarySensor ? (
          <div className="env-row">
            <EnvValue
              label="温度"
              value={primarySensor.state.temperature}
              unit="°C"
              available={primarySensor.state.available}
            />
            <EnvValue
              label="湿度"
              value={primarySensor.state.humidity}
              unit="%RH"
              available={primarySensor.state.available}
            />
            <div className="env-meta">
              <span className="badge badge--sensor">{primarySensor.name}</span>
              <StatusBadge available={primarySensor.state.available} />
              <span className="small muted">{formatTime(sensorAt)}</span>
            </div>
          </div>
        ) : (
          <p className="muted">未发现传感器实体</p>
        )}
      </section>

      <section className="card">
        <h3 className="card__title">设备统计</h3>
        <div className="stat-grid">
          <Stat label="灯具" value={lights.length} />
          <Stat label="传感器" value={sensors.length} />
          <Stat label="在线" value={online} tone="ok" />
          <Stat label="离线" value={offline} tone={offline > 0 ? 'warn' : undefined} />
        </div>
      </section>

      <section className="card card--span3">
        <h3 className="card__title">设备</h3>
        <div className="device-cards">
          {entities.map((entity) => (
            <button
              key={entity.entity_id}
              type="button"
              className={`device-card device-card--${entity.type}${
                entity.state.available ? '' : ' device-card--offline'
              }`}
              onClick={() => onOpenDevice(entity.entity_id)}
            >
              <span className="device-card__icon">{iconFor(entity)}</span>
              <span className="device-card__name">{entity.name}</span>
              <span className="small muted">{describe(entity)}</span>
              <StatusBadge available={entity.state.available} />
            </button>
          ))}
          {entities.length === 0 && (
            <p className="muted">还没有任何设备上报状态。请确认 ESP32 固件已启动。</p>
          )}
        </div>
      </section>
    </div>
  )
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

export function StatusBadge({ available }: { available: boolean }) {
  return available ? (
    <span className="badge badge--ok">在线</span>
  ) : (
    <span className="badge badge--off">离线</span>
  )
}

export function formatTime(unixSeconds?: number | null): string {
  if (unixSeconds == null || unixSeconds <= 0) return '时间未知'
  return new Date(unixSeconds * 1000).toLocaleTimeString('zh-CN', { hour12: false })
}

function EnvValue({
  label,
  value,
  unit,
  available,
}: {
  label: string
  value: number | null | undefined
  unit: string
  available: boolean
}) {
  if (value == null) {
    return (
      <div className="env-value">
        <span className="env-value__num">--</span>
        <span className="small muted">
          {label}（{available ? '暂无读数' : '不可用'}）
        </span>
      </div>
    )
  }
  return (
    <div className="env-value">
      <span className="env-value__num">
        {value.toFixed(1)}
        <span className="env-value__unit">{unit}</span>
      </span>
      <span className="small muted">{label}</span>
    </div>
  )
}

function Stat({ label, value, tone }: { label: string; value: number; tone?: 'ok' | 'warn' }) {
  return (
    <div className={`stat${tone ? ` stat--${tone}` : ''}`}>
      <b>{value}</b>
      <span className="small muted">{label}</span>
    </div>
  )
}
