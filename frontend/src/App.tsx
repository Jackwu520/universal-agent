import { useCallback, useEffect, useMemo, useReducer, useRef, useState } from 'react'

import { ApprovalDialog } from './components/ApprovalDialog'
import { Composer } from './components/Composer'
import { AssistantMessage, NoteMessage, UserMessage } from './components/Message'
import { Panel } from './components/Panel'
import { Sidebar } from './components/Sidebar'
import { TodoBar } from './components/TodoBar'
import { ToolCard } from './components/ToolCard'
import { HomeApp } from './home/HomeApp'
import { api, streamTurn } from './lib/api'
import { chatReducer, emptyChat } from './lib/chat'
import { todosFromFrame } from './lib/todo'
import type {
  ApprovalRequest,
  Metrics,
  PermissionMode,
  SessionEvent,
  SessionMeta,
  StreamFrame,
  Todo,
} from './lib/types'

type Theme = 'light' | 'dark'
type View = 'chat' | 'home'

function readView(): View {
  // ?view=home 让"打开就是控制台"有一个不依赖 JS 的入口；刷新后停在原视图。
  return new URLSearchParams(window.location.search).get('view') === 'home' ? 'home' : 'chat'
}

export default function App() {
  const [sessions, setSessions] = useState<SessionMeta[]>([])
  const [currentId, setCurrentId] = useState<string | null>(null)
  const [chat, dispatch] = useReducer(chatReducer, emptyChat)
  const [metrics, setMetrics] = useState<Metrics | null>(null)
  const [todos, setTodos] = useState<Todo[]>([])
  const [streaming, setStreaming] = useState(false)
  const [approvals, setApprovals] = useState<ApprovalRequest[]>([])
  const [error, setError] = useState<string | null>(null)
  const [panelOpen, setPanelOpen] = useState(
    () => new URLSearchParams(window.location.search).get('panel') === '1',
  )
  const [theme, setTheme] = useState<Theme>(readTheme)
  const [permission, setPermission] = useState<PermissionMode>(readPermission)
  const [view, setView] = useState<View>(readView)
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
    const url = new URL(window.location.href)
    if (next === 'home') url.searchParams.set('view', 'home')
    else url.searchParams.delete('view')
    window.history.replaceState({}, '', url)
  }, [])

  const abortRef = useRef<AbortController | null>(null)
  const chatRef = useRef<HTMLDivElement>(null)
  const stickToBottom = useRef(true)

  // 主题写到 <html data-theme>：CSS 变量全部挂在这个选择器上，组件不需要知道主题。
  useEffect(() => {
    document.documentElement.dataset.theme = theme
    localStorage.setItem('ua.theme', theme)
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

  // 打开页面时自动落到最近的会话：每次进来都先看空屏、再手点一次，
  // 等于把"选择"当成用户的义务，而不是默认行为。
  // 但 URL 里指定了会话时以它为准——那是用户主动给的意图，比"最新"更可靠。
  useEffect(() => {
    if (currentId || sessions.length === 0) return
    const fromUrl = new URLSearchParams(window.location.search).get('session')
    const target = sessions.find((item) => item.session_id === fromUrl)
    void openSession(target ? target.session_id : sessions[0].session_id)
  }, [sessions, currentId, openSession])

  const send = useCallback(
    async (text: string) => {
      if (!currentId) return
      dispatch({ type: 'local-user', text })
      setStreaming(true)
      setError(null)
      stickToBottom.current = true

      const controller = new AbortController()
      abortRef.current = controller
      try {
        await streamTurn(currentId, text, {
          onFrame: (frame: StreamFrame) => {
            dispatch({ type: 'frame', frame })
            // 计划不等整个 turn 结束才显示：模型写完计划的那一步就该出现在屏幕上，
            // 否则"它现在在做什么"要等到回复完成才知道。
            const next = todosFromFrame(frame)
            if (next) setTodos(next)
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
          .getSession(currentId)
          .then((detail) => setMetrics(detail.metrics))
          .catch(() => undefined)
      }
    },
    [currentId, permission, refreshSessions],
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
    <div className={`app${view === 'home' ? ' app--home' : ''}${panelOpen ? ' with-panel' : ''}`}>
      {view === 'chat' && (
        <Sidebar
          sessions={sessions}
          currentId={currentId}
          onSelect={openSession}
          onCreate={createSession}
          onRename={rename}
          onDelete={remove}
        />
      )}

      <main className="main">
        <header className="topbar">
          {view === 'chat' && <span className="topbar__title">{title}</span>}
          <span className="topbar__spacer" />
          {view === 'chat' && metrics && (
            <div className="stats">
              <span>
                <b>{metrics.steps}</b> 步
              </span>
              <span>
                <b>{metrics.tool_calls}</b> 工具
              </span>
              <span>
                <b>{metrics.usage.input_tokens + metrics.usage.output_tokens}</b> tokens
              </span>
            </div>
          )}
          {(worldEnabled === true || view === 'home') && (
            <button
              className="btn btn--ghost"
              onClick={() => switchView(view === 'home' ? 'chat' : 'home')}
              type="button"
              title={view === 'home' ? '回到对话' : '打开 Virtual Home 控制台'}
            >
              {view === 'home' ? '💬' : '🏠'}
            </button>
          )}
          {view === 'chat' && (
            <button
              className="btn btn--ghost"
              onClick={() => setPanelOpen((prev) => !prev)}
              type="button"
              title="文件 / 工具 / 技能"
            >
              ☰
            </button>
          )}
          <button
            className="btn btn--ghost"
            onClick={() => setTheme(theme === 'light' ? 'dark' : 'light')}
            type="button"
            title="切换主题"
          >
            {theme === 'light' ? '☾' : '☀'}
          </button>
        </header>

        {view === 'home' ? (
          <HomeApp />
        ) : (
          <>
            {error && (
              <div className="err" onClick={() => setError(null)} role="alert">
                {error}
              </div>
            )}

            <TodoBar todos={todos} />

            <div className="chat" ref={chatRef} onScroll={onScroll}>
              <div className="chat__inner">
                {chat.items.length === 0 ? (
                  <div className="empty">
                    <h2>{currentId ? '这个会话还没有消息' : '选一个会话开始'}</h2>
                    <p className="small">
                      {currentId
                        ? '在下方输入任务，例如「列出 src 目录并统计 Python 文件数」'
                        : '左侧可以新建会话；会话会落盘到 .ua/sessions，重启后仍可继续。'}
                    </p>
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
              disabled={!currentId}
              permission={permission}
              onPermissionChange={setPermission}
              onSend={send}
              onStop={stop}
            />
          </>
        )}
      </main>

      {panelOpen && <Panel onClose={() => setPanelOpen(false)} />}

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
  const stored = localStorage.getItem('ua.theme')
  if (stored === 'light' || stored === 'dark') return stored
  // 默认深色：这是智能家居控制台的主场景，浅色留给需要长时间读文档的时候。
  return 'dark'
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
