import { useEffect, useRef, useState } from 'react'

import type { HomeSnapshot } from '../lib/homeTypes'
import { formatTime } from './Dashboard'

/**
 * 环境监控：实时值 + 本次页面会话期间的采样曲线。
 *
 * 诚实边界：后端**没有历史数据存储**，所以曲线只画"页面打开以来"收到的快照值，
 * 标题里写明；关掉页面数据就没了。绝不冒充历史数据。
 */

interface Props {
  snapshot: HomeSnapshot
}

interface Sample {
  at: number
  temperature: number
  humidity: number
}

const MAX_POINTS = 240 // 5s 一帧也够画 20 分钟；超过后丢最旧的。

export function EnvironmentPanel({ snapshot }: Props) {
  const sensor = snapshot.entities.find((e) => e.type === 'sensor') ?? null
  const [samples, setSamples] = useState<Sample[]>([])
  const lastRevision = useRef(-1)

  useEffect(() => {
    if (snapshot.revision === lastRevision.current) return
    lastRevision.current = snapshot.revision
    if (
      sensor &&
      sensor.state.available &&
      sensor.state.temperature != null &&
      sensor.state.humidity != null
    ) {
      setSamples((prev) =>
        [
          ...prev,
          {
            at: Date.now(),
            temperature: sensor.state.temperature as number,
            humidity: sensor.state.humidity as number,
          },
        ].slice(-MAX_POINTS),
      )
    }
  }, [snapshot, sensor])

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

function Sparkline({ samples }: { samples: Sample[] }) {
  const width = 720
  const height = 180
  const pad = 28

  const temps = samples.map((s) => s.temperature)
  const hums = samples.map((s) => s.humidity)
  const tMin = Math.min(...temps) - 0.5
  const tMax = Math.max(...temps) + 0.5
  const hMin = Math.min(...hums) - 2
  const hMax = Math.max(...hums) + 2

  const x = (index: number, count: number) =>
    pad + (index / Math.max(count - 1, 1)) * (width - pad * 2)
  const y = (value: number, min: number, max: number) =>
    height - pad - ((value - min) / Math.max(max - min, 0.001)) * (height - pad * 2)

  const tPath = samples
    .map((s, i) => `${i === 0 ? 'M' : 'L'}${x(i, samples.length)},${y(s.temperature, tMin, tMax)}`)
    .join(' ')
  const hPath = samples
    .map((s, i) => `${i === 0 ? 'M' : 'L'}${x(i, samples.length)},${y(s.humidity, hMin, hMax)}`)
    .join(' ')

  return (
    <svg viewBox={`0 0 ${width} ${height}`} className="sparkline" role="img">
      <path d={tPath} fill="none" stroke="var(--accent)" strokeWidth="2" />
      <path d={hPath} fill="none" stroke="var(--success)" strokeWidth="2" strokeDasharray="4 3" />
      <text x={pad} y={14} className="sparkline__label" fill="var(--accent)">
        温度 {temps[temps.length - 1].toFixed(1)}°C
      </text>
      <text x={pad + 140} y={14} className="sparkline__label" fill="var(--success)">
        湿度 {hums[hums.length - 1].toFixed(1)}%RH
      </text>
      <text x={pad} y={height - 6} className="sparkline__label" fill="var(--text-faint)">
        {new Date(samples[0].at).toLocaleTimeString('zh-CN', { hour12: false })}
      </text>
      <text
        x={width - pad}
        y={height - 6}
        textAnchor="end"
        className="sparkline__label"
        fill="var(--text-faint)"
      >
        {new Date(samples[samples.length - 1].at).toLocaleTimeString('zh-CN', { hour12: false })}
      </text>
    </svg>
  )
}
