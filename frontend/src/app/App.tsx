import { useCallback, useEffect, useLayoutEffect, useMemo, useReducer, useRef, useState } from 'react'
import type { CSSProperties } from 'react'

import type { AvatarMood } from '../avatar/AvatarStage'
import { ApiError, api, errorText } from '../core/api/client'
import { streamTurn } from '../core/api/stream'
import type {
  AgentHubView,
  AttachmentRef,
  Goal,
  GroupRouting,
  GroupState,
  Metrics,
  ModelsView,
  NoticePayload,
  RuntimeInfo,
  SessionDetail,
  SettingsView,
  StreamFrame,
  TaskProjection,
  Todo,
  Usage,
} from '../core/contracts/types'
import { chatReducer, emptyChat, emptyUsage, noticeHint, timelineOf } from '../core/state/chat'
import { goalFromFrame } from '../core/state/goal'
import { todosFromFrame } from '../core/state/todo'
import {
  APPEARANCE_EVENT,
  APPEARANCE_KEY,
  applyAppearance,
  readAppearance,
  resolveTheme,
  watchSystemTheme,
  writeAppearance,
  type AppearanceConfig,
} from '../core/state/theme'
import { announceAnswer, stopAnnounce } from '../core/voice/announcer'
import { AgentHubDialog } from '../features/agents/AgentHubDialog'
import { isRecordApproval } from '../core/state/approval'
import { ApprovalCenter, ApprovalDialog } from '../features/chat/ApprovalDialog'
import { AskUserDialog } from '../features/chat/AskUserDialog'
import { Composer } from '../features/chat/Composer'
import { TextDrafts } from '../features/chat/textDrafts'
import { useOwner } from '../features/auth/ownerContext'
import { ContextUsage } from '../features/chat/ContextUsage'
import { GoalBar } from '../features/chat/GoalBar'
import { GoalEditor } from '../features/chat/GoalEditor'
import { GroupBar, GroupMentions } from '../features/chat/GroupBar'
import { TeamHome, ResourcePanel, saveTeam, type Team } from '../features/chat/TeamWorkspace'
import { NewSessionDialog, type NewSessionInput } from '../features/chat/NewSessionDialog'
import { NoticeCenter, type NoticeRecord } from '../features/chat/NoticeCenter'
import { AssistantMessage, NoteMessage, UserMessage } from '../features/chat/Message'
import { ProcessBlock } from '../features/chat/ProcessBlock'
import { RevertAllChanges } from '../features/chat/RevertAllChanges'
import { SessionWorkspaceDialog, type SessionWorkspaceInput } from '../features/chat/SessionWorkspaceDialog'
import { Sidebar } from '../features/chat/Sidebar'
import { TodoBar } from '../features/chat/TodoBar'
import { ToolCard } from '../features/chat/ToolCard'
import { Robot } from '../avatar/Robot'
import { enabled, savePreference } from '../core/state/workspacePreferences'
import { TaskShelf } from '../features/tasks/TaskShelf'
import { Modal } from '../shared/Modal'
import { PermissionPicker } from '../features/chat/PermissionPicker'
import { ObservabilityPage } from '../features/ops/ObservabilityPage'
import { ProactivePage } from '../features/ops/ProactivePage'
import { SettingsPage } from '../features/settings/SettingsPage'
import type { SettingsTab } from '../features/settings/SettingsDialog'
import { TaskCenter } from '../features/tasks/TaskCenter'
import { FileDrawer } from '../features/workspace/FileDrawer'
import { InspectorPanel } from '../features/workspace/InspectorPanel'
import { TerminalDock } from '../features/workspace/TerminalDock'
import { OPEN_FILE_EVENT } from '../shared/bus'
import { Icon } from '../shared/Icon'
import {
  broadcastSessionsChanged,
  readSettingsTab,
  readView,
  setUrlParams,
  SESSIONS_REV_KEY,
  type View,
} from './urlState'
import { useNotices } from './useNotices'
import { useNotificationInbox } from './useNotificationInbox'
import { useSessionList } from './useSessionList'
import { useSessionPrompts, type SessionSelection } from './useSessionPrompts'
import { useWorkspacePanels } from './useWorkspacePanels'

const PROMPTS = [
  ['整理项目文档', '阅读当前项目的 README，整理一份快速上手指南。', 'file'],
  ['检查代码', '检查当前项目最近的代码改动，列出风险和修改建议。', 'terminal'],
  ['生成周报', '整理本周的工作进展，生成一份简洁的周报。', 'list'],
] as const

const INSPECTOR_KEY = 'ua.inspector.open'
// 中间代码工作区与右侧智能体之间的分隔：宽度记在本地，默认给智能体 460px。
const AGENT_WIDTH_KEY = 'ua.agent.pane.width'
const AGENT_WIDTH_DEFAULT = 460
const AGENT_WIDTH_MIN = 320
const CODE_WIDTH_MIN = 280

/** 产品通知流里会推动界面状态同步的结构化事件（与后端 NOTICE_STREAM_EVENTS 白名单对齐）。 */
const PRODUCT_NOTICE_TYPES = new Set([
  'task/approval-requested',
  'task/approval-decided',
  'task/changed',
  'schedule/changed',
])

/** 把结构化产品事件转成通知中心的一条人话通知（字段已在后端脱敏，前端只挑展示字段）。 */
function productNotice(frame: StreamFrame): NoticePayload | null {
  const data = (frame.data ?? {}) as Record<string, unknown>
  const text = typeof data.text === 'string' ? data.text : ''
  if (frame.type === 'task/approval-requested') {
    const tool = String(data.tool ?? '工具')
    const danger = typeof data.danger === 'string' && data.danger ? ` · ${data.danger}` : ''
    const must = data.must_confirm === true ? '（必须逐次确认）' : ''
    return { text: text || `工具 ${tool} 请求授权${danger}${must}`, source: 'approval' }
  }
  if (frame.type === 'task/approval-decided') {
    const tool = String(data.tool ?? '工具')
    const verdict =
      data.approved === true ? '已允许' : data.by === 'user' ? '已拒绝' : '已超时/取消'
    return { text: text || `工具 ${tool} 的授权请求${verdict}`, source: 'approval' }
  }
  if (frame.type === 'task/changed') {
    const message = typeof data.message === 'string' && data.message ? data.message : ''
    const status = String(data.task_status ?? 'changed')
    return { text: text || message || `任务状态更新：${status}`, source: 'task' }
  }
  if (frame.type === 'schedule/changed') {
    return {
      text: text || `调度 ${String(data.schedule_id ?? '')} 状态变更：${String(data.status ?? '')}`,
      source: 'schedule',
    }
  }
  return null
}

function defaultInspectorOpen(): boolean {
  // 新外壳：右侧检视面板是折叠抽屉，默认收起；只有用户明确展开过才记住。
  try {
    return localStorage.getItem(INSPECTOR_KEY) === '1'
  } catch {
    return false
  }
}

function readAgentWidth(): number {
  try {
    const raw = Number(localStorage.getItem(AGENT_WIDTH_KEY))
    if (Number.isFinite(raw) && raw >= AGENT_WIDTH_MIN) return Math.round(raw)
  } catch {
    // 读不到就用默认宽度。
  }
  return AGENT_WIDTH_DEFAULT
}

/** 顶栏标题：桌面端对话/任务等页面有自己的页眉，这里只在窄屏显示当前页面名。 */
const VIEW_TITLES: Record<Exclude<View, 'chat'>, string> = {
  tasks: '任务中心',
  proactive: '主动服务',
  observability: '运行观测',
  settings: '系统设置',
}

export default function App() {
  const owner = useOwner()
  const [error, setError] = useState<string | null>(null)
  const { sessions, setSessions, sessionsLoaded, refreshSessions, invalidateList } = useSessionList(setError)
  const [selection, setSelection] = useState<SessionSelection | null>(null)
  const currentId = selection?.id ?? null
  // 切换时立即使旧请求失效，不等下一次渲染。
  const currentIdRef = useRef<string | null>(null)
  const [drafts] = useState(() => owner?.drafts ?? new TextDrafts())
  const [chat, dispatch] = useReducer(chatReducer, emptyChat)
  const [processChoices, setProcessChoices] = useState<
    Record<string, { running: boolean; expanded: boolean }>
  >({})
  const [metrics, setMetrics] = useState<Metrics | null>(null)
  const [todos, setTodos] = useState<Todo[]>([])
  // 目标和计划是两份状态，别合并：计划每几步就变一次，目标一个会话通常只有一个。
  const [goal, setGoal] = useState<Goal | null>(null)
  // 后端任务相位投影（`GET /sessions/{id}` 的 `task`）：前端不自己推断任务完成。
  const [taskProjection, setTaskProjection] = useState<TaskProjection | null>(null)
  const [streaming, setStreaming] = useState(false)
  // 没有活跃 SSE（刷新页面 / 断线重连 / 从侧栏切回）但后端仍在跑这一轮：
  // 靠 `/sessions/{id}/status` 探测出来，界面照常显示"正在执行"并继续刷新步骤。
  const [remoteRunning, setRemoteRunning] = useState(false)
  const remoteRunningRef = useRef(false)
  // 阿墨的完成动作持续约 4 秒。
  const [doneUntil, setDoneUntil] = useState(0)
  // 中间代码工作区与右侧智能体之间的分隔：可拖动，右侧智能体列宽度记在本地。
  const [agentWidth, setAgentWidth] = useState(readAgentWidth)
  const [splitDragging, setSplitDragging] = useState(false)
  const splitRef = useRef<HTMLDivElement | null>(null)
  const agentWidthRef = useRef(agentWidth)
  const splitDragRef = useRef<{ startX: number; startWidth: number; max: number } | null>(null)
  // 右侧检视面板（模型输入 / 运行 / 文件）：收展不再影响中间代码区。
  const [inspectorOpen, setInspectorOpen] = useState(defaultInspectorOpen)
  const [taskFocus, setTaskFocus] = useState<{ id: string; visit: number }>()
  const [suggestions, setSuggestions] = useState(() => enabled('suggestions'))
  const [greeting, setGreeting] = useState(0)
  const promptRef = useRef<((prompt: string) => void) | null>(null)
  const [settingsTab, setSettingsTab] = useState<SettingsTab>(() => readSettingsTab() ?? 'look')
  // 外观：皮肤 × 明暗模式 × 角色开关 × 动效（角色与主题解耦）。
  const [appearance, setAppearance] = useState<AppearanceConfig>(readAppearance)
  const [view, setView] = useState<View>(readView)
  const [teamHome, setTeamHome] = useState(false)
  const [monitor, setMonitor] = useState<'side'|'full'|null>(null)
  // 工作区切换时自增：文件抽屉里的目录树与文件缓存按工作区失效，换 key 强制重挂载。
  const [workspaceKey, setWorkspaceKey] = useState(0)
  const [workspacePath, setWorkspacePath] = useState<string | null>(null)
  const workspacePathRef = useRef<string | null>(null)
  const workspaceRequestRef = useRef(0)
  const currentMeta = useMemo(
    () => sessions.find((item) => item.session_id === currentId) ?? null,
    [sessions, currentId],
  )
  const [settingsView, setSettingsView] = useState<SettingsView | null>(null)
  // 模型档案（models.json）：页眉上下文窗口按「当前会话绑定的模型」取值，而不是一律读默认模型。
  const [modelsView, setModelsView] = useState<ModelsView | null>(null)
  // 窄屏下侧边栏是抽屉：默认收起，选中会话或点遮罩后自动关闭。
  const [navOpen, setNavOpen] = useState(false)
  const showWorkspace = useCallback(() => {
    setNavOpen(false)
    setTeamHome(false)
    setMonitor(null)
    setView('chat')
  }, [])
  const {
    codeOpen, filePath, browseRoot, editorRoot, waitingForRoot, openFile, openBrowse, closeFile,
    terminalContextKey, terminalOpen, editorTerminalOpen, toggleTerminal, toggleEditorTerminal, closeTerminals,
  } = useWorkspacePanels({
    currentId, currentIdRef, currentMeta, workspaceKey, workspacePath, showWorkspace,
    active: view === 'chat' && !teamHome && monitor !== 'full',
  })
  const [sidebarHidden, setSidebarHidden] = useState(false)
  const [expandedGroupId, setExpandedGroupId] = useState<string | null>(null)
  // 轻提示（通知 / 插话回执 / 重同步）与跨标签刷新计数。
  const [flash, setFlash] = useState<{ text: string; sticky: boolean } | null>(null)
  const [refreshToken, setRefreshToken] = useState(0)
  const [resync, setResync] = useState('')
  const flashTimer = useRef<number | null>(null)
  // 本页实时动态不是持久通知；撤权时也必须销毁，不能在重新认证后回显。
  const [noticeLog, setNoticeLog] = useState<NoticeRecord[]>([])
  const noticeSeq = useRef(0)
  const clearNoticeLog = useCallback(() => {
    setNoticeLog([])
    setFlash(null)
  }, [])
  // FE-04：后端能力探测（/runtime/info）、后端通知历史（/notices/history）与审批推送触发的即时轮询。
  const [runtimeInfo, setRuntimeInfo] = useState<RuntimeInfo | null>(null)
  const { inbox, history: noticeHistory, refreshNotices, retry: retryInbox, restricted, canReceiveNotice, markRead, ackHistory,
    loading: inboxLoading, saving: inboxSaving, error: inboxError } = useNotificationInbox(clearNoticeLog)
  const {
    permission, preferredPermission, choosePermission,
    approvals, approvalInbox, approvalCount, decide, legacyPhase, recheckLegacy, visibleQuestion, submitAnswers, dismissQuestion,
    resetPrompts, seedPrompts, requestApprovalRefresh,
  } = useSessionPrompts({ session: selection, streaming, setError })
  // 目标编辑器：用户侧创建/修订目标（真实走后端 /goal 与 /goal/acceptance）。
  const [goalEditor, setGoalEditor] = useState<
    null | { mode: 'create' } | { mode: 'amend'; goal: Goal }
  >(null)
  // 新建会话弹层：只建空白会话，工作区在会话顶部随时挂载。
  const [preset,setPreset] = useState<Team>()
  const [editingTeam, setEditingTeam] = useState(false)
  const [newSessionKind, setNewSessionKind] = useState<'chat' | 'group' | null>(null)
  const [workspaceDialogOpen, setWorkspaceDialogOpen] = useState<boolean | 'new'>(false)
  const newWorkspace = () => {
    setNavOpen(false)
    setWorkspaceDialogOpen('new')
  }
  const [editorDrafts] = useState(() => owner?.editorDrafts ?? new Map<string, string>())
  useEffect(() => {
    const warn = (event: BeforeUnloadEvent) => {
      if (!editorDrafts.size) return
      event.preventDefault()
      event.returnValue = true
    }
    window.addEventListener('beforeunload', warn)
    return () => window.removeEventListener('beforeunload', warn)
  }, [editorDrafts])
  const [agentHub, setAgentHub] = useState<AgentHubView | null>(null)
  const [agentsOpen, setAgentsOpen] = useState(false)
  // 还没有会话时在输入框选的模型：首次发送自动建会话时随请求带上，建完清空。
  const [pendingModelId, setPendingModelId] = useState<string | null>(null)
  // 还没有会话时在输入框选的智能体（null=内置阿墨）：首次建会话时随请求带上。
  const [pendingAgentId, setPendingAgentId] = useState<string | null>(null)
  // 多智能体群聊（M2/M3）：群聊状态投影（参与者/预算/暂停/写任务）与本次选的路由。
  const [group, setGroup] = useState<GroupState | null>(null)
  const [groupRouting, setGroupRouting] = useState<GroupRouting | null>(null)
  const mentionRef = useRef<((name: string) => void) | null>(null)

  // sticky：到点提醒不能 5 秒就蒸发——用户没盯着屏幕时可能刚好错过；改为常驻直到
  // 用户点击关闭。普通轻提示（插话回执/目标已更新等）仍 5 秒自动消失。
  const showFlash = useCallback((text: string, opts?: { sticky?: boolean }) => {
    if (flashTimer.current !== null) {
      window.clearTimeout(flashTimer.current)
      flashTimer.current = null
    }
    if (opts?.sticky) {
      setFlash({ text, sticky: true })
      return
    }
    setFlash({ text, sticky: false })
    flashTimer.current = window.setTimeout(() => setFlash(null), 5000)
  }, [])

  const pushNotice = useCallback(
    (payload: NoticePayload, channel: NoticeRecord['channel']) => {
      if (!payload.text) return
      noticeSeq.current += 1
      const record: NoticeRecord = {
        id: noticeSeq.current,
        text: payload.text,
        source: payload.source ?? '',
        at: Date.now(),
        hint: noticeHint(payload),
        sessionId: payload.session_id,
        taskId: payload.task_id,
        channel,
      }
      setNoticeLog((prev) => [...prev.slice(-49), record])
    },
    [],
  )

  // —— 外观应用：写 <html data-skin/data-theme/data-motion>；跟随系统时监听变化 ——
  useEffect(() => {
    applyAppearance(appearance)
    const stop = watchSystemTheme(() => {
      applyAppearance(appearance)
    })
    return stop
  }, [appearance])

  // 外观变了要让顶栏/设置重渲染：applyAppearance 只改 DOM 属性，上面 effect 已足够；
  // 这里额外保留 resolved 供按钮 title 使用。
  const resolvedTheme = resolveTheme(appearance.colorMode)

  const updateAppearance = useCallback((next: AppearanceConfig) => {
    applyAppearance(next)
    writeAppearance(next)
    setAppearance(next)
  }, [])

  // 同标签页内的外观广播（其他组件直接改外观时也能同步）。
  useEffect(() => {
    const onAppearance = (event: Event) => {
      const detail = (event as CustomEvent<AppearanceConfig>).detail
      if (detail) setAppearance(detail)
      else setAppearance(readAppearance())
    }
    window.addEventListener(APPEARANCE_EVENT, onAppearance)
    return () => window.removeEventListener(APPEARANCE_EVENT, onAppearance)
  }, [])

  const loadEnvironmentInfo = useCallback(async () => {
    api
      .settings()
      .then(setSettingsView)
      .catch(() => undefined)
    const request = ++workspaceRequestRef.current
    api
      .workspaces()
      .then((res) => {
        if (request !== workspaceRequestRef.current) return
        if (workspacePathRef.current !== res.current) closeTerminals()
        workspacePathRef.current = res.current
        setWorkspacePath(res.current)
      })
      .catch(() => undefined)
    // 旧后端 / 测试替身可能没有 /models：拿不到就退回设置视图口径，不显示假数据。
    Promise.resolve()
      .then(() => api.models())
      .then((view) => setModelsView(view))
      .catch(() => undefined)
  }, [closeTerminals])

  useEffect(() => {
    if (view === 'chat' || view === 'settings' || inspectorOpen) void loadEnvironmentInfo()
  }, [inspectorOpen, view, loadEnvironmentInfo])

  const switchView = useCallback((next: View) => {
    if (next !== 'chat') closeTerminals()
    setView(next)
    // 面板覆盖在同一工作台上。只有主动换工作区或关闭预览才清理文件。
    setNavOpen(false)
    setUrlParams({
      // 对话是默认视图，不写 view 参数；其余页面写入 view。
      view: next === 'chat' ? null : next,
      ...(next === 'settings' ? {} : { settings: null }),
    })
  }, [closeTerminals])

  // 分隔条拖拽：把右侧智能体列宽度限制在 [AGENT_WIDTH_MIN, 容器宽 - 代码区下限]。
  const applyAgentWidth = useCallback((next: number, max?: number) => {
    const containerWidth = splitRef.current?.clientWidth ?? 0
    const upper =
      max ??
      (containerWidth > 0
        ? Math.max(AGENT_WIDTH_MIN, containerWidth - CODE_WIDTH_MIN)
        : Number.POSITIVE_INFINITY)
    const clamped = Math.min(Math.max(Math.round(next), AGENT_WIDTH_MIN), upper)
    agentWidthRef.current = clamped
    setAgentWidth(clamped)
    return clamped
  }, [])

  const persistAgentWidth = useCallback((value: number) => {
    try {
      localStorage.setItem(AGENT_WIDTH_KEY, String(value))
    } catch {
      // 隐私模式写不进去：本次会话内拖动仍然生效。
    }
  }, [])

  const onSplitDown = useCallback((event: React.PointerEvent<HTMLDivElement>) => {
    if (event.button !== 0) return
    event.preventDefault()
    const container = splitRef.current
    const max = container
      ? Math.max(AGENT_WIDTH_MIN, container.clientWidth - CODE_WIDTH_MIN)
      : AGENT_WIDTH_MIN
    splitDragRef.current = { startX: event.clientX, startWidth: agentWidthRef.current, max }
    setSplitDragging(true)
    event.currentTarget.setPointerCapture?.(event.pointerId)
  }, [])

  const onSplitMove = useCallback(
    (event: React.PointerEvent<HTMLDivElement>) => {
      const drag = splitDragRef.current
      if (!drag) return
      // 分隔条往左拖（clientX 变小）→ 右侧智能体变宽；往右拖 → 中间代码区变宽。
      applyAgentWidth(drag.startWidth + (drag.startX - event.clientX), drag.max)
    },
    [applyAgentWidth],
  )

  const onSplitUp = useCallback(
    (event: React.PointerEvent<HTMLDivElement>) => {
      if (!splitDragRef.current) return
      splitDragRef.current = null
      setSplitDragging(false)
      event.currentTarget.releasePointerCapture?.(event.pointerId)
      persistAgentWidth(agentWidthRef.current)
    },
    [persistAgentWidth],
  )

  const onSplitKey = useCallback(
    (event: React.KeyboardEvent<HTMLDivElement>) => {
      if (event.key !== 'ArrowLeft' && event.key !== 'ArrowRight') return
      event.preventDefault()
      const delta = event.key === 'ArrowLeft' ? 24 : -24
      const next = applyAgentWidth(agentWidthRef.current + delta)
      persistAgentWidth(next)
    },
    [applyAgentWidth, persistAgentWidth],
  )

  const resetSplit = useCallback(() => {
    const next = applyAgentWidth(AGENT_WIDTH_DEFAULT)
    persistAgentWidth(next)
  }, [applyAgentWidth, persistAgentWidth])

  const toggleInspector = useCallback(() => {
    setInspectorOpen((prev) => {
      const next = !prev
      try {
        localStorage.setItem(INSPECTOR_KEY, next ? '1' : '0')
      } catch {
        // ignore
      }
      return next
    })
  }, [])

  // 全局快捷键：Ctrl/⌘+K 聚焦会话搜索；Ctrl/⌘+\ 收展右侧检视面板；Ctrl/⌘+` 收展底部终端。
  useEffect(() => {
    const onKey = (event: KeyboardEvent) => {
      if (!(event.ctrlKey || event.metaKey) || event.altKey || event.shiftKey) return
      const key = event.key.toLowerCase()
      if (document.querySelector('[role="dialog"]')) return
      if (key === 'k') {
        event.preventDefault()
        setSidebarHidden(false)
        setNavOpen(true)
        const focus = () =>
          document.querySelector<HTMLInputElement>('[data-sidebar-search]')?.focus()
        focus()
        window.setTimeout(focus, 0)
      } else if (key === 'i' && view === 'chat') {
        event.preventDefault()
        setNavOpen(false)
        setNewSessionKind(teamHome || group ? 'group' : 'chat')
      } else if (key === '\\' && view === 'chat') {
        event.preventDefault()
        toggleInspector()
      } else if (event.key === '`' && terminalContextKey !== null) {
        event.preventDefault()
        if (codeOpen) toggleEditorTerminal()
        else toggleTerminal()
      }
    }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [view, toggleInspector, terminalContextKey, toggleTerminal, codeOpen, toggleEditorTerminal, teamHome, group])

  // 对话里的路径始终从会话工作区打开，不能沿用右键浏览其他项目时的 root。
  useEffect(() => {
    const onOpenFile = (event: Event) => {
      const path = (event as CustomEvent<string>).detail
      if (!path) return
      openFile(path)
    }
    window.addEventListener(OPEN_FILE_EVENT, onOpenFile)
    return () => window.removeEventListener(OPEN_FILE_EVENT, onOpenFile)
  }, [openFile])

  const abortRef = useRef<AbortController | null>(null)
  const stopRequestsRef = useRef(new Set<string>())
  const detailAbortRef = useRef<AbortController | null>(null)
  const openSeq = useRef(0)
  const lifetime = useRef(new AbortController())
  useLayoutEffect(() => {
    const controller = new AbortController()
    lifetime.current = controller
    return () => {
      // 只中止当前页面的观察和未完成的提交链；不是向后端发送取消任务。
      controller.abort()
      detailAbortRef.current?.abort()
      abortRef.current?.abort()
    }
  }, [])

  const onWorkspaceSwitched = useCallback(() => {
    // 设置中的慢切换回执可能晚于退出/重配，不能再清理新实例的文件地址。
    if (lifetime.current.signal.aborted) return
    setWorkspaceKey((prev) => prev + 1)
    closeFile()
    void loadEnvironmentInfo()
  }, [closeFile, loadEnvironmentInfo])

  const openSettings = useCallback((tab: SettingsTab = 'look') => {
    setSettingsTab(tab)
    switchView('settings')
    setUrlParams({ settings: tab })
  }, [switchView])

  /** 左导航「对话」：回到对话视图（有当前会话就回到会话，否则是带会话目录的新对话空屏）。 */
  const openChatEntry = useCallback(() => {
    switchView('chat')
  }, [switchView])

  useEffect(() => {
    if (view === 'chat') return
    const close = (event: KeyboardEvent) => {
      if (event.key !== 'Escape' || event.defaultPrevented) return
      const dialogs = document.querySelectorAll('[role="dialog"]')
      if (dialogs.length === 1 && dialogs[0].classList.contains('workspace-modal')) {
        event.preventDefault()
        event.stopPropagation()
        openChatEntry()
      }
    }
    document.addEventListener('keydown', close, true)
    return () => document.removeEventListener('keydown', close, true)
  }, [openChatEntry, view])

  const chatRef = useRef<HTMLDivElement>(null)
  const stickToBottom = useRef(true)

  // 到点把 doneUntil 清零；清零会让 fishMood 回到 idle，阿墨收工。
  useEffect(() => {
    if (!doneUntil) return
    const timer = window.setTimeout(() => setDoneUntil(0), Math.max(0, doneUntil - Date.now()))
    return () => window.clearTimeout(timer)
  }, [doneUntil])

  // FE-04：启动时探测后端能力（/runtime/info）并拉一次后端通知历史（老后端 404 时保持为空）。
  const loadRuntimeInfo = useCallback(async () => {
    try {
      setRuntimeInfo(await api.runtimeInfo())
    } catch {
      setRuntimeInfo(null)
    }
  }, [])

  useEffect(() => {
    void loadRuntimeInfo()
  }, [loadRuntimeInfo])

  // 智能体发现（Agent Hub M0）：启动时拉一次本机探测结果；旧后端/测试 mock 没有该接口时静默跳过。
  useEffect(() => {
    if (typeof api.agentHub !== 'function') return
    let cancelled = false
    api
      .agentHub()
      .then((view) => {
        if (!cancelled) setAgentHub(view)
      })
      .catch(() => {
        // 探测失败不影响聊天主流程，侧栏显示空分组即可。
      })
    return () => {
      cancelled = true
    }
  }, [])

  /** 把后端会话详情套用到界面（hydrate 的单一入口，刷新/重同步都走这里）。 */
  const applyDetail = useCallback((detail: SessionDetail) => {
    dispatch({ type: 'hydrate', events: detail.events, running: remoteRunningRef.current })
    setMetrics(detail.metrics)
    setTodos(detail.todos ?? [])
    setGoal(detail.goal ?? null)
    setTaskProjection(detail.task ?? null)
    setGroup(detail.group ?? null)
    seedPrompts(detail)
  }, [seedPrompts])

  // 所有后台补水共用一次打开的信号，包括群聊定时刷新和 SSE 收尾。
  const refreshCurrentDetail = useCallback(async (id: string, signal?: AbortSignal) => {
    const view = detailAbortRef.current?.signal
    if (!view || view.aborted || signal?.aborted || currentIdRef.current !== id) return
    try {
      const detail = await api.getSession(id, view)
      if (view.aborted || signal?.aborted) return
      applyDetail(detail)
      return true
    } catch {
      // 轮询/重同步失败不打断界面，下一次会再试。
    }
  }, [applyDetail])

  const openSession = useCallback(
    async (id: string | null, restoreFromUrl = false) => {
      if (lifetime.current.signal.aborted) return false
      setTeamHome(false)
      setMonitor(null)
      // 只在首次恢复深链时保留文件，切换会话不能继续展示上一个项目的预览。
      if (!restoreFromUrl) closeFile()
      setExpandedGroupId(null)
      abortRef.current?.abort()
      abortRef.current = null
      detailAbortRef.current?.abort()
      const controller = new AbortController()
      detailAbortRef.current = controller
      const seq = ++openSeq.current
      setStreaming(false)
      remoteRunningRef.current = false
      setRemoteRunning(false)
      resetPrompts()
      setGroup(null)
      setGroupRouting(null)
      setError(null)
      setResync('')
      currentIdRef.current = id
      setSelection(id ? { id, signal: controller.signal } : null)
      dispatch({ type: 'reset' })
      setMetrics(null)
      setGoal(null)
      setTodos([])
      setTaskProjection(null)
      setGoalEditor(null)
      // 会话 id 写进 URL：刷新后还停在这个会话，链接也能直接发给别人。
      setUrlParams({ session: id })
      if (!id) return
      try {
        const detail = await api.getSession(id, controller.signal)
        if (seq !== openSeq.current || controller.signal.aborted) return
        applyDetail(detail)
        stickToBottom.current = true
        return true
      } catch (err) {
        if (controller.signal.aborted || seq !== openSeq.current) return
        setError(errorText(err))
      }
    },
    [applyDetail, closeFile, resetPrompts],
  )

  const createSession = useCallback(
    async (choice: NewSessionInput, useHomeDraft = false) => {
      const { signal } = lifetime.current
      try {
        // 新建会话默认是空白会话；群聊（M2）带参与者/路由/轮次预算，且不能绑定单个 agent。
        const isGroup = choice.kind === 'group'
        const meta = await api.createSession({
          title: choice.title,
          personal: choice.personal,
          ...(choice.workspaceRoot ? { workspaceRoot: choice.workspaceRoot } : {}),
          ...(isGroup ? { modelId: choice.modelId ?? null } : pendingModelId ? { modelId: pendingModelId } : {}),
          ...(!isGroup && pendingAgentId ? { agentId: pendingAgentId } : {}),
          ...(isGroup
            ? {
                kind: 'group' as const,
                participants: choice.participants ?? [],
                ...(choice.routing ? { routing: choice.routing } : {}),
                ...(typeof choice.turnBudget === 'number'
                  ? { turnBudget: choice.turnBudget }
                  : {}),
              }
            : {}),
        })
        if (signal.aborted) return
        setPendingModelId(null)
        setPendingAgentId(null)
        await refreshSessions()
        if (signal.aborted) return
        setView('chat')
        setUrlParams({ view: null })
        if (useHomeDraft && !isGroup && drafts.has(null)) {
          drafts.move(null, meta.session_id)
        }
        await openSession(meta.session_id)
        if (signal.aborted) return
        void loadEnvironmentInfo()
        broadcastSessionsChanged()
        setPreset(undefined)
        setNewSessionKind(null)
      } catch (err) {
        const message = errorText(err)
        setError(message)
        throw new Error(message)
      }
    },
    [openSession, refreshSessions, pendingAgentId, pendingModelId, drafts, loadEnvironmentInfo],
  )

  const updateSessionWorkspace = useCallback(async (sessionId: string, input: SessionWorkspaceInput) => {
    const { signal } = lifetime.current
    if (signal.aborted) return false
    const meta = await api.setSessionWorkspace(sessionId, input)
    if (signal.aborted) return false
    // 写回执是新的会话事实，旧列表不得再覆盖它。终端卸载不等随后的列表/详情请求。
    const confirmed = meta?.session_id === sessionId
    invalidateList()
    setSessions(rows => rows.map(row => row.session_id !== sessionId ? row :
      confirmed ? meta : { ...row, cwd: null }))
    if (sessionId === currentIdRef.current) onWorkspaceSwitched()
    void refreshSessions()
    broadcastSessionsChanged()
    if (!confirmed) throw new Error('会话工作区回执不一致，请重新获取会话核对，勿重复提交。')
    return true
  }, [onWorkspaceSwitched, refreshSessions, invalidateList, setSessions])

  const applySessionWorkspace = useCallback(
    async (sessionId: string, input: SessionWorkspaceInput) => {
      const { signal } = lifetime.current
      try {
        if (!(await updateSessionWorkspace(sessionId, input))) return
        if (signal.aborted || sessionId !== currentIdRef.current) return
        setWorkspaceDialogOpen(false)
        showFlash(
          input.detach || !input.path
            ? '已取消挂载，会话回到个人模式'
            : input.worktree
              ? '已为该会话创建独立 Git Worktree 并挂载'
              : '已把会话挂载到所选工作区',
        )
      } catch (err) {
        const message = errorText(err)
        setError(message)
        throw new Error(message)
      }
    },
    [updateSessionWorkspace, showFlash],
  )

  // 侧栏右键「移出工作区归属」：复用 detach 语义，会话回到个人分组，历史不动。
  const detachSession = useCallback(
    async (sessionId: string) => {
      const { signal } = lifetime.current
      try {
        if (!(await updateSessionWorkspace(sessionId, { path: null, detach: true }))) return
        if (signal.aborted) return
        if (sessionId === currentIdRef.current) {
          void refreshCurrentDetail(sessionId, signal)
        }
        showFlash('已移出工作区归属，会话回到个人分组')
      } catch (err) {
        if (err instanceof ApiError && err.status === 409 && err.code === 'WORKSPACE_BUSY') {
          const message = '该会话有在途任务，请稍后再移出归属'
          setError(message)
          showFlash(message)
          return
        }
        setError(errorText(err))
      }
    },
    [updateSessionWorkspace, refreshCurrentDetail, showFlash],
  )

  // 侧栏拖拽会话到其他工作区分组：挂载到目标工作区，历史消息不动。
  const moveSession = useCallback(
    async (sessionId: string, path: string) => {
      try {
        await api.setSessionWorkspace(sessionId, { path })
        await refreshSessions()
        if (sessionId === currentIdRef.current) {
          await refreshCurrentDetail(sessionId)
          void loadEnvironmentInfo()
          setWorkspaceKey((prev) => prev + 1)
          closeFile()
        }
        broadcastSessionsChanged()
        showFlash('已把会话移到所选工作区')
      } catch (err) {
        if (err instanceof ApiError && err.status === 409 && err.code === 'WORKSPACE_BUSY') {
          const message = '该会话有在途任务，请稍后再移动'
          setError(message)
          showFlash(message)
          return
        }
        setError(errorText(err))
      }
    },
    [closeFile, loadEnvironmentInfo, refreshCurrentDetail, refreshSessions, showFlash],
  )

  // 打开页面时**不自动进入任何会话**，只有 URL 里明确给了 session 才恢复。
  useEffect(() => {
    if (currentId || sessions.length === 0) return
    const fromUrl = new URLSearchParams(window.location.search).get('session')
    const target = sessions.find((item) => item.session_id === fromUrl)
    if (target) void openSession(target.session_id, true)
  }, [sessions, currentId, openSession])

  const runSend = useCallback(
    async (text: string, attachments: AttachmentRef[], fresh: boolean, acknowledge: () => void) => {
      const { signal } = lifetime.current
      if (signal.aborted) return
      // 新一轮发送即打断正在播报的回答（基础打断）。
      stopAnnounce()
      // 群聊参与者输出的只读子会话（readonly）不能当普通会话续聊。
      if (currentId && !fresh && sessions.some(item => item.session_id === currentId && item.readonly)) {
        setError('这是群聊的只读输出子会话，不能直接续聊；请在所属群聊里 @ 成员发言')
        return
      }
      // 没有选中会话（或从首页发起新对话 fresh）时先建会话：首页/空屏打了第一个字，
      // 就该把会话建出来、切到对话工作区，再发。
      let id = fresh ? null : currentId
      if (!id) {
        const startedAt = openSeq.current
        const startingSession = currentIdRef.current
        try {
          const meta = await api.createSession({
            title: '新会话',
            personal: true,
            ...(pendingModelId ? { modelId: pendingModelId } : {}),
            ...(pendingAgentId ? { agentId: pendingAgentId } : {}),
          })
          if (signal.aborted) return
          if (startedAt !== openSeq.current || startingSession !== currentIdRef.current) {
            // 服务端可能已经建好空会话，只刷新列表；不要把用户拉回或重放首条消息。
            void refreshSessions()
            return
          }
          setPendingModelId(null)
          setPendingAgentId(null)
          id = meta.session_id
          drafts.move(null, id)
          setView('chat')
          setUrlParams({ view: null, file: null, browse: null, root: null, settings: null })
          if (!(await openSession(id)) || signal.aborted) return
          const opened = openSeq.current
          const rows = await refreshSessions()
          if (signal.aborted || currentIdRef.current !== id || opened !== openSeq.current) return
          if (!rows?.some(row => row.session_id === id && !row.readonly)) {
            setError('新会话尚未确认，已保留草稿。请刷新会话后再发送。')
            return
          }
        } catch (err) {
          setError(errorText(err))
          return
        }
      }

      const view = detailAbortRef.current?.signal
      if (!view || view.aborted || currentIdRef.current !== id) return
      const finishRefresh = () => {
        void refreshCurrentDetail(id).then(applied => {
          if (applied && !view.aborted) setRefreshToken(prev => prev + 1)
        })
      }

      // 群聊会话（M2）：走一次性派发接口（整批参与者完成才返回），期间定时刷新详情补水。
      const isGroup = Boolean(
        id &&
          ((group && currentId === id) ||
            sessions.some((item) => item.session_id === id && item.kind === 'group')),
      )
      if (isGroup && id) {
        if (attachments.length > 0) {
          setError('群聊暂不支持附件：请直接输入文字，用 @成员 指定参与者')
          return
        }
        dispatch({ type: 'local-user', text })
        setStreaming(true)
        remoteRunningRef.current = true
        setRemoteRunning(true)
        setError(null)
        setResync('')
        stickToBottom.current = true
        const refreshTimer = window.setInterval(() => void refreshCurrentDetail(id), 1500)
        const stopRefresh = () => window.clearInterval(refreshTimer)
        view.addEventListener('abort', stopRefresh, { once: true })
        try {
          const result = await api.groupDispatch(id, {
            prompt: text,
            ...(groupRouting ? { routing: groupRouting } : {}),
          })
          if (signal.aborted) return
          acknowledge()
          if (view.aborted) return
          if (result.group) setGroup(result.group)
          const replied = result.results?.length ?? 0
          const failed = (result.results ?? []).filter(
            (item) => item.status === 'error' || item.status === 'blocked',
          )
          const skipped = result.skipped ?? []
          if (failed.length > 0) {
            setError(
              failed
                .map(
                  (item) =>
                    `${item.sender_name || item.participant}：${item.error || item.status}`,
                )
                .join('；'),
            )
          } else if (replied === 0 && skipped.length > 0) {
            setResync(
              `本次未调用任何参与者：${skipped
                .map((item) => item.message || item.reason)
                .join('；')}`,
            )
          } else {
            showFlash(replied > 0 ? `${replied} 位参与者已回复` : '群聊已处理本次消息')
          }
        } catch (err) {
          if (view.aborted) return
          const message = errorText(err)
          setError(message)
          setResync(`群聊派发未完成：${message}`)
        } finally {
          view.removeEventListener('abort', stopRefresh)
          stopRefresh()
          if (!view.aborted) {
            setStreaming(false)
            remoteRunningRef.current = false
            setRemoteRunning(false)
            setDoneUntil(Date.now() + 4200)
            void refreshSessions()
            broadcastSessionsChanged()
            finishRefresh()
          }
        }
        return
      }

      dispatch({ type: 'local-user', text })
      setStreaming(true)
      remoteRunningRef.current = false
      setRemoteRunning(false)
      setError(null)
      setResync('')
      stickToBottom.current = true

      const controller = new AbortController()
      abortRef.current = controller
      let failed = false
      let failMessage = ''
      let sawTurnEnd = false
      // 这一轮助手最后说出口的正文（按流式帧累计，避免依赖 React 渲染时机）：
      // 每段 text-delta 攒成一个 assistant 片段，工具/注记/turn-end 到来时定稿。
      let assistantText = ''
      let segmentText = ''
      const sealSegment = () => {
        if (segmentText.trim()) assistantText = segmentText
        segmentText = ''
      }
      try {
        await streamTurn(id, text, {
          attachments,
          onFrame: (frame: StreamFrame) => {
            if (view.aborted || controller.signal.aborted) return
            // Both agent implementations emit turn-start only after durable user/turn
            // logging. An HTTP 200 or an error notice alone is NOT a send receipt.
            if (frame.type === 'agent/turn-start' || frame.type === 'agent/turn-end'
              || (frame.type === 'agent/notice'
                && (frame.data as { source?: string } | null)?.source === 'command')) {
              acknowledge()
            }
            if (frame.type === 'agent/turn-end') sawTurnEnd = true
            if (frame.type === 'agent/chunk') {
              const chunk = (frame.data as { chunk?: { type?: string; text?: string } } | null)
                ?.chunk
              if (chunk?.type === 'text-delta' && typeof chunk.text === 'string') {
                segmentText += chunk.text
              }
            } else if (
              frame.type === 'agent/tool-start' ||
              frame.type === 'agent/compacted' ||
              frame.type === 'agent/drift' ||
              frame.type === 'agent/notice' ||
              frame.type === 'agent/turn-end'
            ) {
              sealSegment()
            }
            if (frame.type === 'agent/notice') {
              if (!canReceiveNotice()) return
              pushNotice((frame.data ?? {}) as NoticePayload, 'turn')
            }
            dispatch({ type: 'frame', frame })
            // 计划不等整个 turn 结束才显示：模型写完计划的那一步就该出现在屏幕上。
            const next = todosFromFrame(frame)
            if (next) setTodos(next)
            // `undefined` = 这一帧跟目标无关，别把已有目标清掉。
            const nextGoal = goalFromFrame(frame)
            if (nextGoal !== undefined) setGoal(nextGoal)
          },
          permission: id === currentId ? permission : preferredPermission,
          signal: controller.signal,
        })
      } catch (err) {
        if (!controller.signal.aborted) {
          failed = true
          failMessage = errorText(err)
          setError(failMessage)
        }
      } finally {
        if (!view.aborted) {
          // 正常结束时 `agent/turn-end` 已经把这一轮标成完成；这里兜底流关掉却没等到
          // turn-end 的情况（断线 / 被叫停）：不能因为流断了就把任务当成完成——
          // 重新拉一次后端会话详情，以落盘事实为准（TASK-09）。
          dispatch({
            type: 'finish',
            status: failed ? 'error' : controller.signal.aborted ? 'stopped' : 'done',
            error: failMessage || undefined,
          })
          setStreaming(false)
          if (!failed && !controller.signal.aborted) setDoneUntil(Date.now() + 4200)
          abortRef.current = null
          void refreshSessions()
          broadcastSessionsChanged()
          if (!controller.signal.aborted && !sawTurnEnd) {
            setResync('对话流在收到 turn-end 前中断：已重新同步后端会话状态（不视为完成）')
          }
          // 一轮正常结束且最后一条 assistant 文本非空：尝试自动播报（去重/开关/可用性在 announcer 内判定）。
          if (!failed && !controller.signal.aborted) {
            const answer = (segmentText.trim() ? segmentText : assistantText).trim()
            // 按文本去重（announcer 内同时记 key 与 text）。
            if (answer) void announceAnswer('', answer)
          }
          finishRefresh()
        }
      }
    },
    [
      refreshCurrentDetail,
      currentId,
      drafts,
      group,
      groupRouting,
      openSession,
      pendingAgentId,
      pendingModelId,
      permission,
      preferredPermission,
      canReceiveNotice,
      pushNotice,
      refreshSessions,
      sessions,
      showFlash,
    ],
  )

  // A receipt releases the submitted draft; generation/observation still runs to completion.
  const withReceipt = useCallback((run: (ack: () => void) => Promise<void>) => {
    const { signal } = lifetime.current
    if (signal.aborted) return Promise.resolve(false)
    return new Promise<boolean>(resolve => {
      const reject = () => resolve(false)
      signal.addEventListener('abort', reject, { once: true })
      void run(() => resolve(!signal.aborted))
        .catch(err => { if (!signal.aborted) setError(errorText(err)) })
        .finally(() => { signal.removeEventListener('abort', reject); resolve(false) })
    })
  }, [])
  const send = useCallback(
    (text: string, attachments: AttachmentRef[] = [], fresh = false) =>
      withReceipt(ack => runSend(text, attachments, fresh, ack)),
    [runSend, withReceipt],
  )

  // 切换当前会话绑定的智能体（下一轮生效）；还没有会话时先记下来，首次建会话时带上。
  const changeAgent = useCallback(async (nextAgentId: string | null) => {
    const id = currentIdRef.current
    if (!id) {
      setPendingAgentId(nextAgentId)
      return
    }
    const meta = await api.setSessionAgent(id, nextAgentId)
    setSessions((prev) =>
      prev.map((item) =>
        item.session_id === id ? { ...item, agent_id: meta.agent_id ?? null } : item,
      ),
    )
  }, [setSessions])

  // 切换当前会话使用的模型（下一轮生效）；还没有会话时先记下来，首次建会话时带上。
  const changeModel = useCallback(async (nextModelId: string | null) => {
    const id = currentIdRef.current
    if (!id) {
      setPendingModelId(nextModelId)
      return
    }
    const meta = await api.setSessionModel(id, nextModelId)
    setSessions((prev) =>
      prev.map((item) =>
        item.session_id === id ? { ...item, model_id: meta.model_id ?? null } : item,
      ),
    )
  }, [setSessions])

  // 刷新页面 / SSE 断开后，后端这一轮可能还在跑。没有活跃的对话流时用
  // `/sessions/{id}/status` 持续探测：还在跑就把那轮标回"进行中"并刷新步骤/工具，
  // 跑完再补拉一次详情把最终答复和 turn/end 落进界面——不让界面停在"未完成"。
  useEffect(() => {
    if (!currentId || streaming) return
    let cancelled = false
    const probe = async () => {
      try {
        const res = await api.sessionStatus(currentId)
        if (cancelled) return
        const running = res.status === 'running'
        const wasRunning = remoteRunningRef.current
        remoteRunningRef.current = running
        setRemoteRunning(running)
        if (running) {
          dispatch({ type: 'remote-running', running: true })
          void refreshCurrentDetail(currentId)
        } else if (wasRunning) {
          void refreshCurrentDetail(currentId)
        }
      } catch {
        // 偶发失败保留上一次判断，下一轮继续试，别把"进行中"误抹成空闲。
      }
    }
    void probe()
    const timer = window.setInterval(() => void probe(), 2000)
    return () => {
      cancelled = true
      window.clearInterval(timer)
    }
  }, [currentId, streaming, refreshCurrentDetail])

  const stop = useCallback(async () => {
    stopAnnounce()
    const id = currentIdRef.current
    if (!id || stopRequestsRef.current.has(id)) return
    const controller = abortRef.current
    const seq = openSeq.current
    const isCurrentTurn = () => currentIdRef.current === id
      && abortRef.current === controller && openSeq.current === seq
    stopRequestsRef.current.add(id)
    showFlash('正在请求停止，仍以服务端执行状态为准')
    try {
      const receipt = await api.cancel(id)
      if (!isCurrentTurn()) return
      showFlash(receipt.cancelled
        ? '停止请求已受理，等待服务端确认结束'
        : '服务端未发现可取消的前台轮次，正在核对状态')
      // Acceptance is not completion. Keep observing the stream until the real turn-end;
      // without a live stream the existing status poll reconciles the remote turn.
      if (!controller) void refreshCurrentDetail(id)
    } catch (err) {
      if (isCurrentTurn()) {
        setError(`停止请求未确认：${errorText(err)}。请重试，仍以服务端状态为准。`)
      }
    } finally {
      stopRequestsRef.current.delete(id)
    }
  }, [refreshCurrentDetail, showFlash])

  const steer = useCallback(
    (text: string) => withReceipt(async ack => {
      if (!currentId) return
      const receipt = await api.steer(currentId, text)
      if (!receipt?.id || lifetime.current.signal.aborted) return
      ack()
      showFlash(`已插话：下一个 step 边界生效（队列 ${receipt.pending_next_step}）`)
    }),
    [currentId, showFlash, withReceipt],
  )

  const rename = useCallback(
    async (id: string, title: string) => {
      try {
        await api.renameSession(id, title)
        await refreshSessions()
        broadcastSessionsChanged()
      } catch (err) {
        setError(errorText(err))
      }
    },
    [refreshSessions],
  )

  const remove = useCallback(
    async (id: string) => {
      const { signal } = lifetime.current
      const original = drafts.snapshot(id)
      try {
        await api.deleteSession(id)
        if (signal.aborted) return
        if (drafts.snapshot(id) === original) drafts.delete(id)
        invalidateList()
        setSessions(rows => rows.filter(row => row.session_id !== id))
        if (id === currentIdRef.current) {
          // 与手动离开会话共用清理：同时撤下旧详情、工具弹窗、终端与深链。
          void openSession(null)
        }
        await refreshSessions()
        if (signal.aborted) return
        broadcastSessionsChanged()
      } catch (err) {
        setError(errorText(err))
      }
    },
    [openSession, refreshSessions, drafts, invalidateList, setSessions],
  )

  // —— 常驻通知（/notices）：主动提醒 / 后台任务事件 / 审批推送；断线自动重连并重同步 ——
  const onNoticeFrame = useCallback(
    (frame: StreamFrame) => {
      if (!canReceiveNotice()) return
      const id = currentIdRef.current
      if (frame.type === 'agent/notice') {
        const data = (frame.data ?? {}) as NoticePayload & { sessionId?: string }
        const isReminder = data.source === 'reminder' || typeof data.reminder_id === 'string'
        if (data.text) showFlash(data.text, { sticky: isReminder })
        pushNotice({ ...data, session_id: data.session_id || data.sessionId }, 'notices')
        void refreshSessions()
        const target = data.session_id ?? data.sessionId
        if (id && !streaming && (!target || target === id)) {
          void refreshCurrentDetail(id)
        }
        setRefreshToken((prev) => prev + 1)
        refreshNotices()
        return
      }
      if (!PRODUCT_NOTICE_TYPES.has(frame.type)) return
      const data = (frame.data ?? {}) as Record<string, unknown>
      const payload = productNotice(frame)
      if (payload) {
        if (payload.text) showFlash(payload.text)
        pushNotice({ ...payload,
          session_id: typeof data.session_id === 'string' ? data.session_id : null,
          task_id: typeof data.task_id === 'string' ? data.task_id : null,
        }, 'notices')
      }
      const sessionId = typeof data.session_id === 'string' ? data.session_id : null
      if (frame.type === 'task/approval-requested' || frame.type === 'task/approval-decided') {
        // 审批新请求 / 决定 / 超时：立即推一次轮询（不必等下一次定时器）。
        requestApprovalRefresh()
        setRefreshToken((prev) => prev + 1)
        if (id && (sessionId === null || sessionId === id)) void refreshCurrentDetail(id)
      } else if (frame.type === 'task/changed') {
        void refreshSessions()
        if (id && (!sessionId || sessionId === id) && !streaming) void refreshCurrentDetail(id)
        setRefreshToken((prev) => prev + 1)
      } else if (frame.type === 'schedule/changed') {
        setRefreshToken((prev) => prev + 1)
      }
      refreshNotices()
    },
    [
      canReceiveNotice,
      pushNotice,
      refreshNotices,
      requestApprovalRefresh,
      refreshCurrentDetail,
      refreshSessions,
      showFlash,
      streaming,
    ],
  )

  const onReconnect = useCallback(() => {
    requestApprovalRefresh()
    void refreshSessions()
    refreshNotices()
    setRefreshToken((prev) => prev + 1)
    const id = currentIdRef.current
    if (id && !streaming) {
      void refreshCurrentDetail(id)
      setResync(`通知连接已恢复 · ${new Date().toLocaleTimeString()} 重新同步会话`)
    }
  }, [refreshNotices, refreshCurrentDetail, refreshSessions, requestApprovalRefresh, streaming])

  const notices = useNotices({ onFrame: onNoticeFrame, onReconnect })

  // —— 多标签页一致性：其他标签页改外观/会话后同步刷新 ——
  useEffect(() => {
    const onStorage = (event: StorageEvent) => {
      if (event.key === APPEARANCE_KEY) setAppearance(readAppearance())
      if (event.key === SESSIONS_REV_KEY) {
        void refreshSessions()
        const id = currentIdRef.current
        if (id && !streaming) void refreshCurrentDetail(id)
        setRefreshToken((prev) => prev + 1)
      }
    }
    window.addEventListener('storage', onStorage)
    return () => window.removeEventListener('storage', onStorage)
  }, [refreshCurrentDetail, refreshSessions, streaming])

  // 往上翻的时候不要抢滚动条，只在贴底时自动跟随。
  useEffect(() => {
    const node = chatRef.current
    if (!node || !stickToBottom.current) return
    node.scrollTop = node.scrollHeight
  }, [chat.items])

  // 时间线：用户消息 / 不参与折叠的独立注记 / 按轮收拢的「思考与工具」过程。
  const timeline = useMemo(() => timelineOf(chat), [chat])

  const onScroll = () => {
    const node = chatRef.current
    if (!node) return
    stickToBottom.current = node.scrollHeight - node.scrollTop - node.clientHeight < 80
  }

  const title = currentMeta?.title ?? '未选择会话'
  // 前端有活跃 SSE，或探测到后端仍在跑这一轮：都算"正在执行"。
  // 刷新/断线后靠后者兜底，界面不会停在一行"未完成"上。
  const active = streaming || remoteRunning
  // 页眉上下文用量卡看最新一轮：每轮用量（含缓存命中）就记在 TurnMeta 上。
  const latestTurnId = useMemo(() => {
    const ids = Object.keys(chat.turns)
      .map(Number)
      .filter((id) => Number.isFinite(id))
    return ids.length > 0 ? Math.max(...ids) : null
  }, [chat.turns])
  const latestTurn = latestTurnId !== null ? (chat.turns[latestTurnId] ?? null) : null
  const latestUsage: Usage = latestTurn?.usage ?? emptyUsage()
  // 上下文窗口（token）：会话绑定了某条模型档案时用该档案声明的窗口（0 = 未声明 → 未知），
  // 否则沿用设置视图里的默认模型口径；界面上的占比、摘要行都共用同一个分母。
  const boundModel = useMemo(() => {
    const modelId = currentMeta?.model_id ?? null
    if (!modelId || !modelsView) return null
    return modelsView.models.find((item) => item.id === modelId) ?? null
  }, [currentMeta, modelsView])
  const contextWindow = useMemo(() => {
    if (boundModel) return boundModel.context_window > 0 ? boundModel.context_window : null
    const raw =
      settingsView?.llm_budget?.context_window ?? settingsView?.token_guard?.context_window ?? null
    return typeof raw === 'number' && raw > 0 ? raw : null
  }, [boundModel, settingsView])
  // 可绑定的外部智能体：已安装、已启用且已适配单聊（M1：Claude Code / Codex）。
  const chatAgents = useMemo(
    () =>
      (agentHub?.items ?? []).filter(
        (item) => item.chat_supported === true && item.available && item.enabled,
      ),
    [agentHub],
  )
  // 新建群聊弹层里的「重新探测」：本机 CLI 装好/升级后无需重开应用即可刷新参与者列表。
  const refreshAgents = useCallback(async () => {
    if (typeof api.scanAgentHub !== 'function') return
    try {
      setAgentHub(await api.scanAgentHub())
    } catch {
      // 探测失败保留旧列表，不打断新建会话流程。
    }
  }, [])
  const currentProject = useMemo(() => {
    if (!currentMeta || currentMeta.personal === true || !currentMeta.cwd) return null
    const clean = currentMeta.cwd.replace(/\\/g, '/').replace(/\/+$/, '')
    return clean.split('/').filter(Boolean).pop() || clean
  }, [currentMeta])
  // 当前会话是否为多智能体群聊（参与者条/群聊输入提示/禁用单 agent 绑定都据此分流）。
  const isGroupSession = group !== null || currentMeta?.kind === 'group'

  // 角色此刻的姿势：等你盖章 > 出错 > 跑工具 > 流式输出 > 刚干完 > 待机。
  const toolRunning = chat.items.some((item) => item.kind === 'tool' && item.status === 'running')
  let fishMood: AvatarMood = 'idle'
  if (approvals.length > 0) fishMood = 'approval'
  else if (error) fishMood = 'error'
  else if (toolRunning) fishMood = 'tool'
  else if (active) fishMood = 'streaming'
  else if (doneUntil) fishMood = 'done'

  const home = !isGroupSession && !active && !goal && chat.items.length === 0
  const selectedAgentId = isGroupSession ? null : currentId ? currentMeta?.agent_id : pendingAgentId
  const assistantName = selectedAgentId
    ? chatAgents.find(agent => agent.id === selectedAgentId)?.name ?? selectedAgentId
    : '阿墨'
  const teamMode = teamHome || isGroupSession
  // 群聊参与者的只读输出子会话（readonly / parent_session）是派发产物，不能出现在普通会话列表，
  // 否则会在「对话」里冒出一堆「群聊名 · 成员」且可被当成普通会话续聊。
  const visibleSessions = sessions.filter(
    s => (s.kind === 'group') === teamMode && !s.readonly && !s.parent_session,
  )
  const enterTeams = () => {
    setTeamHome(true)
    setNavOpen(false)
    setMonitor(null)
    closeFile()
    setInspectorOpen(false)
  }
  const newTeam = (team?: Team, edit = false) => {
    setEditingTeam(edit)
    setPreset(team)
    setNewSessionKind('group')
    setNavOpen(false)
  }
  const toggleMonitor = () => setMonitor(prev => prev ? null : 'side')
  const openTask = (id?: string) => {
    setTaskFocus(previous => id ? { id, visit: (previous?.visit ?? 0) + 1 } : undefined)
    switchView('tasks')
  }
  const selectSession = (id: string) => {
    setTeamHome(false)
    setMonitor(null)
    setNavOpen(false)
    if (view !== 'chat') switchView('chat')
    if (id !== currentId) void openSession(id)
  }
  const routing = groupRouting ?? (group?.routing as GroupRouting | undefined) ?? 'mention'
  const mention = (name: string) => mentionRef.current?.(name)
  const groupExpanded = expandedGroupId === currentId
  const toggleGroup = () => setExpandedGroupId(groupExpanded ? null : currentId)

  // 对话页的输入台。
  const composer = (
    <Composer
      key={currentId === null ? 'welcome' : 'chat-' + currentId}
      drafts={drafts}
      workbench
      home={home}
      promptRef={promptRef}
      project={currentProject}
      onProject={() => setWorkspaceDialogOpen(true)}
      models={modelsView}
      onConfigureModel={() => openSettings('model')}
      onCollaborate={() => setNewSessionKind('group')}
      onTerminal={toggleTerminal}
      terminalOpen={terminalOpen}
      onBrowse={openBrowse}
      mentionRef={isGroupSession ? mentionRef : undefined}
      groupRouting={routing}
      groupSize={group?.participants.length ?? currentMeta?.participants?.length}
      onToggleGroup={group ? toggleGroup : undefined}
      groupExpanded={groupExpanded}
      streaming={active}
      // 空屏也要能打字：发送时会自动建会话（见 `send`）。
      disabled={false}
      sessionId={currentId}
      modelId={currentId ? (currentMeta?.model_id ?? null) : pendingModelId}
      onModelChange={!isGroupSession || (group?.participants ?? currentMeta?.participants)?.some(
        p => p.agent_id === 'builtin:amo'
      ) ? changeModel : undefined}
      agents={isGroupSession ? [] : chatAgents}
      agentId={selectedAgentId ?? null}
      onAgentChange={isGroupSession ? undefined : changeAgent}
      group={isGroupSession}
      permission={permission}
      fishMood={fishMood}
      avatarId={appearance.avatarId}
      avatarEnabled={appearance.avatarEnabled}
      onFishPoke={() => setError(null)}
      onPermissionChange={choosePermission}
      onSend={send}
      onSteer={steer}
      onStop={stop}
    />
  )

  // 消息流：只保留普通对话这一套时间线。
  const chatInner = (
    <div className="chat__inner">
      {chat.items.length === 0 ? (
        <div className="empty">
          {home && !codeOpen && <div className="studio-intro"><b>UNIVERSAL AGENT　 /　 {currentProject ?? '个人空间'}</b>
            <div>从一个想法开始，或继续上次的工作。</div></div>}
          {home ? !codeOpen && !appearance.avatarEnabled && (
            <button className="welcome-bot" aria-label="和阿墨打招呼" type="button" onClick={() => setGreeting(n => n + 1)}>
              <Robot key={greeting} mood={fishMood} greeting={greeting > 0} paused={view !== 'chat'} />
            </button>
          ) : <span className="empty__mark" aria-hidden="true" />}
          <h2 className="empty__title" aria-label={home ? '要做什么？' : undefined}>
            {home ? <>今天想让<span>{assistantName}</span>做点什么？</> : isGroupSession ? '群聊已就绪' : '这个会话还没有消息'}
          </h2>
          {!home && <p className="empty__desc">
            {isGroupSession
              ? routing === 'mention'
                ? '点选要发言的成员，再输入任务。'
                : routing === 'host'
                  ? '给主持人发送任务。'
                  : '全体成员将分别回复。'
              : '说说你的目标，执行过程和结果会保留在这里。'}
          </p>}
          {isGroupSession && group && routing === 'mention' && <GroupMentions group={group} onMention={mention} />}
        </div>
      ) : (
        timeline.map((segment) => {
          if (segment.kind === 'user') {
            return <UserMessage key={segment.key} item={segment.item} />
          }
          if (segment.kind === 'turn') {
            // 重同步会重建消息条目。手动选择跟着同一个会话和轮次走。
            const turnKey = `${currentId}:${segment.turn}`
            const running = segment.meta.status === 'running'
            const choice = processChoices[turnKey]
            const expanded = choice?.running === running ? choice.expanded : running
            return (
              <ProcessBlock
                key={`${currentId}:${segment.key}`}
                meta={segment.meta}
                items={segment.items}
                contextWindow={contextWindow}
                sessionId={currentId}
                expanded={expanded}
                onToggle={() =>
                  setProcessChoices((prev) => ({
                    ...prev,
                    [turnKey]: { running, expanded: !expanded },
                  }))
                }
              />
            )
          }
          const item = segment.item
          if (item.kind === 'tool') {
            return <ToolCard key={segment.key} item={item} sessionId={currentId} />
          }
          if (item.kind === 'note') return <NoteMessage key={segment.key} item={item} />
          return <AssistantMessage key={segment.key} item={item} />
        })
      )}
    </div>
  )

  const goalBar = (
    <GoalBar
      goal={goal}
      task={taskProjection}
      busy={streaming}
      onCreate={currentId ? () => setGoalEditor({ mode: 'create' }) : undefined}
      onEdit={(target) => setGoalEditor({ mode: 'amend', goal: target })}
    />
  )
  const target = approvals[0]
  const topbarActions = (
    <div className="topbar__actions">
      {owner && <span className={`ua-connection ua-connection--${notices.state}`} role="status" title={notices.lastError || owner.session.device.name}>
        <span>{notices.label}</span>
      </span>}
      <button type="button" className={approvalCount ? 'topbar__signal approval-trigger' : 'icon-btn approval-trigger'}
        onClick={approvalInbox.show} title="审批中心 · 查看所有可见会话的待办"
        aria-label={approvalCount ? `审批中心 · 当前会话 ${approvalCount} 个待审批` : '审批中心'}>
        {approvalCount ? <>
          <span className="topbar__sigdot" aria-hidden="true" />
          <span>{approvalCount} 个待审批</span>
        </> : <Icon name="list" size={17} />}
      </button>
      {active && view !== 'chat' && (
        <button
          type="button"
          className="topbar__signal topbar__signal--run"
          onClick={openChatEntry}
          title="当前会话正在执行"
        >
          <span className="session-spin" aria-hidden="true" />
          <span>正在执行</span>
        </button>
      )}
      <NoticeCenter
        items={restricted ? [] : noticeLog}
        history={noticeHistory?.items ?? []}
        historyAvailable={noticeHistory !== null}
        ackId={noticeHistory?.ack_id ?? 0}
        unread={noticeHistory?.unread}
        persistent={noticeHistory?.persistent ?? false}
        historyNote={noticeHistory?.note}
        onAck={ackHistory}
        inbox={inbox}
        loading={inboxLoading}
        saving={inboxSaving}
        error={inboxError}
        onRefresh={refreshNotices}
        onRetry={retryInbox}
        onMarkRead={markRead}
        onClear={clearNoticeLog}
        onOpenTask={openTask}
        onOpenSession={id => {
          selectSession(id)
          if (id === currentId) requestApprovalRefresh()
        }}
      />
      <button
        className="icon-btn topbar__theme"
        onClick={() => updateAppearance({ ...appearance, colorMode: resolvedTheme === 'light' ? 'dark' : 'light' })}
        type="button"
        title={resolvedTheme === 'light' ? '切换到深色' : '切换到浅色'}
        aria-label={resolvedTheme === 'light' ? '切换到深色' : '切换到浅色'}
      >
        <Icon name={resolvedTheme === 'light' ? 'moon' : 'sun'} size={17} />
      </button>
    </div>
  )

  const panelHeader = (
    <div className="panel-actions">
      {topbarActions}
      <button type="button" className="icon-btn" autoFocus onClick={openChatEntry}
        aria-label={active ? '对话 对话运行中' : '对话'} title="关闭面板，返回对话">
        <Icon name="x" size={18} />
      </button>
    </div>
  )

  return (
    <div className={`app app--console${sidebarHidden ? ' app--folded' : ''}${splitDragging ? ' app--resizing' : ''}`}>
      {flash && (
        <div
          className={flash.sticky ? 'toast toast--sticky' : 'toast'}
          role="status"
          title={flash.sticky ? '提醒会一直保留到点击关闭' : undefined}
          onClick={() => setFlash(null)}
        >
          {flash.text}
          {flash.sticky && <span className="toast__hint">点击关闭</span>}
        </div>
      )}

      <div className="app__body" inert={view !== 'chat'}>
          <Sidebar
            teamMode={teamMode}
            onChatHome={()=>{
              setNavOpen(false)
              setTeamHome(false)
              setMonitor(null)
              if (isGroupSession) void openSession(null)
            }}
            onMonitor={()=>{setNavOpen(false);closeTerminals();setMonitor('full')}}
            navigation={teamMode ? <div className="session-list__label">最近协作</div> :
              <TaskShelf sessions={visibleSessions} refreshToken={refreshToken} visible={view === 'chat'}
                onTask={openTask}
                onSchedules={() => switchView('proactive')} onSession={selectSession} />
            }
            onCollapse={() => {
              setNavOpen(false)
              setSidebarHidden(true)
            }}
            sessions={visibleSessions}
            currentId={teamHome ? null : currentId}
            open={navOpen}
            onClose={() => setNavOpen(false)}
            onSelect={selectSession}
            onCreate={() => {
              if (teamMode) return newTeam()
              setNavOpen(false)
              setNewSessionKind('chat')
            }}
            runningId={active ? currentId : null}
            approvalId={approvals.length > 0 ? currentId : null}
            onRename={rename}
            onDelete={remove}
            onViewFiles={openBrowse}
            onDetachSession={detachSession}
            onMoveSession={moveSession}
            onNewWorkspace={newWorkspace}
            companionMood={fishMood}
            onCreateGroup={enterTeams}
            onOpenTasks={() => openTask()}
            onOpenProactive={() => switchView('proactive')}
            onOpenSettings={() => openSettings()}
            activeRail={
              view === 'tasks' ? 'tasks'
                : view === 'proactive' ? 'proactive'
                  : view === 'settings' ? 'settings'
                    : view === 'chat' && codeOpen ? 'files'
                      : undefined
            }
            pendingCount={approvalCount}
          />
        {navOpen && (
          <div className="scrim" onClick={() => setNavOpen(false)} aria-hidden="true" />
        )}

        <main
          className={`main${teamMode && monitor ? " ut-monitor-open" : ""}${inspectorOpen ? ' main--with-inspector' : ''}`}
        >
            {teamHome && <TeamHome agents={chatAgents} sessions={visibleSessions} onSelect={selectSession}
                  onRemove={remove}
              onNew={newTeam} onManage={()=>setAgentsOpen(true)} onToggle={toggleMonitor} monitoring={!!monitor}
              onExpand={()=>{setSidebarHidden(false);setNavOpen(true)}}/>}
            <div
              className={`split${splitDragging ? ' is-dragging' : ''}${codeOpen ? '' : ' split--solo'}`}
              ref={splitRef}
              inert={teamHome || (teamMode && monitor === 'full')}
              style={{ '--agent-w': `${agentWidth}px`, display: teamHome ? 'none' : undefined } as CSSProperties}
            >
              {waitingForRoot && (
                <section className="file-drawer" aria-label="代码工作区">
                  <p role="status">{sessionsLoaded ? '暂时无法确认会话工作区，未打开其他目录的同名文件。' : '正在确认会话工作区…'}</p>
                  {sessionsLoaded && <button type="button" onClick={() => void refreshSessions()}>重新获取会话</button>}
                  <button type="button" onClick={closeFile}>关闭文件预览</button>
                </section>
              )}
              {codeOpen && !waitingForRoot && (
                <>
                  <FileDrawer
                    key={JSON.stringify([workspaceKey, browseRoot, editorRoot ?? workspacePath])}
                    path={filePath}
                    root={editorRoot}
                    workspace={workspacePath}
                    drafts={editorDrafts}
                    onTerminal={toggleEditorTerminal}
                    terminalOpen={editorTerminalOpen}
                    onNewWorkspace={newWorkspace}
                    maximized={false}
                    inline
                    onPick={(path) => openFile(path, browseRoot)}
                    onMaximize={() => undefined}
                    onClose={closeFile}
                  />
                  <div
                    className="split__grip"
                    role="separator"
                    aria-orientation="vertical"
                    aria-label="调整代码工作区与智能体的宽度"
                    aria-valuenow={agentWidth}
                    aria-valuemin={AGENT_WIDTH_MIN}
                    title="拖动调整代码区与智能体宽度（双击重置）"
                    tabIndex={0}
                    onPointerDown={onSplitDown}
                    onPointerMove={onSplitMove}
                    onPointerUp={onSplitUp}
                    onPointerCancel={onSplitUp}
                    onDoubleClick={resetSplit}
                    onKeyDown={onSplitKey}
                  />
                </>
              )}
              <section className={home && !codeOpen ? 'split__agent is-welcome studio-start' : 'split__agent'} aria-label="智能体">
              <div className="chathead">
                <button
                  type="button"
                  className="icon-btn console-expand"
                  aria-label="展开侧边栏"
                  title="展开侧边栏"
                  onClick={() => {
                    setSidebarHidden(false)
                    setNavOpen(true)
                  }}
                >
                  <Icon name="panel" size={17} />
                </button>
                {currentId ? (
                  <>
                    <h2 className="chathead__title" title={title}>{title}</h2>
                    {active && (
                      <span className="chathead__live" role="status">
                        正在执行…
                      </span>
                    )}
                    <ContextUsage
                      sessionId={currentId}
                      turn={latestTurnId}
                      usage={latestUsage}
                      contextTokens={latestTurn?.contextTokens ?? 0}
                      running={active}
                      windowTokens={contextWindow}
                    />
                  </>
                ) : (
                  <h2 className="chathead__title">新建任务</h2>
                )}
                <span className="chathead__spacer" />
                {!goal && goalBar}
                {group && currentId && (
                  <button
                    className="console-members"
                    type="button"
                    aria-expanded={groupExpanded}
                    aria-controls="group-controls"
                    title="成员、路由与写任务"
                    onClick={toggleGroup}
                  >
                    {group.participants.slice(0, 3).map((member) => (
                      <span key={member.agent_id} aria-hidden="true" title={member.name || member.agent_id}
                        className={member.agent_id === 'builtin:amo' ? 'amo-mark' : ''}>
                        {member.agent_id !== 'builtin:amo' && (member.name || member.agent_id)[0]}
                      </span>
                    ))}
                    <b>{group.participants.length} 位成员</b>
                    {group.paused ? '已暂停' : group.tasks.length > 0 && ` · ${group.tasks.length} 项任务`}
                    <Icon name="chevronDown" size={13} />
                  </button>
                )}
                {isGroupSession && <button className="icon-btn" onClick={toggleMonitor} title="资源监控" aria-label="资源监控"><Icon name="activity"/></button>}
                <RevertAllChanges sessionId={currentId} />
                {view === 'chat' && topbarActions}
                {(currentId || inspectorOpen) && <button
                  className="icon-btn chathead__action"
                  onClick={toggleInspector}
                  type="button"
                  aria-label={inspectorOpen ? '收起检视面板' : '展开检视面板'}
                  aria-pressed={inspectorOpen}
                  title={inspectorOpen ? '收起检视面板 (Ctrl+\\)' : '展开检视面板 (Ctrl+\\)'}
                >
                  <Icon name="panel" size={17} />
                </button>}
                {(currentId || codeOpen) && <button
                  className="icon-btn chathead__action"
                  onClick={() => openBrowse()}
                  type="button"
                  aria-label="浏览工作区文件"
                  title="文件：浏览工作区目录"
                >
                  <Icon name="folder" size={17} />
                </button>}
              </div>
              {error && (
                <div className="err" onClick={() => setError(null)} role="alert">
                  {error}
                </div>
              )}
              {resync && (
                <div className="resync" role="status" onClick={() => setResync('')}>
                  {resync}
                </div>
              )}

              {goal && goalBar}
              <TodoBar todos={todos} />

              {group && currentId && (
                <div id="group-controls" hidden={!groupExpanded}>
                  <GroupBar
                    amoModel={boundModel?.model ?? (currentMeta?.model_id ? '档案不可用' : '跟随默认')}
                    sessionId={currentId}
                    group={group}
                    busy={active}
                    routing={routing}
                    onMention={mention}
                    onRoutingChange={setGroupRouting}
                    onChanged={(next, message) => {
                      setGroup(next)
                      if (message) showFlash(message)
                      setRefreshToken((prev) => prev + 1)
                      void refreshSessions()
                    }}
                    onError={(message) => setError(message)}
                    onRefresh={() => {
                      setRefreshToken((prev) => prev + 1)
                      void refreshCurrentDetail(currentId)
                    }}
                  />
                </div>
              )}

              <div className="chat" ref={chatRef} onScroll={onScroll}>
                {chatInner}
              </div>

              {composer}
              {home && !codeOpen && (
                <div className="studio-cards">
                  <button onClick={enterTeams}><span>组建协作<small>选择智能体成员</small></span><Icon name="users" size={29}/></button>
                  <button onClick={() => openBrowse()}><span>编辑与运行<small>打开工作区代码</small></span><Icon name="terminal" size={29}/></button>
                  <button onClick={newWorkspace}><span>新建工作区<small>选择本地文件夹</small></span><Icon name="folderOpen" size={29}/></button>
                </div>
              )}
              {home && !codeOpen && suggestions && (
                <div className="welcome-prompts">
                  {PROMPTS.map(([name, prompt, icon]) => (
                    <button key={name} type="button" onClick={() => promptRef.current?.(prompt)}>
                      <Icon name={icon} size={15}/>{name}
                    </button>
                  ))}
                </div>
              )}
              {home && !codeOpen && visibleSessions.length > 0 && <section className="studio-recent"><h3>继续工作</h3>{visibleSessions.slice(0,3).map(s => <button key={s.session_id} onClick={()=>selectSession(s.session_id)}><Icon name="message"/><span>{s.title || "未命名会话"}</span><Icon name="chevronRight"/></button>)}</section>}
              {terminalOpen && <TerminalDock open onToggle={toggleTerminal} workspace={workspacePath} />}
              </section>
            </div>
            {teamMode && monitor && view==='chat' && <ResourcePanel sessions={visibleSessions}
              full={monitor==='full'} toggle={()=>setMonitor(monitor==='full'?'side':'full')} close={()=>setMonitor(null)}/>}
        </main>

          <InspectorPanel
            open={inspectorOpen}
            onToggle={toggleInspector}
            items={chat.items}
            metrics={metrics}
            settings={settingsView}
            connection={{
              notices: notices.state,
              streaming: active,
              resync: resync || notices.lastError || '',
            }}
            workspace={workspacePath}
            runtimeInfo={runtimeInfo}
            sessionId={currentId}
            onOpenMemoryCenter={() => openSettings('memory')}
            onOpenFile={openFile}
          />
      </div>

      {view !== 'chat' && (
        <Modal label={VIEW_TITLES[view]} onClose={openChatEntry}
          className={view === 'settings' ? 'workspace-modal workspace-modal--settings' : 'workspace-modal'}
          escapeClosable={false}>
          {view !== 'settings' && view !== 'tasks' && (
            <div className="slim-bar">
              <h3>{view === 'proactive' ? '定时任务与提醒' : '运行记录与模型请求'}</h3>
              {panelHeader}
            </div>
          )}
          {view === 'tasks' ? (
            <TaskCenter
              focusVisit={taskFocus?.visit}
              onOpenApprovals={approvalInbox.show}
              headerActions={panelHeader}
              initialTaskId={taskFocus?.id}
              sessions={sessions}
              currentId={currentId}
              refreshToken={refreshToken}
              onChanged={() => {
                void refreshSessions()
                const id = currentIdRef.current
                if (id) void refreshCurrentDetail(id)
              }}
              onOpenSession={selectSession}
            />
          ) : view === 'proactive' ? (
            <ProactivePage sessions={sessions} currentId={currentId} />
          ) : view === 'observability' ? (
            <ObservabilityPage
              sessions={sessions}
              currentId={currentId}
              onOpenDiagnostics={() => openSettings('diag')}
            />
          ) : view === 'settings' ? (
            <SettingsPage
              workspace={{
                header: panelHeader,
                permissions: (
                  <div className="settings-permissions">
                    <h3 className="pane__title">内置智能体操作权限</h3>
                    <PermissionPicker value={permission} onChange={choosePermission} />
                  </div>
                ),
                suggestions,
                onSuggestions: () => {
                  savePreference('suggestions', !suggestions)
                  setSuggestions(!suggestions)
                },
                onDiagnostics: () => switchView('observability'),
                onSchedules: () => switchView('proactive'),
                onAgents: () => { switchView('chat'); setAgentsOpen(true) },
              }}
              tab={settingsTab}
              onTab={(next) => openSettings(next)}
              appearance={appearance}
              onAppearance={updateAppearance}
              metrics={metrics}
              sessionId={currentId}
              sessions={sessions}
              onWorkspaceSwitched={onWorkspaceSwitched}
            />
          ) : null}
        </Modal>
      )}

      {approvalInbox.open ? (
        <ApprovalCenter {...approvalInbox} />
      ) : target ? (
        <ApprovalDialog key={target.id || target.tool_call_id} request={target} queued={approvals.length}
          check={isRecordApproval(target) ? approvalInbox.status(target) : undefined}
          legacyPhase={legacyPhase} onCheckLegacy={recheckLegacy}
          onRecheck={approvalInbox.recheck} notice={approvalInbox.notice}
          onBrowse={isRecordApproval(target) ? approvalInbox.show : undefined}
          onDecide={(approved, apply) => void decide(target, approved, apply)} />
      ) : (
        visibleQuestion && (
          <AskUserDialog
            key={visibleQuestion.question_id}
            question={visibleQuestion}
            onSubmit={submitAnswers}
            onDismiss={dismissQuestion}
          />
        )
      )}

      {!approvalInbox.open && !target && approvalInbox.notice && (
        <div className="toast toast--sticky approval-toast" role="status">
          <span>{approvalInbox.notice}</span>
          <button type="button" className="icon-btn" aria-label="关闭审批回执" onClick={approvalInbox.dismiss}>
            <Icon name="x" size={15} />
          </button>
        </div>
      )}

      {newSessionKind && (
        <NewSessionDialog
          initialKind={newSessionKind}
          preset={preset}
          editingTeam={editingTeam}
          onSaveTeam={input=>{
            saveTeam(input, preset?.title)
            setEditingTeam(false)
            setEditingTeam(false)
            setPreset(undefined)
            setNewSessionKind(null)
            showFlash('常用团队已更新')
          }}
          models={modelsView}
          initialModelId={pendingModelId}
          onRemember={input=>{try { saveTeam(input) } catch { showFlash('群聊已创建，常用团队保存失败') }}}
          onClose={() => {setEditingTeam(false);setPreset(undefined);setNewSessionKind(null)}}
          onCreate={createSession}
          agents={chatAgents}
          allAgents={agentHub?.items ?? []}
          onRefreshAgents={refreshAgents}
          onOpenAgents={() => {
            setPreset(undefined)
            setNewSessionKind(null)
            setAgentsOpen(true)
          }}
          workspacePath={workspacePath}
        />
      )}

      {workspaceDialogOpen && (
        <SessionWorkspaceDialog
          starting={!currentId || workspaceDialogOpen === 'new'}
          creatingInitially={workspaceDialogOpen === 'new'}
          currentPath={workspaceDialogOpen === "new" || currentMeta?.personal === true ? null : (currentMeta?.cwd ?? null)}
          onClose={() => setWorkspaceDialogOpen(false)}
          onApply={async (input) => {
            if (currentId && workspaceDialogOpen !== "new") return applySessionWorkspace(currentId, input)
            if (!input.path) return
            await createSession({ title: '新任务', personal: false, workspaceRoot: input.path }, !currentId)
            setWorkspaceDialogOpen(false)
          }}
        />
      )}

      {agentsOpen && (
        <AgentHubDialog
          view={agentHub}
          onClose={() => setAgentsOpen(false)}
          onViewChange={setAgentHub}
        />
      )}

      {goalEditor && currentId && (
        <GoalEditor
          key={`${currentId}-${goalEditor.mode}-${
            goalEditor.mode === 'amend' ? goalEditor.goal.revision : 0
          }`}
          sessionId={currentId}
          mode={goalEditor.mode}
          goal={goalEditor.mode === 'amend' ? goalEditor.goal : null}
          onClose={() => setGoalEditor(null)}
          onSaved={(next) => {
            setGoal(next)
            showFlash(goalEditor.mode === 'amend' ? '目标已更新' : '目标已创建')
            void refreshCurrentDetail(currentId)
            setRefreshToken((prev) => prev + 1)
          }}
          onStale={() => {
            // 目标已在后端被改动（CAS 冲突）：重新拉最新目标并关掉编辑器，避免拿旧修订号反复提交。
            void refreshCurrentDetail(currentId)
            setRefreshToken((prev) => prev + 1)
            setGoalEditor(null)
            showFlash('目标已被其他操作更新：已重新载入最新目标，请重新打开修改')
          }}
        />
      )}
    </div>
  )
}
