import { useEffect, useRef } from 'react'

export interface UseIntervalOptions {
  /** 仅在页面可见时执行（JobsPanel 使用），默认 false。 */
  visibleOnly?: boolean
}

/** 轮询定时器：ms 为 null 时不启动；fn 始终取最新引用，只清理自身定时器。 */
export function useInterval(
  fn: () => void,
  ms: number | null,
  { visibleOnly = false }: UseIntervalOptions = {},
): void {
  const latest = useRef(fn)
  useEffect(() => {
    latest.current = fn
  }, [fn])

  useEffect(() => {
    if (ms === null) return
    const timer = window.setInterval(() => {
      if (visibleOnly && document.visibilityState !== 'visible') return
      latest.current()
    }, ms)
    return () => window.clearInterval(timer)
  }, [ms, visibleOnly])
}
