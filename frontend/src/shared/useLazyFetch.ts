import { useEffect, useRef, useState } from 'react'

import { errorText } from '../core/api/client'

/**
 * 折叠区块懒加载：仅 `open` 且尚未取到数据时请求一次；
 * 用 `alive` 标志丢弃卸载/关闭后迟到的响应，错误文案交给调用方渲染。
 */
export function useLazyFetch<T>(open: boolean, loader: () => Promise<T>) {
  const [data, setData] = useState<T | null>(null)
  const [error, setError] = useState<string | null>(null)
  const loaderRef = useRef(loader)
  loaderRef.current = loader

  useEffect(() => {
    if (!open || data !== null) return
    let alive = true
    loaderRef
      .current()
      .then((value) => {
        if (alive) setData(value)
      })
      .catch((err: unknown) => {
        if (alive) setError(errorText(err))
      })
    return () => {
      alive = false
    }
  }, [open, data])

  return { data, error }
}
