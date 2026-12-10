import { useCallback, useEffect, useMemo, useReducer, useRef, useState } from 'react'

import { ApprovalDialog } from './components/ApprovalDialog'
import { Composer } from './components/Composer'
import { GoalBar } from './components/GoalBar'
import { Icon } from './components/Icon'
import { AssistantMessage, NoteMessage, UserMessage } from './components/Message'
import { Panel } from './components/Panel'
import { Sidebar } from './components/Sidebar'
import { TodoBar } from './components/TodoBar'
import { ToolCard } from './components/ToolCard'
import { WorkspacePicker } from './components/WorkspacePicker'
import { HomeApp } from './home/HomeApp'
import { Workspace } from './workspace/Workspace'
import { api, streamTurn } from './lib/api'
import { OPEN_FILE_EVENT } from './lib/bus'
import { chatReducer, emptyChat } from './lib/chat'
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
type View = 'chat' | 'home' | 'code'

// 空会话时的三条起手式：比一句"在下方输入任务"更能让人立刻开始。
const PROMPTS = [
  '列一下 src 目录，统计 Python 文件数',
  '读 README.md，总结这个项目在做什么',
  '看看当前家用设备的在线状态',
]

function readView(): View {
  // ?view=home / ?view=code 让"打开就是控制台 / 代码浏览器"有一个不依赖 JS 的入口；
  // 刷新后停在原视图。
  const view = new URLSearchParams(window.location.search).get('view')
  if (view === 'home' || view === 'code') return view
  return 'chat'
}

function readCodeFile(): string | null {
  const file = new URLSearchParams(window.location.search).get('file')
  return file && file.trim() ? file : null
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
  // 面板只属于对话视图：?view=code&panel=1 这种链接不该让面板跟着出来。
  const [panelOpen, setPanelOpen] = useState(
    () => readView() === 'chat' && new URLSearchParams(window.location.search).get('panel') === '1',
  )
  const [theme, setTheme] = useState<Theme>(readTheme)
  const [permission, setPermission] = useState<PermissionMode>(readPermission)
  const [view, setView] = useState<View>(readView)
  // 代码视图最后打开的文件：切走再切回来要能回到原处，URL 里也带着它。
  const [codeFile, setCodeFile] = useState<string | null>(readCodeFile)
  // 工作区切换时自增：Panel 里的树与 code 视图都按 path 缓存了内容，
  // 换 key 强制重挂载，比让每个组件各自监听"工作区变了"可靠得多。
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

  const switchView = useCallback(
    (next: View) => {
      setView(next)
      // 右侧面板是"当前会话的文件 / 工具 / 技能"，离开对话就没有意义；
      // 而且它和代码视图都不占第一列，留着会掉到网格的第二行去。
      if (next !== 'chat') setPanelOpen(false)
      const url = new URL(window.location.href)
      if (next === 'chat') {
        // 回到对话就把视图参数清干净：地址栏是"我现在在哪"的唯一说明。
        url.searchParams.delete('view')
        url.searchParams.delete('file')
      } else {
        url.searchParams.set('view', next)
        if (next === 'code' && codeFile) url.searchParams.set('file', codeFile)
        else url.searchParams.delete('file')
      }
      window.history.replaceState({}, '', url)
    },
    [codeFile],
  )

  // 在代码视图里换文件：只更新状态与地址栏，不重新挂载组件——
  // 重新挂载会把已展开的目录树丢掉，等于每点一个文件都要重新展开一遍。
  const openCodeFile = useCallback((path: string) => {
    setCodeFile(path)
    const url = new URL(window.location.href)
    url.searchParams.set('view', 'code')
    url.searchParams.set('file', path)
    window.history.replaceState({}, '', url)
  }, [])

  // 对话里的工具卡片、右侧面板的文件树都靠这个事件"把文件送到正面"。
  useEffect(() => {
    const onOpenFile = (event: Event) => {
      const path = (event as CustomEvent<string>).detail
      if (!path) return
      setView('code')
      // 面板是对话视图的附属物，切走就收起，否则它会盖在代码上面。
      setPanelOpen(false)
      openCodeFile(path)
    }
    window.addEventListener(OPEN_FILE_EVENT, onOpenFile)
    return () => window.removeEventListener(OPEN_FILE_EVENT, onOpenFile)
  }, [openCodeFile])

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
        if (!controller.signal.aborted) setError(message(err))
      } finally {
        dispatch({ type: 'finish' })
        setStreaming(false)
        setApprovals([])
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

  const onScroll = () => {
    const node = chatRef.current
    if (!node) return
    stickToBottom.current = node.scrollHeight - node.scrollTop - node.clientHeight < 80
  }

  const title = useMemo(
    () => sessions.find((item) => item.session_id === currentId)?.title ?? '未选择会话',
    [sessions, currentId],
  )

  return (
    // Home 与代码视图都不渲染侧边栏，格子收回一列（.app--home 就是"无侧边栏"的布局）。
    <div
      className={`app${view === 'chat' ? '' : ' app--home'}${panelOpen ? ' with-panel' : ''}`}
    >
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
        />
      )}
      {navOpen && view === 'chat' && (
        <div className="scrim" onClick={() => setNavOpen(false)} aria-hidden="true" />
      )}

      <main className="main">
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

          {view !== 'home' && (
            <h1 className="topbar__title">{view === 'code' ? '工作区' : title}</h1>
          )}
          <WorkspacePicker
            onSwitched={() => {
              setWorkspaceKey((prev) => prev + 1)
              setCodeFile(null)
            }}
          />
          <span className="topbar__spacer" />

          {view === 'chat' && metrics && (
            <div className="stats" aria-label="本轮统计">
              <span className="stat-chip">
                <b>{metrics.steps}</b> 步
              </span>
              <span className="stat-chip">
                <b>{metrics.tool_calls}</b> 工具
              </span>
              <span className="stat-chip">
                <b>{metrics.usage.input_tokens + metrics.usage.output_tokens}</b> tokens
              </span>
            </div>
          )}

          <div className="topbar__actions">
            {(worldEnabled === true || view === 'home') && (
              <button
                className="icon-btn"
                onClick={() => switchView(view === 'home' ? 'chat' : 'home')}
                type="button"
                title={view === 'home' ? '回到对话' : '打开 Virtual Home 控制台'}
                aria-label={view === 'home' ? '回到对话' : '打开 Virtual Home 控制台'}
              >
                <Icon name={view === 'home' ? 'message' : 'home'} size={17} />
              </button>
            )}
            {view === 'chat' && (
              <button
                className="icon-btn"
                onClick={() => setPanelOpen((prev) => !prev)}
                type="button"
                title="文件 / 工具 / 技能"
                aria-label="文件 / 工具 / 技能"
                aria-pressed={panelOpen}
              >
                <Icon name="panel" size={17} />
              </button>
            )}
            <button
              className="icon-btn"
              onClick={() => switchView(view === 'code' ? 'chat' : 'code')}
              type="button"
              title={view === 'code' ? '回到对话' : '浏览工作区代码'}
              aria-label={view === 'code' ? '回到对话' : '浏览工作区代码'}
            >
              <Icon name={view === 'code' ? 'message' : 'folder'} size={17} />
            </button>
            <button
              className="icon-btn"
              onClick={() => {
                const next: Theme = theme === 'light' ? 'dark' : 'light'
                rememberTheme(next)
                setTheme(next)
              }}
              type="button"
              title={theme === 'light' ? '切换到深色' : '切换到浅色'}
              aria-label={theme === 'light' ? '切换到深色' : '切换到浅色'}
            >
              <Icon name={theme === 'light' ? 'moon' : 'sun'} size={17} />
            </button>
          </div>
        </header>

        {view === 'home' ? (
          <HomeApp />
        ) : view === 'code' ? (
          <Workspace key={workspaceKey} initialFile={codeFile} onOpenFile={openCodeFile} />
        ) : (
          <>
            {error && (
              <div className="err" onClick={() => setError(null)} role="alert">
                {error}
              </div>
            )}

            <GoalBar goal={goal} />
            <TodoBar todos={todos} />

            <div className="chat" ref={chatRef} onScroll={onScroll}>
              <div className="chat__inner">
                {chat.items.length === 0 ? (
                  <div className="empty">
                    <span className="empty__mark">
                      <Icon name="sparkles" size={22} />
                    </span>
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
                  chat.items.map((item) => {
                    if (item.kind === 'user') return <UserMessage key={item.key} item={item} />
                    if (item.kind === 'tool') return <ToolCard key={item.key} item={item} />
                    if (item.kind === 'note') return <NoteMessage key={item.key} item={item} />
                    return <AssistantMessage key={item.key} item={item} />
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
              onPermissionChange={setPermission}
              onSend={send}
              onStop={stop}
            />
          </>
        )}
      </main>

      {panelOpen && <Panel key={workspaceKey} onClose={() => setPanelOpen(false)} />}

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
