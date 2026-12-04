import type { Sample } from './useSamples'

/**
 * 温湿度双线图。
 *
 * 两个刻度各用一套 Y 轴范围（量纲不同），共用 X 轴时间。
 *
 * viewBox 宽度固定 1400 是为了让 SVG 按 1:1 渲染——文字若靠 viewBox 缩放，
 * 在宽屏上会被放大近两倍，看起来像标题而不是图例。图例与时间轴用 HTML 渲染，
 * 完全不受缩放影响。
 */

interface Props {
  samples: Sample[]
}

const VIEW_W = 1400
const VIEW_H = 240
const PAD = 34

export function Sparkline({ samples }: Props) {
  if (samples.length < 2) return null

  const innerW = VIEW_W - PAD * 2
  const innerH = VIEW_H - PAD * 2

  const temps = samples.map((s) => s.temperature)
  const hums = samples.map((s) => s.humidity)
  const tMin = Math.min(...temps) - 0.5
  const tMax = Math.max(...temps) + 0.5
  const hMin = Math.min(...hums) - 2
  const hMax = Math.max(...hums) + 2

  const x = (index: number, count: number) =>
    PAD + (index / Math.max(count - 1, 1)) * innerW
  const y = (value: number, min: number, max: number) =>
    VIEW_H - PAD - ((value - min) / Math.max(max - min, 0.001)) * innerH

  const tPath = samples
    .map((s, i) => `${i === 0 ? 'M' : 'L'}${x(i, samples.length)},${y(s.temperature, tMin, tMax)}`)
    .join(' ')
  const hPath = samples
    .map((s, i) => `${i === 0 ? 'M' : 'L'}${x(i, samples.length)},${y(s.humidity, hMin, hMax)}`)
    .join(' ')

  const fmt = (ms: number) => new Date(ms).toLocaleTimeString('zh-CN', { hour12: false })

  return (
    <div className="chart">
      <div className="chart__legend">
        <span className="chart__key chart__key--temp">
          温度 {temps[temps.length - 1].toFixed(1)}°C
        </span>
        <span className="chart__key chart__key--hum">
          湿度 {hums[hums.length - 1].toFixed(1)}%RH
        </span>
        <span className="chart__range small muted">
          温度区间 {tMin.toFixed(1)}–{tMax.toFixed(1)}°C · 湿度区间 {hMin.toFixed(0)}–{hMax.toFixed(0)}%
        </span>
      </div>
      <svg
        viewBox={`0 0 ${VIEW_W} ${VIEW_H}`}
        className="sparkline"
        role="img"
        aria-label="温湿度变化曲线"
      >
        <path d={tPath} fill="none" stroke="var(--accent)" strokeWidth="2" />
        <path d={hPath} fill="none" stroke="var(--success)" strokeWidth="2" strokeDasharray="4 3" />
      </svg>
      <div className="chart__axis small muted">
        <span>{fmt(samples[0].at)}</span>
        <span>{fmt(samples[samples.length - 1].at)}</span>
      </div>
    </div>
  )
}
