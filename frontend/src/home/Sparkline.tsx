import type { Sample } from './useSamples'

/**
 * 温湿度迷你曲线：嵌在「室内环境」卡片里，不重复大字已经给出的当前值。
 *
 * 两条线各用自己的 Y 轴范围（量纲不同），X 是采样顺序。
 * 图例与时间轴用 HTML 渲染，文字不跟着 viewBox 缩放。
 */

interface Props {
  samples: Sample[]
}

const W = 600
const H = 84
const PAD = 5

function curve(values: Array<number | null>, min: number, max: number): string | null {
  const points = values
    .map((value, index) => ({ value, index }))
    .filter((p): p is { value: number; index: number } => p.value != null)
  if (points.length < 2) return null
  const span = Math.max(max - min, 0.001)
  return points
    .map((point, order) => {
      const x = PAD + (point.index / Math.max(values.length - 1, 1)) * (W - PAD * 2)
      const y = H - PAD - ((point.value - min) / span) * (H - PAD * 2)
      return `${order === 0 ? 'M' : 'L'}${x.toFixed(1)},${y.toFixed(1)}`
    })
    .join(' ')
}

export function Sparkline({ samples }: Props) {
  if (samples.length < 2) return null

  const temps = samples.map((s) => s.temperature)
  const hums = samples.map((s) => s.humidity)
  const tempValues = temps.filter((v): v is number => v != null)
  const humValues = hums.filter((v): v is number => v != null)

  const tempPath =
    tempValues.length >= 2
      ? curve(temps, Math.min(...tempValues) - 0.3, Math.max(...tempValues) + 0.3)
      : null
  const humPath =
    humValues.length >= 2
      ? curve(hums, Math.min(...humValues) - 1, Math.max(...humValues) + 1)
      : null
  if (!tempPath && !humPath) return null

  const fmt = (ms: number) => new Date(ms).toLocaleTimeString('zh-CN', { hour12: false })

  return (
    <div className="env-curve">
      <svg
        viewBox={`0 0 ${W} ${H}`}
        preserveAspectRatio="none"
        className="env-curve__svg"
        role="img"
        aria-label="温湿度变化曲线"
      >
        {tempPath && (
          <path
            d={tempPath}
            fill="none"
            stroke="var(--moss)"
            strokeWidth="1.8"
            vectorEffect="non-scaling-stroke"
          />
        )}
        {humPath && (
          <path
            d={humPath}
            fill="none"
            stroke="var(--success)"
            strokeWidth="1.4"
            strokeDasharray="4 3"
            vectorEffect="non-scaling-stroke"
          />
        )}
      </svg>
      <div className="env-curve__axis small muted">
        <span>{fmt(samples[0].at)}</span>
        <span className="env-curve__note">
          {tempPath ? '实线 温度' : ''}
          {tempPath && humPath ? ' · ' : ''}
          {humPath ? '虚线 湿度' : ''} · 页面打开以来 {samples.length} 帧
        </span>
        <span>{fmt(samples[samples.length - 1].at)}</span>
      </div>
    </div>
  )
}
