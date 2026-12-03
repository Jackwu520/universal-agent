import { useMemo, useState } from 'react'

import type { SessionMeta } from '../lib/types'

interface SidebarProps {
  sessions: SessionMeta[]
  currentId: string | null
  onSelect: (id: string) => void
  onCreate: () => void
  onRename: (id: string, title: string) => void
  onDelete: (id: string) => void
}

export function Sidebar({
  sessions,
  currentId,
  onSelect,
  onCreate,
  onRename,
  onDelete,
}: SidebarProps) {
  const [query, setQuery] = useState('')
  const [editing, setEditing] = useState<string | null>(null)
  const [draft, setDraft] = useState('')

  const visible = useMemo(() => {
    const keyword = query.trim().toLowerCase()
    if (!keyword) return sessions
    return sessions.filter((item) => (item.title ?? item.session_id).toLowerCase().includes(keyword))
  }, [sessions, query])

  const commit = () => {
    if (editing) {
      const title = draft.trim()
      if (title) onRename(editing, title)
    }
    setEditing(null)
  }

  return (
    <aside className="sidebar">
      <div className="sidebar__brand">
        <div className="sidebar__logo" />
        <span>Universal Agent</span>
      </div>

      <div className="sidebar__actions">
        <button className="btn btn--primary btn--grow" onClick={onCreate} type="button">
          + 新建会话
        </button>
      </div>

      <input
        className="search"
        placeholder="搜索会话"
        value={query}
        onChange={(event) => setQuery(event.target.value)}
      />

      <div className="session-list">
        {visible.length === 0 && (
          <div className="small faint" style={{ padding: '10px 8px' }}>
            {sessions.length === 0 ? '还没有会话' : '没有匹配的会话'}
          </div>
        )}
        {visible.map((item) => {
          const active = item.session_id === currentId
          const title = item.title || '未命名会话'

          if (editing === item.session_id) {
            return (
              <input
                key={item.session_id}
                className="search"
                style={{ margin: '2px 0' }}
                autoFocus
                value={draft}
                onChange={(event) => setDraft(event.target.value)}
                onBlur={commit}
                onKeyDown={(event) => {
                  if (event.key === 'Enter') commit()
                  if (event.key === 'Escape') setEditing(null)
                }}
              />
            )
          }

          return (
            <div
              key={item.session_id}
              className={`session-item${active ? ' active' : ''}`}
              onClick={() => onSelect(item.session_id)}
              role="button"
              tabIndex={0}
              onKeyDown={(event) => {
                if (event.key === 'Enter') onSelect(item.session_id)
              }}
            >
              <span className="session-item__title">{title}</span>
              <span className="session-item__time">{relative(item.created)}</span>
              <span className="session-item__ops">
                <button
                  className="icon-btn"
                  title="重命名"
                  type="button"
                  onClick={(event) => {
                    event.stopPropagation()
                    setEditing(item.session_id)
                    setDraft(title)
                  }}
                >
                  ✎
                </button>
                <button
                  className="icon-btn"
                  title="删除"
                  type="button"
                  onClick={(event) => {
                    event.stopPropagation()
                    if (window.confirm(`删除会话「${title}」？\n它会移入 _trash 目录，可手动恢复。`)) {
                      onDelete(item.session_id)
                    }
                  }}
                >
                  🗑
                </button>
              </span>
            </div>
          )
        })}
      </div>

      <div className="sidebar__footer">
        <span className="small faint grow">{sessions.length} 个会话</span>
      </div>
    </aside>
  )
}

function relative(iso: string): string {
  const created = new Date(iso).getTime()
  if (Number.isNaN(created)) return ''
  const diff = Date.now() - created
  const minute = 60_000
  if (diff < minute) return '刚刚'
  if (diff < 60 * minute) return `${Math.floor(diff / minute)} 分前`
  if (diff < 24 * 60 * minute) return `${Math.floor(diff / (60 * minute))} 小时前`
  const date = new Date(created)
  return `${date.getMonth() + 1}-${String(date.getDate()).padStart(2, '0')}`
}
