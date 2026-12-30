import { Robot } from '../../avatar/Robot'
import { useCallback, useEffect, useMemo, useRef, useState, type ReactNode } from 'react'
import { createPortal } from 'react-dom'

import { api } from '../../core/api/client'
import type { AvatarMood } from '../../avatar/AvatarStage'
import type { AgentCard, SessionMeta, WorkspaceOption, WorktreeInfo } from '../../core/contracts/types'
import { confirmRemove } from '../../shared/confirm'
import { Icon } from '../../shared/Icon'
import { baseName } from '../../shared/path'
import { useClickOutside, useEscape } from '../../shared/useDismiss'

/** 阿墨此刻的状态标签（侧栏底部状态条用）。 */
const STATUS_TEXT: Record<AvatarMood, string> = {
  idle: '待命中',
  streaming: '正在回复',
  tool: '正在调用工具',
  approval: '等你批准',
  error: '出了点问题',
  done: '已完成',
}

/**
 * 对话工作区侧栏。普通对话内嵌主导航。
 * 按项目文件夹分组、可折叠，搜索、重命名、删除、运行中/待审批状态点保持不变。
 */
interface SidebarProps {
  teamMode?: boolean
  onChatHome?: () => void
  onMonitor?: () => void
  navigation?: ReactNode
  tools?: ReactNode
  onCollapse?: () => void
  sessions: SessionMeta[]
  currentId: string | null
  /** 窄屏抽屉展开态（桌面端常驻）。 */
  open: boolean
  onClose: () => void
  onSelect: (id: string) => void
  onNewWorkspace?: () => void
  onCreate: () => void
  onRename: (id: string, title: string) => void
  onDelete: (id: string) => void
  /** 当前有会话在跑：行尾显示转圈（没有该会话的实时状态时不传）。 */
  runningId?: string | null
  /** 当前有会话在等待审批：行尾显示红点。 */
  approvalId?: string | null
  /** 工作区分组右键菜单「查看文件」：打开中间代码工作区（浏览当前工作区目录）。 */
  onViewFiles?: (root?: string | null) => void
  /** 已归属工作区会话项右键菜单「移出工作区归属」：解绑回个人分组。 */
  onDetachSession?: (sessionId: string) => Promise<void> | void
  /** 拖拽会话到其他工作区分组：把会话切换挂载到该工作区。 */
  onMoveSession?: (sessionId: string, workspacePath: string) => Promise<void> | void
  /** 阿墨此刻的状态（底部状态条展示，仅信息展示，不再跳转角色页面）。 */
  companionMood?: AvatarMood
  /** 本机探索到且已启用的智能体（侧栏「智能体」分组展示）。 */
  agents?: AgentCard[]
  /** 打开智能体发现页（点「发现更多」或某个智能体）。不传则不显示该分组。 */
  onOpenAgents?: () => void
  /** 图标轨「协作」：新建多智能体群聊。 */
  onCreateGroup?: () => void
  /** 图标轨「任务」：打开任务中心。 */
  onOpenTasks?: () => void
  /** 图标轨「主动」：打开主动服务。 */
  onOpenProactive?: () => void
  /** 图标轨「设置」。 */
  onOpenSettings?: () => void
  /** 图标轨当前高亮项。 */
  activeRail?: 'tasks' | 'proactive' | 'files' | 'settings'
  /** 任务中心待处理数量（有值且大于 0 时在任务图标上显示徽标）。 */
  pendingCount?: number
}

interface SessionGroup {
  key: string
  label: string
  personal: boolean
  /** 项目分组的根目录路径（个人分组为 null），拖拽投放时用于切工作区。 */
  path: string | null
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

/** 路径归一：统一斜杠、去尾斜杠；Windows 盘符路径大小写不敏感。 */
function normPath(path: string): string {
  const normalized = path.replace(/\\/g, '/').replace(/\/+$/, '')
  return /^[a-zA-Z]:/.test(normalized) ? normalized.toLowerCase() : normalized
}

function samePath(a: string, b: string): boolean {
  return normPath(a) === normPath(b)
}

/** 会话归属的项目分组：个人会话单列，其余按工作区目录（worktree 归回源仓库）聚合。 */
function groupOf(
  item: SessionMeta,
  worktrees: Record<string, WorktreeInfo>,
): { key: string; label: string; personal: boolean; path: string | null } {
  if (item.personal === true || !item.cwd) {
    return { key: '__personal__', label: '个人会话', personal: true, path: null }
  }
  const root = worktrees[item.session_id]?.source_workspace || item.cwd
  return { ...folderLabel(root), personal: false, path: root }
}

export function Sidebar({
  navigation,
  tools,
  onCollapse,
  sessions,
  currentId,
  open,
  onClose,
  onSelect,
  onNewWorkspace,
  onCreate,
  onRename,
  onDelete,
  runningId = null,
  approvalId = null,
  onViewFiles,
  onDetachSession,
  onMoveSession,
  companionMood,
  agents = [],
  onOpenAgents,
  onCreateGroup, teamMode, onChatHome, onMonitor,
  onOpenTasks,
  onOpenProactive,
  onOpenSettings,
  activeRail,
  pendingCount = 0,
}: SidebarProps) {
  const [query, setQuery] = useState('')
  const [editing, setEditing] = useState<string | null>(null)
  const [draft, setDraft] = useState('')
  const [collapsed, setCollapsed] = useState<Record<string, boolean>>(readCollapsed)
  // 右键菜单：工作区分组（查看文件）与已归属工作区的会话项（移出归属）共用一套弹层。
  type SidebarMenu =
    | { kind: 'group'; x: number; y: number; label: string; cwd: string | null }
    | { kind: 'session'; x: number; y: number; label: string; sessionId: string }
  const [menu, setMenu] = useState<SidebarMenu | null>(null)
  const menuRef = useRef<HTMLDivElement | null>(null)
  const [worktrees, setWorktrees] = useState<Record<string, WorktreeInfo>>({})
  // 会话拖拽到其他工作区：拖拽期间才拉取可选工作区清单（给没有会话的分组补投放位）。
  const [dragging, setDragging] = useState<SessionMeta | null>(null)
  const [dropKey, setDropKey] = useState<string | null>(null)
  const [workspaceOptions, setWorkspaceOptions] = useState<WorkspaceOption[]>([])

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
    setMenu({ kind: 'group', x, y, label: group.label, cwd: group.items[0]?.cwd ?? null })
  }

  const openSessionMenu = (event: React.MouseEvent, item: SessionMeta) => {
    // 群聊必须保留项目工作区，不提供「移出工作区归属」。
    if (item.personal || !item.cwd || item.kind === 'group' || !onDetachSession) return
    event.preventDefault()
    event.stopPropagation()
    const x = Math.min(event.clientX, Math.max(8, window.innerWidth - 196))
    const y = Math.min(event.clientY, Math.max(8, window.innerHeight - 48))
    setMenu({
      kind: 'session',
      x,
      y,
      label: item.title || '未命名会话',
      sessionId: item.session_id,
    })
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

  const loadWorkspaceOptions = useCallback(async () => {
    if (!onMoveSession || typeof api.workspaces !== 'function') return
    try {
      const view = await api.workspaces()
      setWorkspaceOptions(view.options ?? [])
    } catch {
      setWorkspaceOptions([])
    }
  }, [onMoveSession])

  const sourceGroup = dragging ? groupOf(dragging, worktrees) : null
  const canDropOn = (target: { personal: boolean; path: string | null }): boolean => {
    if (!dragging || !sourceGroup) return false
    if (target.personal) {
      // 个人分组是「移出工作区归属」的投放点：群聊必须保留项目工作区，不允许。
      return (
        Boolean(onDetachSession) &&
        sourceGroup.personal !== true &&
        dragging.kind !== 'group'
      )
    }
    if (!onMoveSession || !target.path) return false
    if (sourceGroup.path && samePath(sourceGroup.path, target.path)) return false
    return true
  }

  const dropProps = (key: string, target: { personal: boolean; path: string | null }) => ({
    onDragOver: (event: React.DragEvent) => {
      if (!canDropOn(target)) return
      event.preventDefault()
      if (event.dataTransfer) event.dataTransfer.dropEffect = 'move'
      if (dropKey !== key) setDropKey(key)
    },
    onDragLeave: (event: React.DragEvent) => {
      const next = event.relatedTarget as Node | null
      if (next && event.currentTarget.contains(next)) return
      setDropKey((prev) => (prev === key ? null : prev))
    },
    onDrop: (event: React.DragEvent) => {
      if (!canDropOn(target)) return
      event.preventDefault()
      event.stopPropagation()
      const movedId = dragging?.session_id || event.dataTransfer?.getData('text/plain') || ''
      const moved = dragging ?? sessions.find((item) => item.session_id === movedId) ?? null
      setDragging(null)
      setDropKey(null)
      if (!moved) return
      if (target.personal) {
        void onDetachSession?.(moved.session_id)
      } else if (target.path) {
        void onMoveSession?.(moved.session_id, target.path)
      }
    },
  })

  const startDrag = (event: React.DragEvent, item: SessionMeta) => {
    if (!onMoveSession && !onDetachSession) return
    setDragging(item)
    setDropKey(null)
    if (event.dataTransfer) {
      event.dataTransfer.effectAllowed = 'move'
      event.dataTransfer.setData('text/plain', item.session_id)
    }
    void loadWorkspaceOptions()
  }

  const endDrag = () => {
    setDragging(null)
    setDropKey(null)
  }

  // 拖拽时补出「当前没有会话」的其他已登记工作区，作为可投放目标。
  const extraDropOptions = useMemo(() => {
    if (!dragging || !onMoveSession) return []
    const shown = new Set(groups.filter((group) => group.path).map((group) => normPath(group.path as string)))
    return workspaceOptions.filter((option) => option.exists && !shown.has(normPath(option.path)))
  }, [dragging, onMoveSession, workspaceOptions, groups])

  const commit = () => {
    if (editing) {
      const title = draft.trim()
      if (title) onRename(editing, title)
    }
    setEditing(null)
  }

  const searching = query.trim().length > 0

  const companionStatus = companionMood && (
    <div className="pinchat" aria-label={`阿墨当前状态：${STATUS_TEXT[companionMood]}`} title="阿墨此刻的状态">
      <span className="pinchat__ava" aria-hidden="true">
        <Robot mood={companionMood} compact />
      </span>
      <span className="pinchat__txt">
        <b>阿墨</b>
        <span className={`pinchat__state is-${companionMood}`}>
          <i aria-hidden="true" />
          {STATUS_TEXT[companionMood]}
        </span>
      </span>
    </div>
  )

  const railButton = (
    label: string,
    title: string,
    icon: 'users' | 'list' | 'bell' | 'book',
    onClick?: () => void,
    active = false,
    badge = 0,
    ariaLabel?: string,
  ) => (
    <button
      type="button"
      className={`sidebar__rail-btn${active ? ' is-active' : ''}`}
      title={title}
      aria-label={ariaLabel}
      aria-current={active ? 'page' : undefined}
      onClick={onClick}
    >
      <Icon name={icon} size={17} />
      <span>{label}</span>
      {badge > 0 && (
        <span className="sidebar__rail-badge" aria-hidden="true">{badge > 99 ? '99+' : badge}</span>
      )}
    </button>
  )

  return (
    <aside className={`sidebar${open ? ' is-open' : ''}`} aria-label="会话">
      <nav className="sidebar__rail" aria-label="工作台导航">
        <span className="amo-mark sidebar__rail-logo" aria-hidden="true" />
        <button
          type="button"
          className="sidebar__rail-add"
          title="新建任务（Ctrl I）"
          aria-label="新建任务"
          onClick={onCreate}
        >
          <Icon name="plus" size={17} />
        </button>
        {railButton('协作', '团队工作台', 'users', onCreateGroup, teamMode)}
        {railButton('任务', '任务中心', 'list', onOpenTasks, activeRail === 'tasks', pendingCount, '任务中心')}
        {railButton('主动', '主动服务', 'bell', onOpenProactive, activeRail === 'proactive')}
        {railButton('文件', '工作区文件：浏览当前工作区目录', 'book', onViewFiles ? () => onViewFiles() : undefined, activeRail === 'files')}
        <span className="sidebar__rail-spacer" />
        <button
          type="button"
          className={`sidebar__rail-btn sidebar__rail-settings${activeRail === 'settings' ? ' is-active' : ''}`}
          title="设置"
          aria-label="设置"
          aria-current={activeRail === 'settings' ? 'page' : undefined}
          onClick={onOpenSettings}
        >
          <Icon name="settings" size={17} />
        </button>
      </nav>
      <div className="sidebar__pane">
      {!navigation && companionStatus}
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
            <strong className="console-brand">Universal Agent</strong>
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

        {onChatHome && <div className="ut-switch">
          <button aria-label="普通对话" aria-pressed={!teamMode} onClick={onChatHome}><Icon name="message" size={15}/>对话</button>
          <button aria-label="团队工作台" aria-pressed={!!teamMode} onClick={onCreateGroup}><Icon name="users" size={15}/>协作</button>
        </div>}
        <button className="newchat" onClick={onCreate} type="button" aria-label={teamMode ? '新建协作' : navigation ? '新建任务（新建会话）' : undefined}>
          <Icon name="plus" size={16} />
          {teamMode ? '新建协作' : navigation ? '新建任务' : '新建会话'}
          {navigation && !teamMode && <kbd aria-hidden="true">Ctrl I</kbd>}
        </button>

        <label className="searchbox">
          <Icon name="search" size={15} className="searchbox__icon" />
          <input
            className="searchbox__input"
            data-sidebar-search
            placeholder={teamMode ? '搜索协作' : navigation ? '搜索任务' : '搜索会话、项目'}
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

      {teamMode && <button className="studio-create" onClick={onMonitor}><Icon name="activity"/>资源看板<Icon name="expand" size={15}/></button>}
      {onNewWorkspace && <button type="button" className="studio-create" onClick={onNewWorkspace}><Icon name="folderOpen"/>新建工作区<Icon name="plus" size={15}/></button>}
      <nav className="session-list" aria-label="会话列表">
        {navigation ? (searching ? <div className="session-list__label">搜索结果</div> : navigation)
          : <div className="session-list__label">历史会话</div>}
        {visible.length === 0 && (
          <div className="session-empty">
            <Icon name="message" size={18} />
            <span>{sessions.length === 0 ? '还没有会话' : '没有匹配的会话'}</span>
          </div>
        )}

        {groups.map((group) => {
          const isCollapsed = !searching && collapsed[group.key] === true
          const groupIcon = group.personal ? 'message' : isCollapsed ? 'folder' : 'folderOpen'
          const dropTarget = Boolean(dragging) && dropKey === group.key && canDropOn(group)
          return (
            <div
              className={`sgroup${isCollapsed ? ' is-collapsed' : ''}${dropTarget ? ' is-drop-target' : ''}`}
              key={group.key}
              data-project={group.label}
              {...dropProps(group.key, group)}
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
                    const active = item.session_id === currentId
                    const title = item.title || '未命名会话'
                    const running = runningId === item.session_id && approvalId !== item.session_id
                    const waiting = approvalId === item.session_id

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
                        className={`session-item${active ? ' active' : ''}${dragging?.session_id === item.session_id ? ' is-dragging' : ''}`}
                        onClick={() => onSelect(item.session_id)}
                        onContextMenu={(event) => openSessionMenu(event, item)}
                        draggable={Boolean(onMoveSession || onDetachSession)}
                        onDragStart={(event) => startDrag(event, item)}
                        onDragEnd={endDrag}
                        title={onMoveSession ? '拖动到其他工作区分组以移动会话' : undefined}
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

        {extraDropOptions.length > 0 && (
          <div className="sidebar__drop-zone" aria-label="拖到其他工作区">
            <div className="session-list__label">拖到其他工作区</div>
            {extraDropOptions.map((option) => {
              const key = `opt:${option.path}`
              const target = { personal: false, path: option.path }
              const active = dropKey === key && canDropOn(target)
              return (
                <div
                  key={key}
                  className={`sgroup sgroup--drop-option${active ? ' is-drop-target' : ''}`}
                  data-workspace-drop={option.path}
                  {...dropProps(key, target)}
                >
                  <div className="sgroup__head">
                    <Icon name="folder" size={14} />
                    <span className="sgroup__name">{option.name}</span>
                  </div>
                </div>
              )
            })}
          </div>
        )}
      </nav>

      <div className="sidebar__footer">
        {navigation ? (
          <>{companionStatus}{tools}</>
        ) : (
          <span className="sidebar__count">{sessions.length} 个会话</span>
        )}
      </div>
      </div>

      {menu &&
        (menu.kind === 'group' ? Boolean(onViewFiles) : Boolean(onDetachSession)) &&
        createPortal(
          <div
            ref={menuRef}
            className="ctxmenu"
            role="menu"
            aria-label={`${menu.label} 工作区操作`}
            style={{ left: menu.x, top: menu.y }}
            onContextMenu={(event) => event.preventDefault()}
          >
            {menu.kind === 'group' && onViewFiles && (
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
            )}
            {menu.kind === 'session' && onDetachSession && (
              <button
                type="button"
                className="ctxmenu__item"
                role="menuitem"
                autoFocus
                onClick={() => {
                  const sessionId = menu.sessionId
                  setMenu(null)
                  void onDetachSession(sessionId)
                }}
              >
                <Icon name="x" size={14} />
                <span>移出工作区归属</span>
              </button>
            )}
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
