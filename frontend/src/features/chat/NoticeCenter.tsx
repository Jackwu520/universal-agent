/**
 * 通知中心：把 `/notices` 长连接推来的通知留在界面上可回看。
 *
 * FE-04 起优先使用后端通知历史 `GET /notices/history`（进程内有界缓冲，最多 200 条，
 * 重启清空，`persistent: false` 如实标注）；旧后端没有该接口时回退到本页内存记录，
 * 不伪造持久化。已读状态由 `POST /notices/ack` 记录在后端（进程内）。
 */

import { useEffect, useRef, useState } from 'react'

import type { NoticeHistoryItem } from '../../core/contracts/types'
import { Icon } from '../../shared/Icon'

export interface NoticeRecord {
  id: number
  text: string
  source: string
  at: number
  hint?: string
  /** 来自常驻通知流（/notices）还是当前会话的流内通知（agent/notice 帧）。 */
  channel: 'notices' | 'turn'
}

interface NoticeCenterProps {
  items: NoticeRecord[]
  /** 后端通知历史；`historyAvailable` 为 true 时优先展示它（权威去重）。 */
  history?: NoticeHistoryItem[]
  historyAvailable?: boolean
  ackId?: number
  unread?: number
  persistent?: boolean
  historyNote?: string
  onAck?: (lastId?: number) => void
  onClear?: () => void
  onOpenSession?: (id: string) => void
}

interface Row {
  key: string
  id: number
  text: string
  source: string
  at: number
  type: string
  sessionId: string | null
  hint?: string
}

const SOURCE_LABEL: Record<string, string> = {
  reminder: '提醒',
  command: '命令',
  driver: '后台任务',
  error: '错误',
  turn: '对话',
  approval: '审批',
  task: '任务',
  schedule: '调度',
  notice: '通知',
  system: '系统',
}

function sourceLabel(source: string): string {
  if (!source) return '通知'
  return SOURCE_LABEL[source] ?? source
}

function clock(at: number): string {
  const date = new Date(at)
  if (Number.isNaN(date.getTime())) return '—'
  const pad = (n: number) => String(n).padStart(2, '0')
  return `${pad(date.getHours())}:${pad(date.getMinutes())}:${pad(date.getSeconds())}`
}

function toMillis(value: string | number | undefined | null): number {
  if (typeof value === 'number') return value
  if (!value) return 0
  const parsed = Date.parse(value)
  return Number.isNaN(parsed) ? 0 : parsed
}

function historyRows(history: NoticeHistoryItem[]): Row[] {
  return history.map((item) => ({
    key: `h-${item.id}`,
    id: item.id,
    text: item.text,
    source: item.source,
    at: toMillis(item.at),
    type: item.type,
    sessionId: item.session_id ?? null,
  }))
}

function localRows(items: NoticeRecord[]): Row[] {
  return items.map((item) => ({
    key: `l-${item.id}`,
    id: item.id,
    text: item.text,
    source: item.source,
    at: item.at,
    type: item.hint ?? '',
    sessionId: null,
  }))
}

export function NoticeCenter({
  items,
  history = [],
  historyAvailable = false,
  ackId = 0,
  unread: backendUnread,
  persistent = false,
  historyNote,
  onAck,
  onClear,
  onOpenSession,
}: NoticeCenterProps) {
  const [open, setOpen] = useState(false)
  const [seenAt, setSeenAt] = useState(0)
  const [sourceFilter, setSourceFilter] = useState<string>('all')
  const rootRef = useRef<HTMLDivElement>(null)

  const rows = historyAvailable ? historyRows(history) : localRows(items)
  const unread = historyAvailable
    ? (backendUnread ?? rows.filter((row) => row.id > ackId).length)
    : items.filter((item) => item.id > seenAt).length

  const sources = Array.from(new Set(rows.map((row) => row.source || '')))
  const visibleRows = rows.filter(
    (row) => sourceFilter === 'all' || (row.source || '') === sourceFilter,
  )

  useEffect(() => {
    if (!open) return
    const onDocClick = (event: MouseEvent) => {
      if (rootRef.current && !rootRef.current.contains(event.target as Node)) setOpen(false)
    }
    const onKey = (event: KeyboardEvent) => {
      if (event.key === 'Escape') setOpen(false)
    }
    document.addEventListener('mousedown', onDocClick)
    document.addEventListener('keydown', onKey)
    return () => {
      document.removeEventListener('mousedown', onDocClick)
      document.removeEventListener('keydown', onKey)
    }
  }, [open])

  const toggle = () => {
    setOpen((prev) => {
      const next = !prev
      if (next) {
        if (historyAvailable) {
          const lastId = rows.length > 0 ? rows[rows.length - 1].id : 0
          if (lastId > 0) onAck?.(lastId)
        } else if (items.length > 0) {
          setSeenAt(items[items.length - 1].id)
        }
      }
      return next
    })
  }

  return (
    <div className="noticecenter" ref={rootRef}>
      <button
        type="button"
        className="icon-btn noticecenter__btn"
        onClick={toggle}
        aria-label={unread > 0 ? `通知中心（${unread} 条未读）` : '通知中心'}
        aria-expanded={open}
        title="通知中心：审批、任务、调度、提醒与命令通知"
      >
        <Icon name="alert" size={17} />
        {unread > 0 && <span className="noticecenter__dot" aria-hidden="true" />}
      </button>
      {open && (
        <div className="noticecenter__panel" role="dialog" aria-label="通知中心">
          <div className="noticecenter__head">
            <span>
              通知{historyAvailable ? '（后端历史）' : '（本次打开页面期间）'}
              {unread > 0 ? ` · ${unread} 条未读` : ''}
            </span>
            {!historyAvailable && items.length > 0 && (
              <button type="button" className="btn btn--ghost btn--tiny" onClick={onClear}>
                清空
              </button>
            )}
          </div>
          {sources.length > 1 && (
            <div className="noticecenter__filters" role="tablist" aria-label="通知来源筛选">
              <button
                type="button"
                className={`noticecenter__filter${sourceFilter === 'all' ? ' is-on' : ''}`}
                onClick={() => setSourceFilter('all')}
              >
                全部
              </button>
              {sources.map((source) => (
                <button
                  key={source || 'other'}
                  type="button"
                  className={`noticecenter__filter${sourceFilter === source ? ' is-on' : ''}`}
                  onClick={() => setSourceFilter(source)}
                >
                  {sourceLabel(source)}
                </button>
              ))}
            </div>
          )}
          {visibleRows.length === 0 ? (
            <p className="noticecenter__empty">
              还没有通知。审批请求、任务状态变化、调度触发与提醒会出现在这里。
            </p>
          ) : (
            <ul className="noticecenter__list">
              {[...visibleRows].reverse().map((row) => (
                <li
                  key={row.key}
                  className={`noticecenter__item${
                    historyAvailable && row.id > ackId ? ' is-unread' : ''
                  }${row.sessionId && onOpenSession ? ' is-link' : ''}`}
                  title={row.hint || row.type || undefined}
                  onClick={
                    row.sessionId && onOpenSession
                      ? () => {
                          setOpen(false)
                          onOpenSession(row.sessionId as string)
                        }
                      : undefined
                  }
                >
                  <div className="noticecenter__meta">
                    <span className="tag">{sourceLabel(row.source)}</span>
                    <span className="noticecenter__time">{clock(row.at)}</span>
                  </div>
                  <div className="noticecenter__text">{row.text}</div>
                </li>
              ))}
            </ul>
          )}
          <p className="noticecenter__hint">
            {historyAvailable
              ? persistent
                ? '通知历史由后端持久化。'
                : historyNote ||
                  '通知历史保存在后端服务进程内（最多 200 条，重启清空）；持久化通知由后端后续提供。'
              : '通知由后端推送；刷新页面后不保留历史（当前后端暂无通知历史接口）。'}
          </p>
        </div>
      )}
    </div>
  )
}
