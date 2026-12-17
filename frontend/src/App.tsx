import { useCallback, useEffect, useMemo, useReducer, useRef, useState } from 'react'

import { ApprovalDialog } from './components/ApprovalDialog'
import { Composer } from './components/Composer'
import { FileDrawer } from './components/FileDrawer'
import type { FishBaseMood } from './components/Fish'
import { GoalBar } from './components/GoalBar'
import { Icon } from './components/Icon'
import { AssistantMessage, NoteMessage, UserMessage } from './components/Message'
import { ProcessBlock } from './components/ProcessBlock'
import { SettingsDialog } from './components/SettingsDialog'
import type { SettingsTab } from './components/SettingsDialog'
import { Sidebar } from './components/Sidebar'
import { TodoBar } from './components/TodoBar'
import { ToolCard } from './components/ToolCard'
import { HomeApp } from './home/HomeApp'
import { api, streamTurn } from './lib/api'
import { OPEN_FILE_EVENT } from './lib/bus'
import { chatReducer, emptyChat, timelineOf } from './lib/chat'
import { goalFromFrame } from './lib/goal'
import { todosFromFrame } from './lib/todo'
import type {
  ApprovalRequest,
  Goal,
  Metrics,
  PermissionMode,
  SessionEvent,
  SessionMeta,
  StreamFrame,
  Todo,
} from './lib/types'

type Theme = 'light' | 'dark'
/** 顶栏只剩两个目的地：「对话」与「家里」（装了家居世界才出现）。 */
type View = 'chat' | 'home'

// 空会话时的三条起手式：比一句"在下方输入任务"更能让人立刻开始。
const PROMPTS = [
  '列一下 src 目录，统计 Python 文件数',
  '读 README.md，总结这个项目在做什么',
  '看看当前家用设备的在线状态',
]

function readView(): View {
  // ?view=home 让"打开就是家里"有一个不依赖 JS 的入口；其余都落在对话。
  return new URLSearchParams(window.location.search).get('view') === 'home' ? 'home' : 'chat'
}

/** 旧链接 `?view=code&file=…` 与新的 `?file=…` 一样：在对话里滑出文件抽屉。 */
function readFileFromUrl(): string | null {
  // 手机上不提供文件预览（方案 A）：直接忽略地址里的文件参数。
  if (window.matchMedia('(max-width: 720px)').matches) return null
  const params = new URLSearchParams(window.location.search)
  if (params.get('view') === 'home') return null
  const file = params.get('file')
  return file && file.trim() ? file : null
}

/** `?browse=1`：不点具体文件，直接把文件抽屉开在「浏览工作区目录」上。 */
function readBrowseFromUrl(): boolean {
  if (window.matchMedia('(max-width: 720px)').matches) return false
  const params = new URLSearchParams(window.location.search)
  if (params.get('view') === 'home') return false
  return params.get('browse') === '1'
}

/** `?settings=model|caps|look|advanced` 直接打开设置到对应标签（`settings=1` 等同 model）。 */
function readSettingsTab(): SettingsTab | null {
  const raw = new URLSearchParams(window.location.search).get('settings')
  if (!raw) return null
  if (raw === 'caps' || raw === 'look' || raw === 'advanced') return raw
  return 'model'
}

export default function App() {
  const [sessions, setSessions] = useState<SessionMeta[]>([])
  const [currentId, setCurrentId] = useState<string | null>(null)
  const [chat, dispatch] = useReducer(chatReducer, emptyChat)
  const [metrics, setMetrics] = useState<Metrics | null>(null)
  const [todos, setTodos] = useState<Todo[]>([])
  // 目标和计划是两份状态，别合并：计划每几步就变一次，目标一个会话通常只有一个。
  // 混在一个对象里会让"清空计划"顺手把目标也带掉。
  const [goal, setGoal] = useState<Goal | null>(null)
  const [streaming, setStreaming] = useState(false)
  const [approvals, setApprovals] = useState<ApprovalRequest[]>([])
  const [error, setError] = useState<string | null>(null)
  // 案头鲸的「干完了」只演 4 秒：时间戳到了自动收回，不然它会一直笑。
  const [doneUntil, setDoneUntil] = useState(0)
  // 文件抽屉：只在对话里、从右侧滑出的只读浮层，默认不占列（方案 A「净台」）。
  // filePath 是正在预览的文件；browseOpen 表示从顶栏「文件」直接开在目录树里。
  const [filePath, setFilePath] = useState<string | null>(readFileFromUrl)
  const [browseOpen, setBrowseOpen] = useState(readBrowseFromUrl)
  const [fileMax, setFileMax] = useState(false)
  // 设置对话框：顶栏齿轮与侧栏底部指向同一个入口；null = 没打开。
  const [settingsTab, setSettingsTab] = useState<SettingsTab | null>(readSettingsTab)
  const [theme, setTheme] = useState<Theme>(readTheme)
  const [permission, setPermission] = useState<PermissionMode>(readPermission)
  const [view, setView] = useState<View>(readView)
  // 工作区切换时自增：文件抽屉里的目录树与文件缓存按工作区失效，换 key 强制重挂载。
  const [workspaceKey, setWorkspaceKey] = useState(0)
  // 窄屏下侧边栏是抽屉：默认收起，选中会话或点遮罩后自动关闭。
  const [navOpen, setNavOpen] = useState(false)
  // 这个进程装配了 home world 吗？没装就整个入口都不出现——
  // "拆卸式"要连 UI 一起拆，不能只让按钮点进去看一个 503。
  const [worldEnabled, setWorldEnabled] = useState<boolean | null>(null)

  useEffect(() => {
    let cancelled = false
    fetch('/api/home/status')
      .then((response) => (response.ok ? response.json() : null))
      .then((data: { home_world?: { enabled?: boolean } } | null) => {
        if (!cancelled) setWorldEnabled(Boolean(data?.home_world?.enabled))
      })
      .catch(() => {
        if (!cancelled) setWorldEnabled(false)
      })
    return () => {
      cancelled = true
    }
  }, [])

  const switchView = useCallback((next: View) => {
    setView(next)
    // 文件抽屉只属于对话：去「家里」时顺手合上，回来不带残留。
    if (next === 'home') {
      setFilePath(null)
      setBrowseOpen(false)
      setFileMax(false)
    }
    const url = new URL(window.location.href)
    if (next === 'home') {
      url.searchParams.set('view', 'home')
      url.searchParams.delete('file')
      url.searchParams.delete('browse')
    } else {
      // 回到对话就把 view 参数清掉：地址栏是"我现在在哪"的唯一说明。
      url.searchParams.delete('view')
    }
    window.history.replaceState({}, '', url)
  }, [])

  // 在文件抽屉里换文件：只更新状态与地址栏，不整页切换、不打断对话。
  const openFile = useCallback((path: string) => {
    setView('chat')
    setBrowseOpen(false)
    setFilePath(path)
    const url = new URL(window.location.href)
    url.searchParams.delete('view')
    url.searchParams.delete('browse')
    url.searchParams.set('file', path)
    window.history.replaceState({}, '', url)
  }, [])

  // 顶栏「文件」：不点具体文件，直接把抽屉开在工作区目录树上。
  const openBrowse = useCallback(() => {
    setView('chat')
    setFilePath(null)
    setBrowseOpen(true)
    const url = new URL(window.location.href)
    url.searchParams.delete('view')
    url.searchParams.delete('file')
    url.searchParams.set('browse', '1')
    window.history.replaceState({}, '', url)
  }, [])

  const closeFile = useCallback(() => {
    setFilePath(null)
    setBrowseOpen(false)
    setFileMax(false)
    const url = new URL(window.location.href)
    url.searchParams.delete('file')
    url.searchParams.delete('browse')
    window.history.replaceState({}, '', url)
  }, [])

  // 对话里的工具卡片靠这个事件把文件"送到"右侧抽屉；手机上不提供文件预览。
  useEffect(() => {
    const onOpenFile = (event: Event) => {
      const path = (event as CustomEvent<string>).detail
      if (!path) return
      if (window.matchMedia('(max-width: 720px)').matches) return
      setNavOpen(false)
      openFile(path)
    }
    window.addEventListener(OPEN_FILE_EVENT, onOpenFile)
    return () => window.removeEventListener(OPEN_FILE_EVENT, onOpenFile)
  }, [openFile])

  // 只在用户亲手点选主题时写 localStorage：默认主题不写进去，才不会把"没选过"记成"选过"。
  const applyTheme = useCallback((next: Theme) => {
    rememberTheme(next)
    setTheme(next)
  }, [])

  const onWorkspaceSwitched = useCallback(() => {
    setWorkspaceKey((prev) => prev + 1)
    closeFile()
  }, [closeFile])

  const openSettings = useCallback((tab: SettingsTab = 'model') => {
    setSettingsTab(tab)
    const url = new URL(window.location.href)
    url.searchParams.set('settings', tab)
    window.history.replaceState({}, '', url)
  }, [])

  const closeSettings = useCallback(() => {
    setSettingsTab(null)
    const url = new URL(window.location.href)
    url.searchParams.delete('settings')
    window.history.replaceState({}, '', url)
  }, [])

  const abortRef = useRef<AbortController | null>(null)
  const chatRef = useRef<HTMLDivElement>(null)
  const stickToBottom = useRef(true)

  // 主题写到 <html data-theme>：CSS 变量全部挂在这个选择器上，组件不需要知道主题。
  // 这里**不写** localStorage——只有用户亲手点过切换才算"选择"，见 rememberTheme()。
  useEffect(() => {
    document.documentElement.dataset.theme = theme
  }, [theme])

  // 记住上次的选择，但只当"新会话的默认值"；打开旧会话时以它自己最后一轮的记录为准。
  useEffect(() => {
    localStorage.setItem('ua.permission', permission)
  }, [permission])

  // 到点把 doneUntil 清零；清零会让 fishMood 回到 idle，阿墨收工。
  useEffect(() => {
    if (!doneUntil) return
    const timer = window.setTimeout(
      () => setDoneUntil(0),
      Math.max(0, doneUntil - Date.now()),
    )
    return () => window.clearTimeout(timer)
  }, [doneUntil])

  const refreshSessions = useCallback(async () => {
    try {
      setSessions(await api.listSessions())
    } catch (err) {
      setError(message(err))
    }
  }, [])

  useEffect(() => {
    void refreshSessions()
  }, [refreshSessions])

  const openSession = useCallback(async (id: string) => {
    abortRef.current?.abort()
    setStreaming(false)
    setApprovals([])
    setError(null)
    setCurrentId(id)
    // 会话 id 写进 URL：刷新后还停在这个会话，链接也能直接发给别人。
    // 用 replaceState 而不是 pushState——每切一次会话就往历史里塞一条，
    // 用户按返回键会在一堆会话之间来回跳，而不是离开这个页面。
    const url = new URL(window.location.href)
    url.searchParams.set('session', id)
    window.history.replaceState({}, '', url)
    try {
      const detail = await api.getSession(id)
      dispatch({ type: 'hydrate', events: detail.events })
      setMetrics(detail.metrics)
      // 计划是会话状态而不是"上一轮输出的残影"：切回来必须看到同一份，
      // 否则用户会以为模型把计划忘了。
      setTodos(detail.todos ?? [])
      setGoal(detail.goal ?? null)
      stickToBottom.current = true
      // 档位是会话自己的属性：回到昨天那个"全自动"的会话，不该悄悄按今天的默认值跑。
      const recorded = lastPermission(detail.events)
      if (recorded) setPermission(recorded)
    } catch (err) {
      setError(message(err))
    }
  }, [])

  const createSession = useCallback(async () => {
    try {
      const meta = await api.createSession('新会话')
      await refreshSessions()
      await openSession(meta.session_id)
    } catch (err) {
      setError(message(err))
    }
  }, [openSession, refreshSessions])

  // 打开页面时**不自动进入任何会话**。
  //
  // 之前这里会落到 `sessions[0]`（最新那条），理由是"别让用户每次先看空屏"。
  // 试过就知道为什么不成立：那条"最新"往往是八小时前聊完的旧话题，一打开就
  // 满屏历史，而用户想说的是新的事——于是第一件事变成"先找到新会话按钮"。
  // 空屏才是正确的起点：输入框就在那儿，打第一个字就会自动建会话（见 `send`）。
  //
  // 只有 URL 里明确给了 session 才恢复——那是可分享、可刷新复现的意图，
  // 比"最新"可靠得多。侧栏点一下也能进。
  useEffect(() => {
    if (currentId || sessions.length === 0) return
    const fromUrl = new URLSearchParams(window.location.search).get('session')
    const target = sessions.find((item) => item.session_id === fromUrl)
    if (target) void openSession(target.session_id)
  }, [sessions, currentId, openSession])

  const send = useCallback(
    async (text: string) => {
      // 没有选中会话也能发：空屏上打了第一个字，就该把会话建出来再发。
      // 要求用户先点"新建会话"是多余的一步——他已经在表达了。
      let id = currentId
      if (!id) {
        try {
          const meta = await api.createSession('新会话')
          id = meta.session_id
          await openSession(id)
          await refreshSessions()
        } catch (err) {
          setError(message(err))
          return
        }
      }

      dispatch({ type: 'local-user', text })
      setStreaming(true)
      setError(null)
      stickToBottom.current = true

      const controller = new AbortController()
      abortRef.current = controller
      let failed = false
      let failMessage = ''
      try {
        await streamTurn(id, text, {
          onFrame: (frame: StreamFrame) => {
            dispatch({ type: 'frame', frame })
            // 计划不等整个 turn 结束才显示：模型写完计划的那一步就该出现在屏幕上，
            // 否则"它现在在做什么"要等到回复完成才知道。
            const next = todosFromFrame(frame)
            if (next) setTodos(next)
            // `undefined` = 这一帧跟目标无关，别把已有目标清掉。
            const nextGoal = goalFromFrame(frame)
            if (nextGoal !== undefined) setGoal(nextGoal)
          },
          permission,
          signal: controller.signal,
        })
      } catch (err) {
        if (!controller.signal.aborted) {
          failed = true
          failMessage = message(err)
          setError(failMessage)
        }
      } finally {
        // 正常结束时 `agent/turn-end` 已经把这一轮标成完成；这里只兜底
        // 流关掉却没等到 turn-end 的情况（断线 / 被叫停），别让过程块一直转圈。
        dispatch({
          type: 'finish',
          status: failed ? 'error' : controller.signal.aborted ? 'stopped' : 'done',
          error: failMessage || undefined,
        })
        setStreaming(false)
        setApprovals([])
        // 正常跑完才让阿墨笑一下；出错有「翻肚皮」、被叫停不庆祝。
        if (!failed && !controller.signal.aborted) setDoneUntil(Date.now() + 4200)
        abortRef.current = null
        // 标题与时间在首轮之后才会变，重拉一次列表最省事。
        void refreshSessions()
        api
          .getSession(id)
          .then((detail) => {
            setMetrics(detail.metrics)
            // 兜底重拉：帧里的目标靠工具结果推，但工具结果可能因为审批被拒、
            // 连接中断而漏掉最后一帧。花一次请求换界面和落盘一致，值。
            setGoal(detail.goal ?? null)
          })
          .catch(() => undefined)
      }
    },
    [currentId, openSession, permission, refreshSessions],
  )

  const stop = useCallback(async () => {
    // 先取消后 abort：abort 只断开这条 SSE，后端的 turn 还在继续跑。
    if (currentId) await api.cancel(currentId).catch(() => undefined)
    abortRef.current?.abort()
  }, [currentId])

  // 审批走带外通道，SSE 里不推审批事件，只能轮询。
  //
  // 条件只看 currentId，不看 streaming：刷新页面后 streaming 会重置为 false，
  // 但后端那个 turn 可能正卡在审批上等答复。只按 streaming 轮询的话，
  // 刷新等于让审批永久挂起，直到 300s 超时。
  // 有流时 900ms（手感），没流时 3s（不浪费请求）。
  useEffect(() => {
    if (!currentId) return
    let cancelled = false

    const tick = async () => {
      try {
        const list = await api.approvals(currentId)
        if (cancelled) return
        // 档位是唯一真相，不另设一个 allowAll 标志：两处状态一旦不同步，
        // 界面写着"询问"而实际全放行，是最难被发现的那种错。
        // 中途切到"全自动"时，本轮的 Policy 已经定型，靠这里把剩下的问询直接答掉。
        if (permission === 'allow' && list.length > 0) {
          await Promise.all(
            list.map((item) =>
              api
                .decide(currentId, item.tool_call_id, true, 'allowed by permission=allow')
                .catch(() => undefined),
            ),
          )
          if (!cancelled) setApprovals([])
          return
        }
        setApprovals(list)
      } catch {
        // 轮询失败不弹错：下一轮会重试，频繁报错只会淹没真正的问题。
      }
    }

    void tick()
    const timer = window.setInterval(tick, streaming ? 900 : 3000)
    return () => {
      cancelled = true
      window.clearInterval(timer)
    }
  }, [streaming, currentId, permission])

  const decide = useCallback(
    async (approved: boolean, applyToSession: boolean) => {
      const target = approvals[0]
      if (!target || !currentId) return
      // "本会话全部允许"落地成档位，而不是一个隐形开关：用户下次还能看见它、改回去。
      if (approved && applyToSession) setPermission('allow')
      setApprovals((prev) => prev.slice(1))
      try {
        await api.decide(
          currentId,
          target.tool_call_id,
          approved,
          applyToSession ? 'allowed for session' : undefined,
        )
      } catch (err) {
        setError(message(err))
      }
    },
    [approvals, currentId],
  )

  const rename = useCallback(
    async (id: string, title: string) => {
      try {
        await api.renameSession(id, title)
        await refreshSessions()
      } catch (err) {
        setError(message(err))
      }
    },
    [refreshSessions],
  )

  const remove = useCallback(
    async (id: string) => {
      try {
        await api.deleteSession(id)
        if (id === currentId) {
          setCurrentId(null)
          dispatch({ type: 'reset' })
          setMetrics(null)
          setTodos([])
          setGoal(null)
        }
        await refreshSessions()
      } catch (err) {
        setError(message(err))
      }
    },
    [currentId, refreshSessions],
  )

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

  const title = useMemo(
    () => sessions.find((item) => item.session_id === currentId)?.title ?? '未选择会话',
    [sessions, currentId],
  )

  // 阿墨此刻的姿势：等你盖章 > 出错 > 跑工具 > 流式输出 > 刚干完 > 待机。
  // 「看你打字」「打盹」属于输入台本地的事，由 Composer / Fish 自己判定。
  const toolRunning = chat.items.some((item) => item.kind === 'tool' && item.status === 'running')
  let fishMood: FishBaseMood = 'idle'
  if (approvals.length > 0) fishMood = 'approval'
  else if (error) fishMood = 'error'
  else if (toolRunning) fishMood = 'tool'
  else if (streaming) fishMood = 'streaming'
  else if (doneUntil > Date.now()) fishMood = 'done'

  return (
    <div className={`app${view === 'home' ? ' app--home' : ''}`}>
      <header className="topbar">
        {view === 'chat' && (
          <button
            className="icon-btn topbar__menu"
            onClick={() => setNavOpen(true)}
            aria-label="打开会话列表"
            title="会话列表"
            type="button"
          >
            <Icon name="menu" size={18} />
          </button>
        )}

        <div className="topbar__brand">
          <span className="topbar__seal" aria-hidden="true" />
          <span className="topbar__brandname">Universal Agent</span>
        </div>

        <nav className="topbar__dest" aria-label="目的地">
          <button
            type="button"
            className={`topbar__destbtn${view === 'chat' ? ' is-on' : ''}`}
            aria-current={view === 'chat' ? 'page' : undefined}
            onClick={() => switchView('chat')}
          >
            对话
          </button>
          {(worldEnabled === true || view === 'home') && (
            <button
              type="button"
              className={`topbar__destbtn${view === 'home' ? ' is-on' : ''}`}
              aria-current={view === 'home' ? 'page' : undefined}
              onClick={() => switchView('home')}
            >
              家里
            </button>
          )}
        </nav>

        {/* 手机顶栏只留「☰ + 标题 + 设置」；桌面的标题在对话列自己的页眉里。 */}
        <h1 className="topbar__title">
          {view === 'home' ? '家里' : currentId ? title : '新对话'}
        </h1>
        <span className="topbar__spacer" />

        <div className="topbar__actions">
          {view === 'chat' && (
            <button
              className="icon-btn topbar__files"
              onClick={openBrowse}
              type="button"
              title="文件：浏览工作区目录"
              aria-label="浏览工作区文件"
            >
              <Icon name="folder" size={17} />
            </button>
          )}
          <button
            className="icon-btn topbar__theme"
            onClick={() => applyTheme(theme === 'light' ? 'dark' : 'light')}
            type="button"
            title={theme === 'light' ? '切换到深色' : '切换到浅色'}
            aria-label={theme === 'light' ? '切换到深色' : '切换到浅色'}
          >
            <Icon name={theme === 'light' ? 'moon' : 'sun'} size={17} />
          </button>
          <button
            className="icon-btn"
            onClick={() => openSettings('model')}
            type="button"
            title="设置"
            aria-label="设置"
          >
            <Icon name="settings" size={17} />
          </button>
        </div>
      </header>

      <div className="app__body">
        {view === 'chat' && (
          <Sidebar
            sessions={sessions}
            currentId={currentId}
            open={navOpen}
            onClose={() => setNavOpen(false)}
            onSelect={(id) => {
              setNavOpen(false)
              void openSession(id)
            }}
            onCreate={() => {
              setNavOpen(false)
              void createSession()
            }}
            onRename={rename}
            onDelete={remove}
            onOpenSettings={() => openSettings('model')}
          />
        )}
        {navOpen && view === 'chat' && (
          <div className="scrim" onClick={() => setNavOpen(false)} aria-hidden="true" />
        )}

        <main className="main">
          {view === 'home' ? (
            <HomeApp />
          ) : (
            <>
              {currentId && (
                <div className="chathead">
                  <h2 className="chathead__title">{title}</h2>
                  {streaming && <span className="chathead__live">生成中…</span>}
                </div>
              )}
              {error && (
                <div className="err" onClick={() => setError(null)} role="alert">
                  {error}
                </div>
              )}

              {/* 目标与计划只在有内容时出现，没内容就不占行。 */}
              <GoalBar goal={goal} />
              <TodoBar todos={todos} />

              <div className="chat" ref={chatRef} onScroll={onScroll}>
                <div className="chat__inner">
                  {chat.items.length === 0 ? (
                    <div className="empty">
                      <span className="empty__mark" aria-hidden="true" />
                      <h2 className="empty__title">
                        {currentId ? '这个会话还没有消息' : '要做什么？'}
                      </h2>
                      <p className="empty__desc">
                        {currentId
                          ? '描述你要完成的事，它会规划步骤、调用工具，并把过程留在对话里。'
                          : '直接说就行：会新建一个会话，把步骤、工具调用和结果都留在对话里。左侧可以翻回以前的会话。'}
                      </p>
                      <div className="empty__prompts">
                        {PROMPTS.map((prompt) => (
                          <button
                            key={prompt}
                            className="empty__prompt"
                            type="button"
                            onClick={() => void send(prompt)}
                          >
                            {prompt}
                          </button>
                        ))}
                      </div>
                    </div>
                  ) : (
                    timeline.map((segment) => {
                      if (segment.kind === 'user') {
                        return <UserMessage key={segment.key} item={segment.item} />
                      }
                      if (segment.kind === 'turn') {
                        return (
                          <ProcessBlock
                            key={segment.key}
                            meta={segment.meta}
                            items={segment.items}
                          />
                        )
                      }
                      const item = segment.item
                      if (item.kind === 'tool') return <ToolCard key={segment.key} item={item} />
                      if (item.kind === 'note') return <NoteMessage key={segment.key} item={item} />
                      return <AssistantMessage key={segment.key} item={item} />
                    })
                  )}
                </div>
              </div>

              <Composer
                streaming={streaming}
                // 空屏也要能打字：发送时会自动建会话（见 `send`）。
                // 之前这里是 `!currentId`，于是"没选会话"等于"输入框是死的"。
                disabled={false}
                permission={permission}
                fishMood={fishMood}
                onFishPoke={() => setError(null)}
                onPermissionChange={setPermission}
                onSend={send}
                onStop={stop}
              />
            </>
          )}
        </main>
      </div>

      {view === 'chat' && (filePath !== null || browseOpen) && (
        <FileDrawer
          key={workspaceKey}
          path={filePath}
          maximized={fileMax}
          onPick={openFile}
          onMaximize={setFileMax}
          onClose={closeFile}
        />
      )}

      {settingsTab !== null && (
        <SettingsDialog
          tab={settingsTab}
          onTab={(next) => openSettings(next)}
          theme={theme}
          onTheme={applyTheme}
          metrics={metrics}
          onWorkspaceSwitched={onWorkspaceSwitched}
          onClose={closeSettings}
        />
      )}

      {approvals.length > 0 && (
        <ApprovalDialog request={approvals[0]} queued={approvals.length} onDecide={decide} />
      )}
    </div>
  )
}

function message(err: unknown): string {
  return err instanceof Error ? err.message : String(err)
}

function readTheme(): Theme {
  // ?theme=dark 让截图、分享链接和"我就想固定深色"有一个不依赖 JS 的入口。
  const fromUrl = new URLSearchParams(window.location.search).get('theme')
  if (fromUrl === 'light' || fromUrl === 'dark') return fromUrl
  const stored = chosenTheme()
  if (stored) return stored
  // 默认深色：这是智能家居控制台的主场景，浅色留给需要长时间读文档的时候。
  return 'dark'
}

const THEME_KEY = 'ua.theme'
/** 只有这个键存在，才说明 `ua.theme` 是用户点出来的，而不是旧版本自动写进去的。 */
const THEME_CHOSEN_KEY = 'ua.theme.chosen'

/**
 * 读用户"亲手选过"的主题。
 *
 * 老版本（78c4a28 之前）每次都把**解析出来的**主题写进 `ua.theme`，
 * 于是浅色系统上第一次打开就被永久记成 light，"默认深色"再也不生效。
 * 现在只认带 chosen 标记的值，没有标记就当作没选过，走默认。
 */
function chosenTheme(): Theme | null {
  try {
    if (localStorage.getItem(THEME_CHOSEN_KEY) !== '1') return null
    const value = localStorage.getItem(THEME_KEY)
    return value === 'light' || value === 'dark' ? value : null
  } catch {
    // 隐私模式下 localStorage 会抛错：当作没选过，用默认主题。
    return null
  }
}

/** 记录用户的选择。只在切换按钮里调用。 */
function rememberTheme(theme: Theme): void {
  try {
    localStorage.setItem(THEME_KEY, theme)
    localStorage.setItem(THEME_CHOSEN_KEY, '1')
  } catch {
    // 写不进去只是刷新后回不到这个选择，主题本身仍然生效。
  }
}

function readPermission(): PermissionMode {
  const raw = new URLSearchParams(window.location.search).get('permission')
  if (isPermission(raw)) return raw
  const stored = localStorage.getItem('ua.permission')
  return isPermission(stored) ? stored : 'ask'
}

function isPermission(value: unknown): value is PermissionMode {
  return value === 'readonly' || value === 'ask' || value === 'allow'
}

/**
 * 会话最后一轮用的档位。
 *
 * 不另存一份"会话 → 档位"的映射：`turn/start` 已经把每轮实际生效的档位写进事件流了，
 * 再存一份就有两个真相。旧会话没这个字段（返回 null），此时保留当前选择而不是
 * 把人拉回默认值——那会像个莫名其妙的跳变。
 */
function lastPermission(events: SessionEvent[]): PermissionMode | null {
  for (let index = events.length - 1; index >= 0; index -= 1) {
    const event = events[index]
    if (event.type !== 'turn/start') continue
    const raw = event.data.permission
    return isPermission(raw) ? raw : null
  }
  return null
}
