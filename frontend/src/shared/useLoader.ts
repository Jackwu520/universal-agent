import { useCallback, useEffect, useLayoutEffect, useRef, useState } from 'react'

/**
 * 面板请求态：只管 data/loading/error 与重载，不吞掉异常语义。
 * `error` 保存原始异常（ApiError 的 status/code/detail 原样可用），由调用方按场景分支。
 */
export function useLoader<T>(fn: () => Promise<T>, { clearOnError = false } = {}) {
  const [data, setData] = useState<T | null>(null)
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState<unknown>(null)
  const fnRef = useRef(fn)
  const readVersion = useRef(0)
  const reading = useRef(false)
  useLayoutEffect(() => { fnRef.current = fn }, [fn])

  const invalidate = useCallback(() => {
    readVersion.current += 1
    reading.current = false
    setData(null)
    setLoading(false)
  }, [])

  /** 执行一次动作（含写操作）：异常记入 error，不抛出，方便调用方接在 reload 前后。 */
  const run = useCallback(async (action: () => Promise<unknown>) => {
    setLoading(true)
    try {
      await action()
      setError(null)
    } catch (err: unknown) {
      setError(err)
    } finally {
      setLoading(false)
    }
  }, [])

  // 读取可被焦点刷新/操作后复查替代；旧响应（含旧错误）不得盖掉新快照。
  const reload = useCallback(async () => {
    const version = ++readVersion.current
    reading.current = true
    setLoading(true)
    try {
      const next = await fnRef.current()
      if (version !== readVersion.current) return
      setData(next)
      setError(null)
    } catch (err) {
      if (version !== readVersion.current) return
      if (clearOnError) setData(null)
      setError(err)
    } finally {
      if (version === readVersion.current) {
        reading.current = false
        setLoading(false)
      }
    }
  }, [clearOnError])

  // 后台刷新不替换在途读取，避免更晚的慢请求吞掉已有请求的拒权结果。
  const refreshIfIdle = useCallback(() => {
    if (!reading.current) void reload()
  }, [reload])

  useEffect(() => {
    void reload()
    return () => { readVersion.current += 1 }
  }, [reload])

  return { data, loading, error, reload, refreshIfIdle, run, invalidate }
}
