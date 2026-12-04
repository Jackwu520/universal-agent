import type { Entity, HomeSnapshot, HomeStatus } from '../lib/homeTypes'
import { Sparkline } from './Sparkline'
import type { Sample } from './useSamples'

/** 首页概览：环境 + 设备统计 + 设备卡 + 趋势 + 系统摘要。
 * 全部来自快照与系统状态，不硬编码设备；两行两列配比，避免右侧留大片空白。 */

interface Props {
  snapshot: HomeSnapshot
  status: HomeStatus | null
  statusError: string | null
  samples: Sample[]
  onOpenDevice: (entityId: string) => void
  onOpenSystem: () => void
}

export function Dashboard({
  snapshot,
  status,
  statusError,
  samples,
  onOpenDevice,
  onOpenSystem,
}: Props) {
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

      <section className="card card--span2">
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

      <section className="card">
        <h3 className="card__title">
          <span>系统状态</span>
          <button type="button" className="card__more" onClick={onOpenSystem}>
            详情 →
          </button>
        </h3>
        {statusError ? (
          <p className="feedback feedback--bad">探测失败：{statusError}</p>
        ) : status === null ? (
          <p className="muted">正在检测…</p>
        ) : (
          <ul className="kv">
            <li>
              <span className="small muted">MQTT Broker</span>
              {status.mqtt_connected === null ? (
                <span className="badge badge--unknown">未知</span>
              ) : (
                <span className={`badge ${status.mqtt_connected ? 'badge--ok' : 'badge--off'}`}>
                  {status.mqtt_connected ? '已连接' : '未连接'}
                </span>
              )}
            </li>
            <li>
              <span className="small muted">Home World</span>
              <span className="badge badge--ok">{status.home_world.kind}</span>
            </li>
            <li>
              <span className="small muted">实体总数</span>
              <b>{status.total}</b>
            </li>
            <li>
              <span className="small muted">快照 revision</span>
              <b>{status.revision}</b>
            </li>
          </ul>
        )}
      </section>

      <section className="card card--span3">
        <h3 className="card__title">
          温湿度趋势
          <span className="small muted">本次页面打开以来的采样（后端暂无历史数据存储）</span>
        </h3>
        {samples.length < 2 ? (
          <p className="muted">采样不足两条，等待下一次快照…</p>
        ) : (
          <Sparkline samples={samples} />
        )}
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
