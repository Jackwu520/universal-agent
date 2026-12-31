import { useCallback, useEffect, useRef, useState } from 'react'
import { FitAddon } from '@xterm/addon-fit'
import { Terminal } from '@xterm/xterm'
import '@xterm/xterm/css/xterm.css'

import { requestAuthCheck } from '../../core/api/request'
import { Icon } from '../../shared/Icon'
import { baseName } from '../../shared/path'

type ConnState = 'connecting' | 'ready' | 'closed' | 'error'

interface TerminalTabProps {
  command?: string
  /** 面板打开且停在本页签时为真；隐藏时不抢占焦点，但连接保持。 */
  active: boolean
  /** 后端全局工作区提示，仅用于填入命令的启动目录比对；不冒充真实 cwd。 */
  workspace: string | null
  /** 关闭终端页签（由底部面板收起，后端随之终止子进程）。 */
  onClose?: () => void
}

interface ServerFrame {
  type?: string
  code?: string
  message?: string
  shell?: string
  cwd?: string
}

/**
 * 终端配色严格对齐 PyCharm 深色（New UI / Darcula）：
 * 底 #1e1f22、字 #bcbec4，ANSI 用 JetBrains 暗色终端那套低饱和红绿黄蓝紫青，
 * 明暗两套界面里终端都保持 PyCharm 深色观感，不再用自定义深蓝。
 */
const TERMINAL_THEME = {
  background: '#1e1f22',
  foreground: '#bcbec4',
  cursor: '#cdcdcd',
  cursorAccent: '#1e1f22',
  selectionBackground: '#214283',
  black: '#55575b',
  red: '#cc666e',
  green: '#6a8759',
  yellow: '#bbb529',
  blue: '#6d9cbe',
  magenta: '#9876aa',
  cyan: '#3d8f8f',
  white: '#bcbec4',
  brightBlack: '#72757b',
  brightRed: '#ff6b68',
  brightGreen: '#7bc26e',
  brightYellow: '#e8bf6a',
  brightBlue: '#6897bb',
  brightMagenta: '#b98bdc',
  brightCyan: '#56b6c2',
  brightWhite: '#ffffff',
}

function errorMessage(code: string, message: string): string {
  if (message) return message
  if (code === 'TOO_MANY_SESSIONS') return '打开的终端会话过多，请先关闭其他终端'
  if (code === 'UNAVAILABLE') return '终端不可用：后端未安装终端依赖或工作区不可用'
  return '终端连接出错'
}

/**
 * 内嵌交互式终端（xterm.js ↔ `WS /terminal/stream`）。
 *
 * 只在用户点开「终端」页签后挂载；切换页签时只隐藏不卸载，会话保持；
 * 收起检视面板或离开对话页才真正断开（后端随即终止子进程）。
 */
export function TerminalTab({ command, active, workspace, onClose }: TerminalTabProps) {
  const hostRef = useRef<HTMLDivElement | null>(null)
  const termRef = useRef<Terminal | null>(null)
  const fitRef = useRef<FitAddon | null>(null)
  const wsRef = useRef<WebSocket | null>(null)
  const activeRef = useRef(active)
  activeRef.current = active

  const [conn, setConn] = useState<ConnState>('connecting')
  const [shell, setShell] = useState<string | null>(null)
  const [cwd, setCwd] = useState<string | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [nonce, setNonce] = useState(0)

  const sendResize = useCallback(() => {
    const term = termRef.current
    const socket = wsRef.current
    if (!term || !socket || socket.readyState !== WebSocket.OPEN) return
    socket.send(JSON.stringify({ type: 'resize', cols: term.cols, rows: term.rows }))
  }, [])

  // 1) 创建 xterm 实例；卸载时释放。
  useEffect(() => {
    const host = hostRef.current
    if (!host) return
    const term = new Terminal({
      cursorBlink: true,
      fontFamily: '"JetBrains Mono", "Cascadia Mono", Consolas, "Courier New", monospace',
      fontSize: 13,
      fontWeight: 400,
      fontWeightBold: 600,
      lineHeight: 1.32,
      letterSpacing: 0,
      scrollback: 2000,
      theme: TERMINAL_THEME,
    })
    const fit = new FitAddon()
    term.loadAddon(fit)
    term.open(host)
    termRef.current = term
    fitRef.current = fit
    try {
      fit.fit()
    } catch {
      // 容器还没有尺寸（例如刚挂载）时等可见后再 fit。
    }

    const dataSub = term.onData((data) => {
      const socket = wsRef.current
      if (socket && socket.readyState === WebSocket.OPEN) {
        socket.send(JSON.stringify({ type: 'input', data }))
      }
    })
    const resizeSub = term.onResize(() => sendResize())

    let observer: ResizeObserver | null = null
    if (typeof ResizeObserver !== 'undefined') {
      observer = new ResizeObserver(() => {
        if (!activeRef.current) return
        try {
          fit.fit()
        } catch {
          // 隐藏/尺寸为 0 时忽略。
        }
      })
      observer.observe(host)
    }

    return () => {
      observer?.disconnect()
      dataSub.dispose()
      resizeSub.dispose()
      termRef.current = null
      fitRef.current = null
      term.dispose()
    }
  }, [sendResize])

  // 2) 建立 / 重建 WebSocket 会话。
  useEffect(() => {
    const term = termRef.current
    if (!term || typeof WebSocket === 'undefined') {
      setConn('error')
      setError('当前环境不支持 WebSocket，无法打开终端')
      return
    }
    setConn('connecting')
    setError(null)
    setShell(null)
    setCwd(null)

    try {
      fitRef.current?.fit()
    } catch {
      // 忽略：尺寸回退到 xterm 默认值。
    }

    const scheme = window.location.protocol === 'https:' ? 'wss:' : 'ws:'
    const url = `${scheme}//${window.location.host}/terminal/stream?cols=${term.cols}&rows=${term.rows}`
    let socket: WebSocket
    try {
      socket = new WebSocket(url)
    } catch {
      setConn('error')
      setError('无法连接终端服务')
      return
    }
    socket.binaryType = 'arraybuffer'
    wsRef.current = socket

    socket.onmessage = (event: MessageEvent) => {
      if (wsRef.current !== socket) return
      if (typeof event.data === 'string') {
        let frame: ServerFrame
        try {
          frame = JSON.parse(event.data) as ServerFrame
        } catch {
          return
        }
        if (!frame || typeof frame !== 'object') return
        if (frame.type === 'ready') {
          setConn('ready')
          setShell(typeof frame.shell === 'string' ? frame.shell : null)
          setCwd(typeof frame.cwd === 'string' ? frame.cwd : null)
          // 服务端按连接时的尺寸起 shell；就绪后按当前实际尺寸再对齐一次。
          sendResize()
          if (activeRef.current) termRef.current?.focus()
        } else if (frame.type === 'exit') {
          setConn('closed')
          termRef.current?.write('\r\n\x1b[90m[终端会话已结束，点「重新连接」再开一个]\x1b[0m\r\n')
        } else if (frame.type === 'error') {
          setConn('error')
          setError(errorMessage(frame.code ?? '', frame.message ?? ''))
        }
        return
      }
      const data = event.data
      if (data instanceof ArrayBuffer) {
        termRef.current?.write(new Uint8Array(data))
      }
    }
    socket.onerror = () => {
      if (wsRef.current !== socket) return
      // 具体原因由随后的 onclose / error 帧补齐；这里只保证状态不悬空。
      setConn((prev) => (prev === 'ready' ? 'closed' : prev))
    }
    socket.onclose = event => {
      if (wsRef.current !== socket) return
      if (event?.code === 4403 || event?.code === 1006) requestAuthCheck()
      wsRef.current = null
      setConn((prev) => (prev === 'error' ? 'error' : 'closed'))
    }

    return () => {
      if (wsRef.current === socket) wsRef.current = null
      socket.onmessage = null
      socket.onerror = null
      socket.onclose = null
      try {
        socket.close()
      } catch {
        // 已断开时忽略。
      }
    }
  }, [nonce, sendResize])

  // 3) 切回「终端」页签：重新量尺寸并聚焦。
  useEffect(() => {
    if (!active) return
    const timer = window.setTimeout(() => {
      try {
        fitRef.current?.fit()
      } catch {
        // 忽略
      }
      sendResize()
      termRef.current?.focus()
    }, 0)
    return () => window.clearTimeout(timer)
  }, [active, sendResize])

  const reconnect = () => {
    setNonce((value) => value + 1)
  }

  const clear = () => {
    termRef.current?.clear()
  }

  const statusText =
    conn === 'connecting'
      ? '正在连接…'
      : conn === 'ready'
        ? '已连接'
        : conn === 'error'
          ? '不可用'
          : '已断开'

  // 全是分隔符（如 `/`）时 baseName 为空串：沿用旧口径回退成原始路径再取小写。
  const shellName = shell ? (baseName(shell) || shell).toLowerCase() : null

  return (
    <div className="term">
      {/* 这是后端全局 PTY，不是浏览器本机或当前会话的隔离执行器。 */}
      <div className="term__bar">
        <span className="term__title">终端</span>
        <div
          className="term__tab is-active"
          role="tab"
          aria-selected="true"
          title={cwd ? `后端终端 · 启动目录：${cwd}` : '后端终端 · 启动目录尚未确认'}
          onClick={() => termRef.current?.focus()}
        >
          <span className="term__tabname">{cwd ? baseName(cwd) || cwd : '后端终端'}</span>
          {onClose && (
            <button
              type="button"
              className="term__tabclose"
              onClick={(event) => {
                event.stopPropagation()
                onClose()
              }}
              title="关闭终端"
              aria-label="关闭终端"
            >
              <Icon name="x" size={11} />
            </button>
          )}
        </div>
        <span className="term__spacer" />
        {command && conn==='ready' && cwd && workspace && cwd.replaceAll('\\','/')===workspace.replaceAll('\\','/') &&
          <button type="button" title="仅填入，不自动执行" onClick={()=>{
            termRef.current?.paste(command)
            termRef.current?.focus()
          }}>填入命令</button>}
        <span
          className={`term__state is-${conn}`}
          role="status"
          title={cwd ? `启动目录：${cwd}（不是 shell 当前目录）` : '等待后端报告启动目录'}
        >
          <span className="term__dot" aria-hidden="true" />
          <span>{statusText}</span>
          {conn === 'ready' && shellName && <span className="term__meta">· {shellName}</span>}
        </span>
        <button
          type="button"
          className="term__btn"
          onClick={clear}
          title="清空终端屏幕（不结束会话）"
          aria-label="清空终端"
        >
          <Icon name="x" size={13} />
        </button>
        <button
          type="button"
          className="term__btn"
          onClick={reconnect}
          title="重新连接终端（会结束当前会话并新开一个）"
          aria-label="重新连接终端"
        >
          <Icon name="refresh" size={13} />
        </button>
      </div>
      <div className="term__context" aria-label="终端执行信息">
        <span>后端全局终端 · 非会话执行根</span>
        <span>启动目录：{cwd ?? '尚未确认'}（不是 shell 当前目录）</span>
        <span>执行权限：后端未报告 · 隔离状态：后端未报告</span>
        <span>切换会话或工作区会结束终端；重新打开不会重放命令。</span>
      </div>
      {error && (
        <div className="term__error" role="alert" title={cwd ?? undefined}>
          {error}
        </div>
      )}
      <div
        className="term__host"
        ref={hostRef}
        role="application"
        aria-label="终端"
        title={cwd ? `启动目录：${cwd}` : '启动目录尚未确认'}
      />
    </div>
  )
}
