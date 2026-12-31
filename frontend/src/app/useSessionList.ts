import { useCallback, useEffect, useLayoutEffect, useRef, useState } from 'react'
import { api, errorText } from '../core/api/client'
import type { SessionMeta } from '../core/contracts/types'

type Result = SessionMeta[] | null
type Resolve = (rows: Result | PromiseLike<Result>) => void

/** 唯一会话列表。首次发送、重连和跨标签页刷新共用最新一次查询的结果。 */
export function useSessionList(onError: (message: string) => void) {
  const [sessions, setSessions] = useState<SessionMeta[]>([])
  const [sessionsLoaded, setSessionsLoaded] = useState(false)
  const pending = useRef<Resolve | null>(null)
  const mounted = useRef(false)

  // 删除、换根等写回执比在途列表更新，不能让旧列表继续决定 UI 或首发。
  const invalidateList = useCallback(() => {
    pending.current?.(null)
    pending.current = null
  }, [])

  useLayoutEffect(() => {
    mounted.current = true
    return () => {
      mounted.current = false
      invalidateList()
    }
  }, [invalidateList])

  const refreshSessions = useCallback((): Promise<Result> => {
    if (!mounted.current) return Promise.resolve(null)
    let publish!: Resolve
    const result = new Promise<Result>(resolve => { publish = resolve })
    // 用新 Promise 接管此前的等待者。旧查询即使一直挂起也不阻塞新结果。
    pending.current?.(result)
    pending.current = publish

    async function load() {
      let rows: Result = null
      try {
        rows = await api.listSessions()
      } catch (error) {
        if (pending.current === publish) onError(errorText(error))
      }
      if (pending.current !== publish) return
      pending.current = null
      if (rows) setSessions(rows)
      setSessionsLoaded(true)
      publish(rows)
    }
    void load()
    return result
  }, [onError])

  useEffect(() => { void refreshSessions() }, [refreshSessions])
  return { sessions, setSessions, sessionsLoaded, refreshSessions, invalidateList }
}
