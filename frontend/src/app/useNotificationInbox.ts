import { useCallback, useEffect, useRef, useState } from 'react'

import { ApiError, api, errorText, isEndpointUnavailable } from '../core/api/client'
import type { InboxNotification, NoticeHistoryView } from '../core/contracts/types'

/** 每个读接口最多一个请求和一次尾随刷新。写回后的核对必须作废写前快照。 */
function snapshotReader<T>(
  load: (signal: AbortSignal) => Promise<T>,
  receive: (data: T) => void,
  fail: (error: unknown) => void,
  pending?: (value: boolean) => void,
) {
  let active: AbortController | null = null
  let queued = false
  const cancel = () => {
    queued = false
    active?.abort()
    active = null
  }
  async function refresh(force = false) {
    if (force) cancel()
    if (active) {
      queued = true
      return
    }
    const request = new AbortController()
    active = request
    pending?.(true)
    const timeout = window.setTimeout(() => {
      if (request !== active) return
      cancel()
      pending?.(false)
      fail(new Error('读取超时，请刷新重试'))
    }, 20000)
    request.signal.addEventListener('abort', () => window.clearTimeout(timeout), { once: true })
    try {
      const data = await load(request.signal)
      if (!request.signal.aborted) receive(data)
    } catch (err) {
      if (!request.signal.aborted) fail(err)
    } finally {
      window.clearTimeout(timeout)
      if (active === request) {
        active = null
        pending?.(false)
        if (queued) {
          queued = false
          void refresh()
        }
      }
    }
  }
  return { refresh, cancel }
}

function denied(error: unknown) {
  return error instanceof ApiError && (error.status === 401 || error.status === 403)
}

const validCursor = (id: number) => Number.isSafeInteger(id) && id >= 0

/** 站内通知按持久 id 补读；临时动态仍用原进程游标，不能混合计数或相互确认。 */
export function useNotificationInbox(onRevoked: () => void) {
  const [inbox, setInbox] = useState<InboxNotification[] | null>(null)
  const [history, setHistory] = useState<NoticeHistoryView | null>(null)
  const [loading, setLoading] = useState(false)
  const [readError, setReadError] = useState('')
  const [historyError, setHistoryError] = useState('')
  const [writeError, setWriteError] = useState('')
  const [saving, setSaving] = useState<string | null>(null)
  const [restricted, setRestricted] = useState(false)
  // React 提交撤权渲染之前，总线仍可能回调；门闩必须在同一个调用栈内关闭。
  const blocked = useRef(false)
  const canReceiveNotice = useCallback(() => !blocked.current, [])
  const generation = useRef(0)
  const writing = useRef(false)
  const ackTarget = useRef(0)

  const readers = useRef<{
    persistent: ReturnType<typeof snapshotReader<InboxNotification[]>>
    temporary: ReturnType<typeof snapshotReader<NoticeHistoryView>>
    refresh: (force?: boolean) => void
    revoke: () => void
  } | null>(null)

  const refreshNotices = useCallback(() => readers.current?.refresh(), [])
  const retry = useCallback(() => {
    setWriteError('')
    readers.current?.refresh(true)
  }, [])

  useEffect(() => {
    const cancel = () => {
      persistent.cancel()
      temporary.cancel()
      generation.current++
      ackTarget.current = 0
      writing.current = false
    }
    const revoke = () => {
      blocked.current = true
      cancel()
      onRevoked()
      setInbox(null)
      setHistory(null)
      setRestricted(true)
      setLoading(false)
      setSaving(null)
      setHistoryError('')
      setWriteError('')
      setReadError('通知访问权限已失效，请重新验证设备。')
    }
    const persistent = snapshotReader(signal => api.notifications(signal), rows => {
      if (!Array.isArray(rows) || rows.some(row => typeof row?.id !== 'string' || !row.id.trim()
        || typeof row.body !== 'string' || typeof row.feedback?.read !== 'boolean')) {
        throw new Error('站内通知格式不完整')
      }
      setInbox(rows)
      blocked.current = false
      setRestricted(false)
      setReadError('')
    }, err => {
      if (denied(err)) return revoke()
      if (isEndpointUnavailable(err)) {
        setInbox(null)
        setReadError('当前服务未提供站内补读。')
      } else setReadError(`站内通知同步失败：${errorText(err)}`)
    }, setLoading)
    const temporary = snapshotReader(signal => api.noticesHistory({ limit: 50 }, signal), snapshot => {
      if (!Array.isArray(snapshot?.items) || !validCursor(snapshot.ack_id) || !validCursor(snapshot.last_id)
        || !validCursor(snapshot.unread) || snapshot.items.some(item => !validCursor(item?.id)
          || item.id > snapshot.last_id || typeof item.text !== 'string')) {
        throw new Error('临时动态格式不完整')
      }
      setHistory(snapshot)
      setHistoryError('')
    }, err => {
      if (denied(err)) return revoke()
      setHistoryError(`临时动态同步失败：${errorText(err)}`)
    })
    const refresh = (force = false) => {
      if (typeof api.notifications === 'function') void persistent.refresh(force)
      void temporary.refresh(force)
    }
    readers.current = { persistent, temporary, refresh, revoke }
    refresh()
    const resume = () => {
      if (document.visibilityState !== 'hidden' && navigator.onLine !== false) refresh()
    }
    const timer = window.setInterval(resume, 30000)
    document.addEventListener('visibilitychange', resume)
    window.addEventListener('online', resume)
    return () => {
      cancel()
      readers.current = null
      window.clearInterval(timer)
      document.removeEventListener('visibilitychange', resume)
      window.removeEventListener('online', resume)
    }
  }, [onRevoked])

  const markRead = useCallback(async (id: string, read: boolean) => {
    if (!readers.current || writing.current) return
    const epoch = generation.current
    writing.current = true
    setSaving(id)
    setWriteError('')
    try {
      const receipt = await api.markNotificationRead(id, read)
      if (epoch !== generation.current) return
      if (receipt?.ok !== true) throw new Error('服务端未确认本次变更')
      setInbox(prev => prev?.map(row => row.id === id
        ? { ...row, feedback: { ...row.feedback, read } } : row) ?? null)
    } catch (err) {
      if (epoch !== generation.current) return
      if (denied(err)) return readers.current?.revoke()
      if (err instanceof ApiError && err.status === 404) setInbox(prev => prev?.filter(row => row.id !== id) ?? null)
      setWriteError(`已读状态未确认：${errorText(err)}。请核对同步结果。`)
    } finally {
      if (epoch === generation.current) {
        writing.current = false
        setSaving(null)
        // 网络失败也可能已写入。只读回权威状态，绝不自动补发写请求。
        void readers.current?.persistent.refresh(true)
      }
    }
  }, [])

  const ackHistory = useCallback(async (lastId?: number) => {
    if (!readers.current || !lastId) return
    if (ackTarget.current) {
      ackTarget.current = Math.max(ackTarget.current, lastId)
      return
    }
    const epoch = generation.current
    ackTarget.current = lastId
    try {
      while (ackTarget.current > 0) {
        const target = ackTarget.current
        const res = await api.ackNotices(target)
        if (epoch !== generation.current) return
        if (!validCursor(res?.acked) || !validCursor(res.last_id) || !validCursor(res.unread)
          || res.acked < target || res.last_id < target) {
          throw new Error('服务端未确认本次游标')
        }
        setHistory(prev => prev && res.acked >= prev.ack_id && res.last_id >= prev.last_id
          ? { ...prev, ack_id: res.acked, last_id: res.last_id, unread: res.unread } : prev)
        // 仅在前次成功且用户又显式查看了更高水位时继续；不能重放结果未知的 ACK。
        if (ackTarget.current <= target || res.acked >= ackTarget.current) break
      }
    } catch (err) {
      if (epoch !== generation.current) return
      if (denied(err)) return readers.current?.revoke()
      setWriteError(`临时动态已读状态未确认：${errorText(err)}`)
    } finally {
      if (epoch === generation.current) {
        ackTarget.current = 0
        void readers.current?.temporary.refresh(true)
      }
    }
  }, [])

  return { inbox, history: restricted ? null : history, restricted, loading, saving,
    error: [readError, historyError, writeError].filter(Boolean).join(' '),
    canReceiveNotice, refreshNotices, retry, markRead, ackHistory }
}
