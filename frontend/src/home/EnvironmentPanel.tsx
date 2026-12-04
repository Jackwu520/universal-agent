import type { HomeSnapshot } from '../lib/homeTypes'
import { formatTime } from './Dashboard'
import { Sparkline } from './Sparkline'
import { MAX_POINTS, type Sample } from './useSamples'

/**
 * 环境监控：实时值 + 本次页面会话期间的采样曲线。
 *
 * 诚实边界：后端**没有历史数据存储**，所以曲线只画"页面打开以来"收到的快照值，
 * 标题里写明；关掉页面数据就没了。绝不冒充历史数据。
 */

interface Props {
  snapshot: HomeSnapshot
  samples: Sample[]
}

export function EnvironmentPanel({ snapshot, samples }: Props) {
  const sensor = snapshot.entities.find((e) => e.type === 'sensor') ?? null

  if (!sensor) {
    return (
      <div className="card">
        <h3 className="card__title">环境监控</h3>
        <p className="muted">当前 Home 中没有传感器实体。</p>
      </div>
    )
  }

  const { temperature, humidity, available } = sensor.state
  const lastAt = snapshot.updated_at[sensor.entity_id]

  return (
    <div className="home__grid">
      <section className="card card--span3">
        <h3 className="card__title">
          {sensor.name}
          <span className="mono small muted"> {sensor.entity_id}</span>
        </h3>
        <div className="stat-grid stat-grid--wide">
          <div className="stat">
            <b>{available && temperature != null ? `${temperature.toFixed(1)}°C` : '--'}</b>
            <span className="small muted">温度</span>
          </div>
          <div className="stat">
            <b>{available && humidity != null ? `${humidity.toFixed(1)}%RH` : '--'}</b>
            <span className="small muted">湿度</span>
          </div>
          <div className="stat">
            <b>{available ? '在线' : '不可用'}</b>
            <span className="small muted">传感器状态</span>
          </div>
          <div className="stat">
            <b className="small mono">{formatTime(lastAt)}</b>
            <span className="small muted">最近采集</span>
          </div>
        </div>
        {!available && (
          <p className="muted small">
            传感器当前不可用。曲线只包含不可用之前收到的采样，之后的空白不填假数据。
          </p>
        )}
      </section>

      <section className="card card--span3">
        <h3 className="card__title">温湿度变化</h3>
        <p className="muted small">
          后端暂无历史数据存储。以下曲线是**本页面打开以来**的实时采样（最多保留{' '}
          {MAX_POINTS} 帧），关闭页面即清空。
        </p>
        {samples.length < 2 ? (
          <p className="muted">采样不足两条，等待下一次快照…</p>
        ) : (
          <Sparkline samples={samples} />
        )}
      </section>
    </div>
  )
}
