import { useCallback, useEffect, useRef, useState } from 'react'

/**
 * 面板请求态：只管 data/loading/error 与重载，不吞掉异常语义。
 * `error` 保存原始异常（ApiError 的 status/code/detail 原样可用），由调用方按场景分支。
 */
export function useLoader<T>(fn: () => Promise<T>) {
  const [data, setData] = useState<T | null>(null)
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState<unknown>(null)
  const fnRef = useRef(fn)
  fnRef.current = fn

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

  const reload = useCallback(
    () =>
      run(async () => {
        const next = await fnRef.current()
        setData(next)
      }),
    [run],
  )

  useEffect(() => {
    void reload()
  }, [reload])

  return { data, loading, error, reload, run }
}
