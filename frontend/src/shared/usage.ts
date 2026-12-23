import type { Usage } from '../core/contracts/types'

/** token 数量的紧凑写法：12,345 → `12.3K`，1,234,567 → `1.2M`。 */
export function formatTokenCount(count: number): string {
  if (!Number.isFinite(count) || count <= 0) return '0'
  if (count >= 1_000_000) return `${(count / 1_000_000).toFixed(1)}M`
  if (count >= 1_000) {
    const value = count / 1_000
    return value >= 100 ? `${Math.round(value)}K` : `${value.toFixed(1)}K`
  }
  return String(Math.round(count))
}

/** 缓存命中率：命中 token /（命中 + 未命中输入）。口径见后端 `model/meter.py`。 */
export function cacheHitRate(usage: Usage): number | null {
  const prompt = usage.input_tokens + usage.cache_read_tokens
  if (prompt <= 0) return null
  return (usage.cache_read_tokens / prompt) * 100
}

export function cacheHitLabel(usage: Usage): string {
  const rate = cacheHitRate(usage)
  const amount = `缓存命中 ${formatTokenCount(usage.cache_read_tokens)}`
  return rate === null ? amount : `${amount}（${Math.round(rate)}%）`
}
