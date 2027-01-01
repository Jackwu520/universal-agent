/**
 * 统一通知服务提供跨端站内记录。进程内实时动态是独立的兼容视图，
 * 它的数字游标不能与持久通知 ID 混用，打开面板也不能替用户确认站内通知。
 */

import { useCallback, useEffect, useRef, useState } from 'react'

import type { InboxNotification, NoticeHistoryItem } from '../../core/contracts/types'
import { formatClock } from '../../shared/format'
import { Icon } from '../../shared/Icon'
import { useClickOutside, useEscape } from '../../shared/useDismiss'

export interface NoticeRecord {
  id: number
  text: string
  source: string
  at: number
  hint?: string
  sessionId?: string | null
  taskId?: string | null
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
  onOpenTask?: (id: string) => void
  inbox?: InboxNotification[] | null
  loading?: boolean
  saving?: string | null
  error?: string
  onRefresh?: () => void
  onRetry?: () => void
  onMarkRead?: (id: string, read: boolean) => void
}

interface Row {
  key: string
  id: number | string
  text: string
  source: string
  at: number
  type: string
  sessionId: string | null
  taskId: string | null
  read?: boolean
  title?: string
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
  heartbeat: '心跳',
  proactive: '主动建议',
  agent: '智能体',
}

function sourceLabel(source: string): string {
  if (!source) return '通知'
  return SOURCE_LABEL[source] ?? source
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
    taskId: typeof item.data?.task_id === 'string' ? item.data.task_id : null,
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
    sessionId: item.sessionId ?? null,
    taskId: item.taskId ?? null,
  }))
}

function inboxRows(items: InboxNotification[]): Row[] {
  return items.map(item => ({
    key: `n-${item.id}`, id: item.id, text: item.body, title: item.title,
    source: item.source, type: item.type, at: toMillis(item.created_at),
    read: item.feedback.read, sessionId: item.session_id ?? null,
    // 早期恢复通知在无独立任务时用审批号作去重占位。
    taskId: item.task_id && item.task_id !== item.approval_id ? item.task_id : null,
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
  onOpenTask,
  inbox = null,
  loading = false,
  saving,
  error,
  onRefresh,
  onRetry,
  onMarkRead,
}: NoticeCenterProps) {
  const [open, setOpen] = useState(false)
  const [seenAt, setSeenAt] = useState(0)
  const [sourceFilter, setSourceFilter] = useState<string>('all')
  const [temporary, setTemporary] = useState(false)
  const rootRef = useRef<HTMLDivElement>(null)

  const showInbox = inbox !== null && !temporary
  const rows = showInbox ? inboxRows(inbox) : historyAvailable ? historyRows(history) : localRows(items)
  const temporaryUnread = historyAvailable
    ? (backendUnread ?? history.filter(row => row.id > ackId).length)
    : items.filter((item) => item.id > seenAt).length
  const unread = inbox !== null ? inbox.filter(note => !note.feedback.read).length : temporaryUnread
  const pageUnread = showInbox ? unread : temporaryUnread

  const sources = Array.from(new Set(rows.map((row) => row.source || '')))
  const activeSource = sources.includes(sourceFilter) ? sourceFilter : 'all'
  const visibleRows = rows.filter(
    (row) => activeSource === 'all' || (row.source || '') === activeSource,
  )

  const close = useCallback(() => setOpen(false), [])
  useClickOutside(rootRef, open, close, { event: 'mousedown' })
  useEscape(open, close, { target: 'document' })

  // 一次显式查看最多确认一次。旧后端可能在面板打开以后才返回 404。
  const acknowledged = useRef(false)
  const lastId = history.at(-1)?.id ?? 0
  useEffect(() => {
    if (!open || showInbox || acknowledged.current || !historyAvailable || !lastId) return
    if (inbox === null && loading) return
    acknowledged.current = true
    if (lastId > ackId) onAck?.(lastId)
  }, [open, showInbox, historyAvailable, lastId, inbox, loading, ackId, onAck])

  const viewTemporary = (next: boolean) => {
    acknowledged.current = false
    setSourceFilter('all')
    setTemporary(next)
    if (next && !historyAvailable && items.length > 0) {
      setSeenAt(items[items.length - 1].id)
    }
  }

  const toggle = () => {
    if (!open) {
      viewTemporary(inbox === null && !loading)
      onRefresh?.()
    }
    setOpen(!open)
  }

  const destination = (row: Row) => {
    const approval = row.source === 'approval' || row.type === 'approval_requested'
    if (row.taskId && onOpenTask && !(approval && row.sessionId)) {
      return { label: '查看任务', open: () => onOpenTask(row.taskId!) }
    }
    if (row.sessionId && onOpenSession) {
      return { label: '打开会话', open: () => onOpenSession(row.sessionId!) }
    }
    return null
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
        <Icon name="bell" size={17} />
        {unread > 0 && <span className="noticecenter__dot" aria-hidden="true" />}
      </button>
      {open && (
        <div className="noticecenter__panel" role="dialog" aria-label="通知中心">
          <div className="noticecenter__head">
            <span>
              {showInbox ? '站内通知' : historyAvailable ? '通知（后端历史）' : '通知（本次打开页面期间）'}
              {pageUnread > 0 ? ` · ${pageUnread} 条未读` : ''}
            </span>
            {onRefresh && <button type="button" className="btn btn--ghost btn--tiny" onClick={onRetry ?? onRefresh}>
              {loading ? '重新同步' : '刷新'}
            </button>}
            {!showInbox && !historyAvailable && items.length > 0 && (
              <button type="button" className="btn btn--ghost btn--tiny" onClick={onClear}>
                清空
              </button>
            )}
          </div>
          {inbox !== null && (
            <div className="noticecenter__filters" role="group" aria-label="通知记录类型">
              <button type="button" className={`noticecenter__filter${showInbox ? ' is-on' : ''}`} aria-pressed={showInbox} onClick={() => viewTemporary(false)}>站内收件箱</button>
              <button type="button" className={`noticecenter__filter${!showInbox ? ' is-on' : ''}`} aria-pressed={!showInbox} onClick={() => viewTemporary(true)}>临时动态</button>
            </div>
          )}
          {error && <p className="noticecenter__hint" role="alert">{error}</p>}
          {sources.length > 1 && (
            <div className="noticecenter__filters" role="tablist" aria-label="通知来源筛选">
              <button
                type="button"
                className={`noticecenter__filter${activeSource === 'all' ? ' is-on' : ''}`}
                onClick={() => setSourceFilter('all')}
              >
                全部
              </button>
              {sources.map((source) => (
                <button
                  key={source || 'other'}
                  type="button"
                  className={`noticecenter__filter${activeSource === source ? ' is-on' : ''}`}
                  onClick={() => setSourceFilter(source)}
                >
                  {sourceLabel(source)}
                </button>
              ))}
            </div>
          )}
          {visibleRows.length === 0 ? (
            <p className="noticecenter__empty">
              {loading ? '正在同步通知…' : error ? '暂时没有可显示的记录。' : showInbox ? '暂无站内通知。' : '暂无临时动态。'}
            </p>
          ) : (
            <ul className="noticecenter__list">
              {[...visibleRows].reverse().map((row) => {
                const target = destination(row)
                const unreadRow = row.read === false || (historyAvailable && typeof row.id === 'number' && row.id > ackId)
                return (
                <li
                  key={row.key}
                  className={`noticecenter__item${unreadRow ? ' is-unread' : ''}`}
                  title={row.hint || row.type || undefined}
                >
                  <div className="noticecenter__meta">
                    <span className="tag">{sourceLabel(row.source)}</span>
                    <span className="noticecenter__time">
                      {formatClock(row.at, { unit: 'millis' })}
                    </span>
                    {typeof row.id === 'string' && onMarkRead && (
                      <button type="button" className="btn btn--ghost btn--tiny" disabled={!!saving}
                        onClick={() => onMarkRead(String(row.id), !row.read)}>
                        {saving === row.id ? '保存中…' : row.read ? '标为未读' : '标为已读'}
                      </button>
                    )}
                  </div>
                  {row.title && row.title !== row.text && <strong className="noticecenter__title">{row.title}</strong>}
                  {target ? (
                    <button type="button" className="noticecenter__target" onClick={() => { close(); target.open() }}>
                      <span className="noticecenter__text">{row.text}</span>
                      <span className="noticecenter__go">{target.label} →</span>
                    </button>
                  ) : <div className="noticecenter__text">{row.text}</div>}
                </li>
                )
              })}
            </ul>
          )}
          <p className="noticecenter__hint">
            {showInbox ? '站内记录可跨设备补读。标为已读不会批准操作，也不代表系统推送已送达。' : historyAvailable
              ? persistent
                ? '通知历史由后端持久化。'
                : historyNote ||
                  '临时动态保存在后端进程内，重启清空。'
              : '通知由后端推送；刷新页面后不保留历史（当前后端暂无通知历史接口）。'}
          </p>
        </div>
      )}
    </div>
  )
}
