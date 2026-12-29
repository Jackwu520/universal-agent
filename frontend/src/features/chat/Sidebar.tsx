import { useCallback, useEffect, useMemo, useRef, useState, type ReactNode } from 'react'
import { createPortal } from 'react-dom'

import { api } from '../../core/api/client'
import type { AvatarMood } from '../../avatar/AvatarStage'
import type { AgentCard, SessionMeta, WorktreeInfo } from '../../core/contracts/types'
import { STATUS_TEXT } from '../companion/CompanionView'
import { confirmRemove } from '../../shared/confirm'
import { Icon } from '../../shared/Icon'
import { baseName } from '../../shared/path'
import { useClickOutside, useEscape } from '../../shared/useDismiss'

/**
 * 对话工作区侧栏。普通对话内嵌主导航，角色模式沿用独立导航。
 * 按项目文件夹分组、可折叠，搜索、重命名、删除、运行中/待审批状态点保持不变。
 */
interface SidebarProps {
  navigation?: ReactNode
  tools?: ReactNode
  onCollapse?: () => void
  onCreateGroup?: () => void
  sessions: SessionMeta[]
  currentId: string | null
  /** 窄屏抽屉展开态（桌面端常驻）。 */
  open: boolean
  onClose: () => void
  onSelect: (id: string) => void
  onCreate: () => void
  onRename: (id: string, title: string) => void
  onDelete: (id: string) => void
  /** 当前有会话在跑：行尾显示转圈（没有该会话的实时状态时不传）。 */
  runningId?: string | null
  /** 当前有会话在等待审批：行尾显示红点。 */
  approvalId?: string | null
  /** 工作区分组右键菜单「查看文件」：打开中间代码工作区（浏览当前工作区目录）。 */
  onViewFiles?: (root?: string | null) => void
  /** 是否正处在「阿墨」会话形态（侧栏置顶项高亮）。 */
  companionActive?: boolean
  /** 阿墨此刻的状态（置顶项上的状态文字）。 */
  companionMood?: AvatarMood
  /** 点置顶的「阿墨」：进入 / 回到阿墨会话。不传则不显示置顶项。 */
  onOpenCompanion?: () => void
  /** 本机探索到且已启用的智能体（侧栏「智能体」分组展示）。 */
  agents?: AgentCard[]
  /** 打开智能体发现页（点「发现更多」或某个智能体）。不传则不显示该分组。 */
  onOpenAgents?: () => void
}

interface SessionGroup {
  key: string
  label: string
  personal: boolean
  items: SessionMeta[]
  latest: number
}

const COLLAPSED_KEY = 'ua.sidebar.collapsed'

function readCollapsed(): Record<string, boolean> {
  try {
    const raw = localStorage.getItem(COLLAPSED_KEY)
    if (!raw) return {}
    const parsed: unknown = JSON.parse(raw)
    if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) return {}
    const out: Record<string, boolean> = {}
    for (const [key, value] of Object.entries(parsed as Record<string, unknown>)) {
      if (value === true) out[key] = true
    }
    return out
  } catch {
    return {}
  }
}

function folderLabel(cwd: string): { key: string; label: string } {
  const normalized = cwd.replace(/\\/g, '/').replace(/\/+$/, '')
  // baseName 与旧写法（normalized 按 `/` 切后取末段、回退 normalized）等价；
  // 空值/纯分隔符归一后没有末段，仍落到「项目」。
  const label = baseName(cwd) || '项目'
  return { key: normalized || label, label }
}

/** 会话归属的项目分组：个人会话单列，其余按工作区目录（worktree 归回源仓库）聚合。 */
function groupOf(
  item: SessionMeta,
  worktrees: Record<string, WorktreeInfo>,
): { key: string; label: string; personal: boolean } {
  if (item.personal === true || !item.cwd) {
    return { key: '__personal__', label: '个人会话', personal: true }
  }
  const root = worktrees[item.session_id]?.source_workspace || item.cwd
  return { ...folderLabel(root), personal: false }
}

export function Sidebar({
  navigation,
  tools,
  onCollapse,
  onCreateGroup,
  sessions,
  currentId,
  open,
  onClose,
  onSelect,
  onCreate,
  onRename,
  onDelete,
  runningId = null,
  approvalId = null,
  onViewFiles,
  companionActive = false,
  companionMood = 'idle',
  onOpenCompanion,
  agents = [],
  onOpenAgents,
}: SidebarProps) {
  const [query, setQuery] = useState('')
  const [editing, setEditing] = useState<string | null>(null)
  const [draft, setDraft] = useState('')
  const [collapsed, setCollapsed] = useState<Record<string, boolean>>(readCollapsed)
  // 工作区分组右键菜单：只在右键工作区（非个人会话）分组时出现。
  const [menu, setMenu] = useState<{
    x: number
    y: number
    label: string
    cwd: string | null
  } | null>(null)
  const menuRef = useRef<HTMLDivElement | null>(null)
  const [worktrees, setWorktrees] = useState<Record<string, WorktreeInfo>>({})

  useEffect(() => {
    let cancelled = false
    api
      .worktrees?.()
      .then((view) => {
        if (cancelled) return
        setWorktrees(
          Object.fromEntries((view.items ?? []).map((item) => [item.session_id, item])),
        )
      })
      .catch(() => {
        if (!cancelled) setWorktrees({})
      })
    return () => {
      cancelled = true
    }
  }, [sessions])

  const closeMenu = useCallback(() => setMenu(null), [])
  useClickOutside(menuRef, Boolean(menu), closeMenu, {
    target: 'window',
    event: 'pointerdown',
    capture: true,
  })
  useEscape(Boolean(menu), closeMenu)
  useEscape(Boolean(navigation && open && !menu), onClose)
  useEffect(() => {
    if (!menu) return
    window.addEventListener('blur', closeMenu)
    window.addEventListener('resize', closeMenu)
    window.addEventListener('scroll', closeMenu, true)
    return () => {
      window.removeEventListener('blur', closeMenu)
      window.removeEventListener('resize', closeMenu)
      window.removeEventListener('scroll', closeMenu, true)
    }
  }, [menu, closeMenu])

  const openGroupMenu = (event: React.MouseEvent, group: SessionGroup) => {
    if (group.personal || !onViewFiles) return
    event.preventDefault()
    // 估算菜单尺寸，贴边时往里收，避免溢出视口。
    const x = Math.min(event.clientX, Math.max(8, window.innerWidth - 176))
    const y = Math.min(event.clientY, Math.max(8, window.innerHeight - 48))
    setMenu({ x, y, label: group.label, cwd: group.items[0]?.cwd ?? null })
  }

  const toggleGroup = (key: string) => {
    setCollapsed((prev) => {
      const next = { ...prev, [key]: !prev[key] }
      if (!next[key]) delete next[key]
      try {
        localStorage.setItem(COLLAPSED_KEY, JSON.stringify(next))
      } catch {
        // 隐私模式写不进去：本次会话内仍然生效。
      }
      return next
    })
  }

  const visible = useMemo(() => {
    const keyword = query.trim().toLowerCase()
    const sorted = [...sessions].sort((a, b) => timeOf(b.created) - timeOf(a.created))
    if (!keyword) return sorted
    return sorted.filter((item) => {
      const group = groupOf(item, worktrees)
      return `${item.title ?? ''} ${item.session_id} ${group.label}`.toLowerCase().includes(keyword)
    })
  }, [sessions, query, worktrees])

  // 按项目文件夹分组：项目在前（最近活跃的靠前），个人会话殿后。
  const groups = useMemo<SessionGroup[]>(() => {
    const buckets = new Map<string, SessionGroup>()
    for (const item of visible) {
      const info = groupOf(item, worktrees)
      const existing = buckets.get(info.key)
      if (existing) {
        existing.items.push(item)
        existing.latest = Math.max(existing.latest, timeOf(item.created))
      } else {
        buckets.set(info.key, {
          ...info,
          items: [item],
          latest: timeOf(item.created),
        })
      }
    }
    return Array.from(buckets.values()).sort((a, b) => {
      if (a.personal !== b.personal) return a.personal ? 1 : -1
      return b.latest - a.latest
    })
  }, [visible, worktrees])

  const commit = () => {
    if (editing) {
      const title = draft.trim()
      if (title) onRename(editing, title)
    }
    setEditing(null)
  }

  const searching = query.trim().length > 0

  const companionButton = onOpenCompanion && (
    <button
      type="button"
      className={`pinchat${companionActive ? ' is-active' : ''}`}
      onClick={onOpenCompanion}
      aria-label="阿墨会话"
      aria-current={companionActive ? 'page' : undefined}
      title="阿墨：和人物一起做事"
    >
      <span className="pinchat__ava" aria-hidden="true">
        <img src="/whale-head.png" alt="" draggable={false} />
      </span>
      <span className="pinchat__txt">
        <b>阿墨</b>
        <span className={`pinchat__state is-${companionMood}`}>
          <i aria-hidden="true" />
          {STATUS_TEXT[companionMood]}
        </span>
      </span>
    </button>
  )

  return (
    <aside className={`sidebar${open ? ' is-open' : ''}`} aria-label="会话">
      {!navigation && companionButton}
      {!navigation && onOpenAgents && (
        <div className="sidebar__agents" aria-label="智能体">
          <div className="sidebar__agents-head">
            <span className="sidebar__eyebrow">智能体</span>
            <button
              type="button"
              className="sidebar__agents-more"
              onClick={onOpenAgents}
              title="查看全部可发现的智能体"
            >
              发现更多
            </button>
          </div>
          {agents.length > 0 ? (
            <div className="sidebar__agents-list">
              {agents.slice(0, 5).map((agent) => (
                <button
                  key={agent.id}
                  type="button"
                  className="agentchip"
                  onClick={onOpenAgents}
                  title={`${agent.name}${agent.version ? ` ${agent.version}` : ''} · ${agent.description}`}
                >
                  <span className="agentchip__badge" aria-hidden="true">
                    {(agent.name || '?').slice(0, 1).toUpperCase()}
                  </span>
                  <span className="agentchip__name">{agent.name}</span>
                  <span className="agentchip__dot" aria-hidden="true" />
                </button>
              ))}
              {agents.length > 5 && (
                <button
                  type="button"
                  className="sidebar__agents-rest"
                  onClick={onOpenAgents}
                >
                  还有 {agents.length - 5} 个…
                </button>
              )}
            </div>
          ) : (
            <button type="button" className="sidebar__agents-empty" onClick={onOpenAgents}>
              探索本机可用的智能体…
            </button>
          )}
        </div>
      )}
      <div className="sidebar__top">
        <div className="sidebar__toprow">
          {navigation ? (
            <strong className="console-brand"><span className="amo-mark" />Universal Agent</strong>
          ) : (
            <span className="sidebar__eyebrow">会话</span>
          )}
          <button
            className="icon-btn sidebar__close"
            onClick={onCollapse ?? onClose}
            title="收起会话栏"
            aria-label="收起侧边栏"
            type="button"
          >
            <Icon name={navigation ? 'panel' : 'x'} size={16} />
          </button>
        </div>

        <button className="newchat" onClick={onCreate} type="button">
          <Icon name="plus" size={16} />
          新建会话
          {navigation && <kbd aria-hidden="true">Ctrl I</kbd>}
        </button>

        <label className="searchbox">
          <Icon name="search" size={15} className="searchbox__icon" />
          <input
            className="searchbox__input"
            data-sidebar-search
            placeholder={navigation ? '搜索会话' : '搜索会话、项目'}
            aria-label="搜索会话"
            value={query}
            onChange={(event) => setQuery(event.target.value)}
          />
          {query.length > 0 ? (
            <button
              className="searchbox__clear"
              type="button"
              onClick={() => setQuery('')}
              aria-label="清空搜索"
              title="清空"
            >
              <Icon name="x" size={12} />
            </button>
          ) : (
            <kbd className="searchbox__kbd" aria-hidden="true">
              Ctrl K
            </kbd>
          )}
        </label>
      </div>

      {navigation && (
        <div className="console-links">
          <div className="console-collaboration">
            <button type="button" onClick={onCreateGroup} title="新建多智能体群聊">
              <Icon name="users" size={17} />智能体协作
            </button>
            <button type="button" className="icon-btn" onClick={onOpenAgents}
              aria-label="发现更多" title="发现和管理本机智能体">
              <Icon name="sliders" size={15} />
            </button>
          </div>
          {navigation}
          <button type="button" onClick={() => onViewFiles?.()} title="浏览工作区文件">
            <Icon name="book" size={17} />工作区文件
          </button>
        </div>
      )}
      <nav className="session-list" aria-label="会话列表">
        <div className="session-list__label">{navigation ? '会话与项目' : '历史会话'}</div>
        {visible.length === 0 && (
          <div className="session-empty">
            <Icon name="message" size={18} />
            <span>{sessions.length === 0 ? '还没有会话' : '没有匹配的会话'}</span>
          </div>
        )}

        {groups.map((group) => {
          const isCollapsed = !searching && collapsed[group.key] === true
          const groupIcon = group.personal ? 'message' : isCollapsed ? 'folder' : 'folderOpen'
          return (
            <div
              className={`sgroup${isCollapsed ? ' is-collapsed' : ''}`}
              key={group.key}
              data-project={group.label}
            >
              <button
                type="button"
                className="sgroup__head"
                aria-expanded={!isCollapsed}
                onClick={() => toggleGroup(group.key)}
                onContextMenu={(event) => openGroupMenu(event, group)}
                title={group.personal ? '个人会话' : `项目：${group.label}`}
              >
                <Icon name={groupIcon} size={14} />
                <span className="sgroup__name">{group.label}</span>
                <span className="sgroup__count">{group.items.length}</span>
                <Icon name="chevronDown" size={13} className="sgroup__chev" />
              </button>

              {!isCollapsed && (
                <div className="sgroup__items">
                  {group.items.map((item) => {
                    const active = item.session_id === currentId && !companionActive
                    const title = item.title || '未命名会话'
                    const running = runningId === item.session_id
                    const waiting = !running && approvalId === item.session_id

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
                        {item.kind === 'group' && (
                          <span className="session-item__group" title="多智能体群聊">
                            群聊
                          </span>
                        )}
                        {worktrees[item.session_id] && (
                          <span
                            className="session-item__wt"
                            title={`Git Worktree ${worktrees[item.session_id].branch ?? ''}：${worktrees[item.session_id].path}`}
                          >
                            worktree
                          </span>
                        )}
                        {(running || waiting) && (
                          <span className="session-item__state">
                            {running ? (
                              <span
                                className="session-spin"
                                role="status"
                                aria-label="运行中"
                              />
                            ) : (
                              <span
                                className="session-dot"
                                role="status"
                                aria-label="等待批准"
                                title="等待批准"
                              />
                            )}
                          </span>
                        )}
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
                              confirmRemove(
                                title,
                                '它会移入 _trash 目录，可手动恢复。',
                                () => onDelete(item.session_id),
                                { kind: '会话' },
                              )
                            }}
                          >
                            <Icon name="trash" size={13} />
                          </button>
                        </span>
                      </div>
                    )
                  })}
                </div>
              )}
            </div>
          )
        })}
      </nav>

      <div className="sidebar__footer">
        {navigation ? (
          <>{companionButton}{tools}</>
        ) : (
          <span className="sidebar__count">{sessions.length} 个会话</span>
        )}
      </div>

      {menu &&
        onViewFiles &&
        createPortal(
          <div
            ref={menuRef}
            className="ctxmenu"
            role="menu"
            aria-label={`${menu.label} 工作区操作`}
            style={{ left: menu.x, top: menu.y }}
            onContextMenu={(event) => event.preventDefault()}
          >
            <button
              type="button"
              className="ctxmenu__item"
              role="menuitem"
              autoFocus
              onClick={() => {
                setMenu(null)
                onViewFiles(menu.cwd)
              }}
            >
              <Icon name="folderOpen" size={14} />
              <span>查看文件</span>
            </button>
          </div>,
          document.body,
        )}
    </aside>
  )
}

function timeOf(iso: string): number {
  const value = new Date(iso).getTime()
  return Number.isNaN(value) ? 0 : value
}

function relative(iso: string): string {
  const created = new Date(iso).getTime()
  if (Number.isNaN(created)) return ''
  const diff = Date.now() - created
  const minute = 60_000
  if (diff < minute) return '刚刚'
  if (diff < 60 * minute) return `${Math.floor(diff / minute)} 分钟前`
  if (diff < 24 * 60 * minute) return `${Math.floor(diff / (60 * minute))} 小时前`
  if (diff < 7 * 24 * 60 * minute) return `${Math.floor(diff / (24 * 60 * minute))} 天前`
  const date = new Date(created)
  return `${date.getMonth() + 1}月${date.getDate()}日`
}
