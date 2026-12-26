import { useCallback, useEffect, useRef, useState } from 'react'

/** 写入剪贴板；失败返回 false，由调用方决定是否提示。 */
export async function copyText(text: string): Promise<boolean> {
  try {
    await navigator.clipboard.writeText(text)
    return true
  } catch {
    return false
  }
}

/** `copied` 短暂反馈，resetMs 后自动复位；卸载时清理定时器。 */
export function useCopy(
  resetMs = 1500,
): { copied: boolean; copy: (text: string) => Promise<boolean> } {
  const [copied, setCopied] = useState(false)
  const timer = useRef<number | null>(null)

  useEffect(() => {
    return () => {
      if (timer.current !== null) window.clearTimeout(timer.current)
    }
  }, [])

  const copy = useCallback(
    async (text: string) => {
      const ok = await copyText(text)
      if (!ok) {
        setCopied(false)
        return false
      }
      if (timer.current !== null) window.clearTimeout(timer.current)
      setCopied(true)
      timer.current = window.setTimeout(() => {
        timer.current = null
        setCopied(false)
      }, resetMs)
      return true
    },
    [resetMs],
  )

  return { copied, copy }
}
