import { useCallback, useEffect, useRef, useState } from 'react'

import { Icon } from '../../shared/Icon'
import { TerminalTab } from './TerminalTab'

const HEIGHT_KEY = 'ua.terminal.height'
const DEFAULT_HEIGHT = 300
const MIN_HEIGHT = 150

function clampHeight(value: number): number {
  const max = Math.max(MIN_HEIGHT, Math.floor(window.innerHeight * 0.75))
  return Math.min(Math.max(Math.round(value), MIN_HEIGHT), max)
}

function readHeight(): number {
  try {
    const raw = Number(localStorage.getItem(HEIGHT_KEY))
    if (Number.isFinite(raw) && raw >= MIN_HEIGHT) return clampHeight(raw)
  } catch {
    // localStorage 不可用时用默认高度。
  }
  return DEFAULT_HEIGHT
}

interface TerminalDockProps {
  command?: string
  /** 终端面板是否展开。 */
  open: boolean
  onToggle: () => void
  /** 当前工作区路径（仅展示；后端把终端 cwd 固定为工作区根目录）。 */
  workspace: string | null
}

/**
 * 底部终端面板（PyCharm 式底部工具窗）：固定在对话列最下方、整宽展开，
 * 上沿可拖拽调整高度并记住上次高度；收起时只留一条「终端」触发条。
 *
 * 终端只在展开期间挂载：收起即断开 WebSocket，后端随即终止子进程。
 */
export function TerminalDock({ command, open, onToggle, workspace }: TerminalDockProps) {
  const [height, setHeight] = useState(readHeight)
  const dragRef = useRef<{ startY: number; startHeight: number } | null>(null)

  useEffect(() => {
    try {
      localStorage.setItem(HEIGHT_KEY, String(height))
    } catch {
      // 写不进去也不影响使用。
    }
  }, [height])

  const onGripDown = useCallback(
    (event: React.PointerEvent<HTMLDivElement>) => {
      if (event.button !== 0) return
      event.preventDefault()
      dragRef.current = { startY: event.clientY, startHeight: height }
      event.currentTarget.setPointerCapture?.(event.pointerId)
    },
    [height],
  )

  const onGripMove = useCallback((event: React.PointerEvent<HTMLDivElement>) => {
    const drag = dragRef.current
    if (!drag) return
    // 向上拖（clientY 变小）→ 终端变高。
    setHeight(clampHeight(drag.startHeight + (drag.startY - event.clientY)))
  }, [])

  const onGripUp = useCallback((event: React.PointerEvent<HTMLDivElement>) => {
    dragRef.current = null
    event.currentTarget.releasePointerCapture?.(event.pointerId)
  }, [])

  return (
    <section
      id="ua-terminal-panel"
      className={`termdock${open ? ' termdock--open' : ''}`}
      style={open ? { height: `${height}px` } : undefined}
      aria-label="终端面板"
    >
      {open && (
        <>
          <div
            className="termdock__grip"
            role="separator"
            aria-orientation="horizontal"
            aria-label="调整终端高度"
            title="拖动调整终端高度"
            onPointerDown={onGripDown}
            onPointerMove={onGripMove}
            onPointerUp={onGripUp}
            onPointerCancel={onGripUp}
          />
          <div className="termdock__body">
            <TerminalTab command={command} key={workspace ?? ''} active workspace={workspace} onClose={onToggle} />
          </div>
        </>
      )}
      <div className="termdock__strip">
        <button
          type="button"
          className={`termdock__trigger${open ? ' is-on' : ''}`}
          aria-expanded={open}
          aria-controls="ua-terminal-panel"
          onClick={onToggle}
          title={open ? '收起终端（结束当前终端会话） (Ctrl+`)' : '打开终端 (Ctrl+`)'}
        >
          <Icon name="terminal" size={14} />
          <span>终端</span>
        </button>
      </div>
    </section>
  )
}
