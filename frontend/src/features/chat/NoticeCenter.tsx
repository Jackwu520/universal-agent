/**
 * 通知中心：把 `/notices` 长连接推来的通知留在界面上可回看。
 *
 * 后端只推瞬时事件（没有通知历史接口），toast 5 秒就消失；后台任务完成/暂停/阻塞、
 * 提醒触发、核验等待人工确认这些通知一旦没看见就没了。这里只在本页会话内保留
 * 最近若干条（刷新后清空），不是第二套通知存储——不持久化、不重放、不据此改任务状态。
 */

import { useEffect, useRef, useState } from 'react'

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
  onClear: () => void
}

const SOURCE_LABEL: Record<string, string> = {
  reminder: '提醒',
  command: '命令',
  driver: '后台任务',
  error: '错误',
  turn: '对话',
}

function sourceLabel(source: string): string {
  if (!source) return '通知'
  return SOURCE_LABEL[source] ?? source
}

function clock(at: number): string {
  const date = new Date(at)
  const pad = (n: number) => String(n).padStart(2, '0')
  return `${pad(date.getHours())}:${pad(date.getMinutes())}:${pad(date.getSeconds())}`
}

export function NoticeCenter({ items, onClear }: NoticeCenterProps) {
  const [open, setOpen] = useState(false)
  const [seenAt, setSeenAt] = useState(0)
  const rootRef = useRef<HTMLDivElement>(null)

  const unread = items.filter((item) => item.id > seenAt).length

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
      if (next && items.length > 0) setSeenAt(items[items.length - 1].id)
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
        title="通知中心：提醒、后台任务与命令通知"
      >
        <Icon name="alert" size={17} />
        {unread > 0 && <span className="noticecenter__dot" aria-hidden="true" />}
      </button>
      {open && (
        <div className="noticecenter__panel" role="dialog" aria-label="通知中心">
          <div className="noticecenter__head">
            <span>通知（本次打开页面期间）</span>
            {items.length > 0 && (
              <button type="button" className="btn btn--ghost btn--tiny" onClick={onClear}>
                清空
              </button>
            )}
          </div>
          {items.length === 0 ? (
            <p className="noticecenter__empty">
              还没有通知。后台任务完成、提醒触发与斜杠命令结果会出现在这里。
            </p>
          ) : (
            <ul className="noticecenter__list">
              {[...items].reverse().map((item) => (
                <li key={item.id} className="noticecenter__item" title={item.hint}>
                  <div className="noticecenter__meta">
                    <span className="tag">{sourceLabel(item.source)}</span>
                    <span className="noticecenter__time">{clock(item.at)}</span>
                  </div>
                  <div className="noticecenter__text">{item.text}</div>
                </li>
              ))}
            </ul>
          )}
          <p className="noticecenter__hint">
            通知由后端推送；刷新页面后不保留历史（后端暂无通知历史接口）。
          </p>
        </div>
      )}
    </div>
  )
}
