/** ISO 时间 → `YYYY-MM-DD HH:mm`（本地时区）；空值给占位，非法值原样透出便于排查。 */
export function formatDateTime(iso: string | undefined | null): string {
  if (!iso) return '—'
  const date = new Date(iso)
  if (Number.isNaN(date.getTime())) return iso
  const pad = (n: number) => String(n).padStart(2, '0')
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())} ${pad(date.getHours())}:${pad(date.getMinutes())}`
}

const pad = (n: number) => String(n).padStart(2, '0')

export interface FormatBytesOptions {
  /** size 为 null/undefined 时的占位，默认 '—'。 */
  empty?: string
}

/** 字节体积 → B–TB（1024 进制，数值与单位间带空格）；非法数字按 0 处理。 */
export function formatBytes(
  size: number | null | undefined,
  { empty = '—' }: FormatBytesOptions = {},
): string {
  if (size === null || size === undefined) return empty
  let value = Number.isFinite(size) ? Math.max(0, size) : 0
  const units = ['B', 'KB', 'MB', 'GB', 'TB']
  let unit = 0
  while (value >= 1024 && unit < units.length - 1) {
    value /= 1024
    unit += 1
  }
  return unit === 0 ? `${value.toFixed(0)} ${units[unit]}` : `${value.toFixed(1)} ${units[unit]}`
}

export interface FormatClockOptions {
  /** 入参口径：iso（默认）、millis（毫秒时间戳）、seconds（unix 秒）、date（Date）。 */
  unit?: 'iso' | 'millis' | 'seconds' | 'date'
  /** 输出带 `M-D ` 前缀。 */
  monthDay?: boolean
  /** 是否输出秒；默认 iso/millis 带秒，date/seconds 不带秒。 */
  withSeconds?: boolean
  /** 空值/非法值占位，默认 '—'。 */
  empty?: string
  /** ISO 非法时原样返回输入，便于排查。 */
  fallbackRaw?: boolean
}

/** 本地时钟时间：手工 pad 拼 `HH:mm[:ss]`，不依赖 toLocaleTimeString 的 hour12 差异。 */
export function formatClock(
  input: string | number | Date | null | undefined,
  {
    unit = 'iso',
    monthDay = false,
    withSeconds,
    empty = '—',
    fallbackRaw = false,
  }: FormatClockOptions = {},
): string {
  if (input === null || input === undefined || input === '') return empty
  let date: Date
  if (unit === 'date') {
    if (!(input instanceof Date)) return empty
    date = input
  } else if (unit === 'millis' || unit === 'seconds') {
    if (typeof input !== 'number' || !Number.isFinite(input)) return empty
    if (unit === 'seconds' && input <= 0) return empty
    date = new Date(unit === 'seconds' ? input * 1000 : input)
  } else {
    if (typeof input !== 'string') return empty
    date = new Date(input)
    if (Number.isNaN(date.getTime())) return fallbackRaw ? input : empty
  }
  if (Number.isNaN(date.getTime())) return empty
  const showSeconds = withSeconds ?? (unit === 'iso' || unit === 'millis')
  const time = showSeconds
    ? `${pad(date.getHours())}:${pad(date.getMinutes())}:${pad(date.getSeconds())}`
    : `${pad(date.getHours())}:${pad(date.getMinutes())}`
  return monthDay ? `${date.getMonth() + 1}-${date.getDate()} ${time}` : time
}
