import { useEffect, useRef, useState } from 'react'

import { streamNotices } from '../core/api/stream'
import { ApiError, requestAuthCheck } from '../core/api/request'
import type { StreamFrame } from '../core/contracts/types'

export type NoticesState = 'connecting' | 'live' | 'offline'

/**
 * 常驻通知长连接（`GET /notices`）+ 自动重连（TASK-09）。
 *
 * 断开不会把任何任务标成完成：只把连接状态如实报给界面，并在重连成功后触发一次
 * 全量重同步（由调用方在 `onReconnect` 里重拉会话/任务）。退避 1s→2s→4s→8s→15s 封顶；
 * 浏览器报告离线时先等 `online` 事件，不空转。
 */
export function useNotices({
  onFrame,
  onReconnect,
}: {
  onFrame: (frame: StreamFrame) => void
  onReconnect?: () => void
}): { state: NoticesState; lastError: string | null; label: string } {
  const [state, setState] = useState<NoticesState>('connecting')
  const [serverError, setServerError] = useState(false)
  const [offline, setOffline] = useState(() => navigator.onLine === false)
  const [lastError, setLastError] = useState<string | null>(null)
  const frameRef = useRef(onFrame)
  const reconnectRef = useRef(onReconnect)
  frameRef.current = onFrame
  reconnectRef.current = onReconnect

  useEffect(() => {
    let stopped = false
    let controller: AbortController | null = null
    let timer: number | null = null
    let delay = 1000
    let everConnected = false

    const schedule = () => {
      if (stopped) return
      setState('offline')
      timer = window.setTimeout(() => {
        timer = null
        void connect()
      }, delay)
      delay = Math.min(delay * 2, 15_000)
    }

    const connect = async () => {
      if (stopped) return
      if (typeof navigator !== 'undefined' && navigator.onLine === false) {
        schedule()
        return
      }
      controller = new AbortController()
      setState(everConnected ? 'offline' : 'connecting')
      try {
        await streamNotices({
          signal: controller.signal,
          onOpen: () => {
            if (stopped) return
            const wasReconnect = everConnected
            everConnected = true
            delay = 1000
            setState('live')
            setServerError(false)
            setLastError(null)
            if (wasReconnect) reconnectRef.current?.()
          },
          onFrame: (frame) => frameRef.current(frame),
        })
        // 流自然结束（服务端重启/网络断开）：按断开处理并重连。
        if (!stopped) {
          requestAuthCheck()
          setLastError('通知连接已断开，正在重连…')
          schedule()
        }
      } catch (err) {
        if (stopped) return
        if ((err as { name?: string })?.name === 'AbortError') return
        setServerError(err instanceof ApiError && err.status >= 500)
        setLastError(err instanceof Error ? err.message : String(err))
        schedule()
      }
    }

    const onOnline = () => {
      if (stopped) return
      setOffline(false)
      if (timer !== null) {
        window.clearTimeout(timer)
        timer = null
      }
      delay = 1000
      controller?.abort()
      void connect()
    }
    window.addEventListener('online', onOnline)
    const onOffline = () => { setOffline(true); setState('offline') }
    window.addEventListener('offline', onOffline)

    void connect()
    return () => {
      stopped = true
      window.removeEventListener('online', onOnline)
      window.removeEventListener('offline', onOffline)
      if (timer !== null) window.clearTimeout(timer)
      controller?.abort()
    }
  }, [])

  const label = offline ? '已离线' : state === 'live' ? '在线' : serverError ? '服务异常'
    : state === 'connecting' ? '连接中' : '正在重连'
  return { state, lastError, label }
}
