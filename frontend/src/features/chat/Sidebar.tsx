import { useMemo, useState } from 'react'

import type { SessionMeta } from '../../core/contracts/types'
import { Icon } from '../../shared/Icon'
import { WorkspaceSwitcher } from '../workspace/WorkspaceSwitcher'

export type SidebarView = 'chat' | 'tasks' | 'ops'

interface SidebarProps {
  sessions: SessionMeta[]
  currentId: string | null
  view: SidebarView
  open: boolean
  onClose: () => void
  onSelect: (id: string) => void
  onCreate: () => void
  onRename: (id: string, title: string) => void
  onDelete: (id: string) => void
  /** 左侧导航 —— 任务中心（TASK-05 / TASK-07）。 */
  onOpenTasks: () => void
  /** FE-04：统一操作台（记忆 / 经验 / 调度 / 后台作业 / 运行与上下文）。 */
  onOpenOps?: () => void
  /** 工作区切换成功后让文件树缓存失效。 */
  onWorkspaceSwitched: () => void
  /** 设置对话框由 App 持有：侧栏底部这一枚按钮与顶栏齿轮指向同一个入口。 */
  onOpenSettings: () => void
}

export function Sidebar({
  sessions,
  currentId,
  view,
  open,
  onClose,
  onSelect,
  onCreate,
  onRename,
  onDelete,
  onOpenTasks,
  onOpenOps,
  onWorkspaceSwitched,
  onOpenSettings,
}: SidebarProps) {
  const [query, setQuery] = useState('')
  const [editing, setEditing] = useState<string | null>(null)
  const [draft, setDraft] = useState('')

  const visible = useMemo(() => {
    const keyword = query.trim().toLowerCase()
    if (!keyword) return sessions
    return sessions.filter((item) =>
      `${item.title ?? ''} ${item.session_id}`.toLowerCase().includes(keyword),
    )
  }, [sessions, query])

  // 按时间分组，"今天 / 昨天 / 本周 / 更早"四段。
  // 会话一多，一条平铺的列表就没有可扫读的结构，找上周那个会话只能靠翻。
  const groups = useMemo(() => {
    const buckets = new Map<string, SessionMeta[]>()
    for (const item of visible) {
      const label = dayBucket(item.created)
      const list = buckets.get(label)
      if (list) list.push(item)
      else buckets.set(label, [item])
    }
    return Array.from(buckets.entries())
  }, [visible])

  const commit = () => {
    if (editing) {
      const title = draft.trim()
      if (title) onRename(editing, title)
    }
    setEditing(null)
  }

  return (
    <aside className={`sidebar${open ? ' is-open' : ''}`}>
      <div className="sidebar__top">
        <div className="sidebar__toprow">
          <span className="sidebar__eyebrow">工作台</span>
          <button
            className="icon-btn sidebar__close"
            onClick={onClose}
            title="收起侧边栏"
            aria-label="收起侧边栏"
            type="button"
          >
            <Icon name="x" size={16} />
          </button>
        </div>

        <button className="newchat" onClick={onCreate} type="button">
          <Icon name="plus" size={16} />
          新建会话
        </button>

        <label className="searchbox">
          <Icon name="search" size={15} className="searchbox__icon" />
          <input
            className="searchbox__input"
            placeholder="搜索会话"
            aria-label="搜索会话"
            value={query}
            onChange={(event) => setQuery(event.target.value)}
          />
          {query.length > 0 && (
            <button
              className="searchbox__clear"
              type="button"
              onClick={() => setQuery('')}
              aria-label="清空搜索"
              title="清空"
            >
              <Icon name="x" size={12} />
            </button>
          )}
        </label>

        <nav className="sidenav" aria-label="主导航">
          <button
            type="button"
            className={`sidenav__item${view === 'tasks' ? ' is-on' : ''}`}
            aria-current={view === 'tasks' ? 'page' : undefined}
            onClick={onOpenTasks}
          >
            <Icon name="zap" size={15} />
            <span>任务中心</span>
          </button>
          {onOpenOps && (
            <button
              type="button"
              className={`sidenav__item${view === 'ops' ? ' is-on' : ''}`}
              aria-current={view === 'ops' ? 'page' : undefined}
              onClick={onOpenOps}
            >
              <Icon name="sliders" size={15} />
              <span>操作台</span>
            </button>
          )}
        </nav>
      </div>

      <nav className="session-list" aria-label="会话列表">
        <div className="session-list__label">历史会话</div>
        {visible.length === 0 && (
          <div className="session-empty">
            <Icon name="message" size={18} />
            <span>{sessions.length === 0 ? '还没有会话' : '没有匹配的会话'}</span>
          </div>
        )}

        {groups.map(([label, items]) => (
          <div className="session-group" key={label}>
            <div className="session-group__label">{label}</div>
            {items.map((item) => {
              const active = item.session_id === currentId && view === 'chat'
              const title = item.title || '未命名会话'

              if (editing === item.session_id) {
                return (
                  <input
                    key={item.session_id}
                    className="session-rename"
                    autoFocus
                    value={draft}
                    aria-label="会话标题"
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
                  aria-current={active ? 'page' : undefined}
                  onKeyDown={(event) => {
                    if (event.key === 'Enter' || event.key === ' ') {
                      event.preventDefault()
                      onSelect(item.session_id)
                    }
                  }}
                >
                  <span className="session-item__title">{title}</span>
                  <span className="session-item__time">{relative(item.created)}</span>
                  <span className="session-item__ops">
                    <button
                      className="icon-btn"
                      title="重命名"
                      aria-label={`重命名 ${title}`}
                      type="button"
                      onClick={(event) => {
                        event.stopPropagation()
                        setEditing(item.session_id)
                        setDraft(title)
                      }}
                    >
                      <Icon name="pencil" size={13} />
                    </button>
                    <button
                      className="icon-btn icon-btn--danger"
                      title="删除"
                      aria-label={`删除 ${title}`}
                      type="button"
                      onClick={(event) => {
                        event.stopPropagation()
                        if (
                          window.confirm(
                            `删除会话「${title}」？\n它会移入 _trash 目录，可手动恢复。`,
                          )
                        ) {
                          onDelete(item.session_id)
                        }
                      }}
                    >
                      <Icon name="trash" size={13} />
                    </button>
                  </span>
                </div>
              )
            })}
          </div>
        ))}
      </nav>

      <div className="sidebar__footer">
        <WorkspaceSwitcher onSwitched={onWorkspaceSwitched} />
        <div className="sidebar__footrow">
          <span className="sidebar__count">{sessions.length} 个会话</span>
          <button
            type="button"
            className="sidebar__action"
            title="模型、主题、角色与高级设置"
            onClick={onOpenSettings}
          >
            <Icon name="settings" size={14} />
            设置
          </button>
        </div>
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

/** 会话按自然日归档，避免"3 天前 / 2 周前"这种要靠心算的标签。 */
function dayBucket(iso: string): string {
  const created = new Date(iso).getTime()
  if (Number.isNaN(created)) return '更早'
  const now = new Date()
  const midnight = new Date(now.getFullYear(), now.getMonth(), now.getDate()).getTime()
  const day = 86_400_000
  if (created >= midnight) return '今天'
  if (created >= midnight - day) return '昨天'
  if (created >= midnight - 6 * day) return '本周'
  return '更早'
}
