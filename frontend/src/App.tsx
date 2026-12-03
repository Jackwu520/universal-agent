import { useCallback, useEffect, useMemo, useReducer, useRef, useState } from 'react'

import { ApprovalDialog } from './components/ApprovalDialog'
import { Composer } from './components/Composer'
import { AssistantMessage, UserMessage } from './components/Message'
import { Panel } from './components/Panel'
import { Sidebar } from './components/Sidebar'
import { ToolCard } from './components/ToolCard'
import { api, streamTurn } from './lib/api'
import { chatReducer, emptyChat } from './lib/chat'
import type { ApprovalRequest, Metrics, SessionMeta, StreamFrame } from './lib/types'

type Theme = 'light' | 'dark'

export default function App() {
  const [sessions, setSessions] = useState<SessionMeta[]>([])
  const [currentId, setCurrentId] = useState<string | null>(null)
  const [chat, dispatch] = useReducer(chatReducer, emptyChat)
  const [metrics, setMetrics] = useState<Metrics | null>(null)
  const [streaming, setStreaming] = useState(false)
  const [approvals, setApprovals] = useState<ApprovalRequest[]>([])
  const [error, setError] = useState<string | null>(null)
  const [panelOpen, setPanelOpen] = useState(
    () => new URLSearchParams(window.location.search).get('panel') === '1',
  )
  const [theme, setTheme] = useState<Theme>(readTheme)

  const abortRef = useRef<AbortController | null>(null)
  const allowAllRef = useRef(false)
  const chatRef = useRef<HTMLDivElement>(null)
  const stickToBottom = useRef(true)

  // 主题写到 <html data-theme>：CSS 变量全部挂在这个选择器上，组件不需要知道主题。
  useEffect(() => {
    document.documentElement.dataset.theme = theme
    localStorage.setItem('ua.theme', theme)
  }, [theme])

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
    allowAllRef.current = false
    setError(null)
    setCurrentId(id)
    try {
      const detail = await api.getSession(id)
      dispatch({ type: 'hydrate', events: detail.events })
      setMetrics(detail.metrics)
      stickToBottom.current = true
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
  useEffect(() => {
    if (!currentId && sessions.length > 0) void openSession(sessions[0].session_id)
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
        await streamTurn(
          currentId,
          text,
          (frame: StreamFrame) => dispatch({ type: 'frame', frame }),
          controller.signal,
        )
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
    [currentId, refreshSessions],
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
        if (allowAllRef.current && list.length > 0) {
          await Promise.all(
            list.map((item) =>
              api
                .decide(currentId, item.tool_call_id, true, 'allowed for session')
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
  }, [streaming, currentId])

  const decide = useCallback(
    async (approved: boolean, applyToSession: boolean) => {
      const target = approvals[0]
      if (!target || !currentId) return
      if (approved && applyToSession) allowAllRef.current = true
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
    <div className={`app${panelOpen ? ' with-panel' : ''}`}>
      <Sidebar
        sessions={sessions}
        currentId={currentId}
        onSelect={openSession}
        onCreate={createSession}
        onRename={rename}
        onDelete={remove}
      />

      <main className="main">
        <header className="topbar">
          <span className="topbar__title">{title}</span>
          <span className="topbar__spacer" />
          {metrics && (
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
          <button
            className="btn btn--ghost"
            onClick={() => setPanelOpen((prev) => !prev)}
            type="button"
            title="文件 / 工具 / 技能"
          >
            ☰
          </button>
          <button
            className="btn btn--ghost"
            onClick={() => setTheme(theme === 'light' ? 'dark' : 'light')}
            type="button"
            title="切换主题"
          >
            {theme === 'light' ? '☾' : '☀'}
          </button>
        </header>

        {error && (
          <div className="err" onClick={() => setError(null)} role="alert">
            {error}
          </div>
        )}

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
                return <AssistantMessage key={item.key} item={item} />
              })
            )}
          </div>
        </div>

        <Composer streaming={streaming} disabled={!currentId} onSend={send} onStop={stop} />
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
  return window.matchMedia('(prefers-color-scheme: dark)').matches ? 'dark' : 'light'
}
