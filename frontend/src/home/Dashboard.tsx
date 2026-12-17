import { useState } from 'react'

import { homeApi } from '../lib/homeApi'
import type { Entity, HomeSnapshot } from '../lib/homeTypes'
import { Icon } from '../components/Icon'
import { describe, explainHomeError, formatTime, iconFor, roomLabel } from './shared'
import { Sparkline } from './Sparkline'
import type { Sample } from './useSamples'

/**
 * 家里首页：一屏按「生活」的顺序排下来——
 * 室内环境（大数字 + 曲线）→ 今天（四个生活数字）→ 常用设备（点一下就开关）→ 全部设备表。
 * 只放生活信息，不放步数 / token 这类工程数字；工程性的系统状态收在页面底部的折叠里。
 */

interface Props {
  snapshot: HomeSnapshot
  samples: Sample[]
  onOpenDevice: (entityId: string) => void
  onRefresh: () => void
}

export function Dashboard({ snapshot, samples, onOpenDevice, onRefresh }: Props) {
  const entities = snapshot.entities
  const sensors = entities.filter((e) => e.type === 'sensor')
  const lights = entities.filter((e) => e.type === 'light')
  const locks = entities.filter((e) => e.type === 'lock')
  const online = entities.filter((e) => e.state.available).length
  const offline = entities.length - online
  const lightsOn = lights.filter((e) => e.state.power === 'on').length
  const lockedCount = locks.filter((e) => e.state.locked).length
  const locksLabel =
    locks.length === 0
      ? '—'
      : locks.length === 1
        ? locks[0].state.locked
          ? '已上锁'
          : '未上锁'
        : `${lockedCount}/${locks.length} 已锁`

  // 优先用在线且有读数的传感器；离线时保留它，让"离线"这件事被看见。
  const primarySensor =
    sensors.find(
      (e) =>
        e.state.available && (e.state.temperature != null || e.state.humidity != null),
    ) ??
    sensors.find((e) => e.state.available) ??
    sensors[0] ??
    null
  const sensorAt = primarySensor ? snapshot.updated_at[primarySensor.entity_id] : undefined

  return (
    <div className="home__grid">
      <section className="card home-env">
        <header className="home-card__head">
          <h3 className="home-card__title">室内环境</h3>
          <span className="home-card__meta">页面打开以来的采样</span>
        </header>
        {primarySensor ? (
          <>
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
                unit="%"
                available={primarySensor.state.available}
              />
              <div className="env-meta">
                <span className="badge badge--sensor">{primarySensor.name}</span>
                <StatusBadge available={primarySensor.state.available} />
                <span className="small muted">更新 {formatTime(sensorAt)}</span>
              </div>
            </div>
            {samples.length >= 2 ? (
              <Sparkline samples={samples} />
            ) : (
              <p className="muted small home-env__empty">正在积累曲线，再等一次快照…</p>
            )}
          </>
        ) : (
          <p className="muted">未发现传感器实体</p>
        )}
      </section>

      <section className="card home-today">
        <header className="home-card__head">
          <h3 className="home-card__title">今天</h3>
          <span className="home-card__meta">
            {online} 台在线 / {entities.length} 台设备
          </span>
        </header>
        <dl className="home-mini">
          <div>
            <dt>在线设备</dt>
            <dd>{online}</dd>
          </div>
          <div>
            <dt>离线设备</dt>
            <dd className={offline > 0 ? 'is-warn' : undefined}>{offline}</dd>
          </div>
          <div>
            <dt>亮着的灯</dt>
            <dd>
              {lightsOn}
              <small> / {lights.length}</small>
            </dd>
          </div>
          <div>
            <dt>门锁</dt>
            <dd className="home-mini__text">{locksLabel}</dd>
          </div>
        </dl>
      </section>

      <section className="card home-switch">
        <header className="home-card__head">
          <h3 className="home-card__title">常用设备</h3>
          <span className="home-card__meta">点一下直接开关，点右侧箭头看详情</span>
        </header>
        {lights.length === 0 ? (
          <p className="muted small">还没有可开关的灯具上报。</p>
        ) : (
          <div className="lswitch-list">
            {lights.map((light) => (
              <LightSwitch
                key={light.entity_id}
                entity={light}
                onOpen={() => onOpenDevice(light.entity_id)}
                onChanged={onRefresh}
              />
            ))}
          </div>
        )}
      </section>

      <section className="card home-all">
        <header className="home-card__head">
          <h3 className="home-card__title">全部设备</h3>
          <span className="home-card__meta">点一行打开详情与控制</span>
        </header>
        {entities.length === 0 ? (
          <p className="muted">还没有任何设备上报状态。请确认 ESP32 固件已启动。</p>
        ) : (
          <div className="device-table-wrap">
            <table className="device-table">
              <thead>
                <tr>
                  <th>设备</th>
                  <th>实体</th>
                  <th>状态</th>
                  <th>房间</th>
                  <th>更新</th>
                </tr>
              </thead>
              <tbody>
                {entities.map((entity) => (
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
                    <td>{entity.metadata.room ? roomLabel(entity.metadata.room) : '—'}</td>
                    <td className="small muted">
                      {formatTime(snapshot.updated_at[entity.entity_id])}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </section>
    </div>
  )
}

/**
 * 常用设备里的一盏灯：整块就是一个开关（role="switch"），右侧另设详情箭头。
 * 显示的是设备回报后的快照状态，不是点击后的乐观回显；失败按状态码给人话。
 */
function LightSwitch({
  entity,
  onOpen,
  onChanged,
}: {
  entity: Entity
  onOpen: () => void
  onChanged: () => void
}) {
  const [pending, setPending] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const on = entity.state.power === 'on'
  const available = entity.state.available

  const toggle = async () => {
    if (pending || !available) return
    setPending(true)
    setError(null)
    try {
      await homeApi.action(entity.entity_id, on ? 'turn_off' : 'turn_on')
      onChanged()
    } catch (err) {
      setError(explainHomeError(err))
    } finally {
      setPending(false)
    }
  }

  return (
    <div
      className={`lswitch${on ? ' is-on' : ''}${available ? '' : ' is-off'}${
        pending ? ' is-busy' : ''
      }`}
    >
      <button
        type="button"
        className="lswitch__tap"
        role="switch"
        aria-checked={on}
        aria-label={`${entity.name} 开关`}
        disabled={pending || !available}
        onClick={() => void toggle()}
      >
        <span className="lswitch__name">{entity.name}</span>
        <span className="lswitch__state">
          {pending ? '…' : !available ? '离线' : on ? '开' : '关'}
        </span>
      </button>
      <button
        type="button"
        className="lswitch__more"
        onClick={onOpen}
        title={`查看 ${entity.name} 详情`}
        aria-label={`查看 ${entity.name} 详情`}
      >
        <Icon name="chevronRight" size={14} />
      </button>
      {error && (
        <p className="lswitch__err" role="alert">
          {error}
        </p>
      )}
    </div>
  )
}

function StatusBadge({ available }: { available: boolean }) {
  return available ? (
    <span className="badge badge--ok">在线</span>
  ) : (
    <span className="badge badge--off">离线</span>
  )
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
