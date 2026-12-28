import {
  useCallback,
  useEffect,
  useRef,
  useState,
  type PointerEvent as ReactPointerEvent,
  type ReactNode,
} from 'react'

import type { AvatarMood } from '../../avatar/AvatarStage'
import { PET_LINES } from '../../avatar/fishBrain'
import { Icon } from '../../shared/Icon'

/** 阿墨此刻的状态标签（侧栏置顶项与会话页眉共用）。 */
export const STATUS_TEXT: Record<AvatarMood, string> = {
  idle: '待命中',
  streaming: '正在回复',
  tool: '正在调用工具',
  approval: '等你批准',
  error: '出了点问题',
  done: '已完成',
}

/** 空会话时阿墨先开口的一句。 */
export const COMPANION_GREETING = '我在。直接说你想做什么，我来动手。'

interface CompanionViewProps {
  /** 当前会话标题（会话刚建/还没标题时可为空）。 */
  title?: string
  mood: AvatarMood
  active: boolean
  /** 回到同一会话的普通对话视图。 */
  onExit: () => void
  /** 右侧会话区：消息流、目标/计划条与输入台（沿用 App 里的普通对话组件）。 */
  children: ReactNode
}

/**
 * 「阿墨」会话：左侧是常驻的阿墨立绘，右侧是这个会话的普通消息流与输入台。
 *
 * 角色不再是一整页独立舞台，而是会话的一种呈现：内容都在消息流里，立绘只负责
 * 陪伴与状态。立绘用设定图原图（public/whale-girl.png，透明底），动作由「此刻姿势」
 * 的类名驱动（mood 来自 App）；点一下给一句摸头台词，鼠标移动时视线轻轻跟随。
 */
export function CompanionView({ title, mood, active, onExit, children }: CompanionViewProps) {
  // 点一下人物：给一句摸头台词，几秒后自动收起。
  const [pat, setPat] = useState<string | null>(null)
  const patTimer = useRef<number | null>(null)
  const figureRef = useRef<HTMLButtonElement | null>(null)

  useEffect(
    () => () => {
      if (patTimer.current !== null) window.clearTimeout(patTimer.current)
    },
    [],
  )

  const handlePat = useCallback(() => {
    const line = PET_LINES[Math.floor(Math.random() * PET_LINES.length)] ?? '嘿嘿…'
    setPat(line)
    if (patTimer.current !== null) window.clearTimeout(patTimer.current)
    patTimer.current = window.setTimeout(() => setPat(null), 1800)
  }, [])

  // 视线跟随：鼠标在角色区里移动时，整个人微微朝指针偏一点（动效克制，只改 1–2 度）。
  const handleMove = useCallback((event: ReactPointerEvent<HTMLDivElement>) => {
    const el = figureRef.current
    if (!el) return
    const rect = el.getBoundingClientRect()
    if (!rect.width || !rect.height) return
    const x = Math.max(
      -1,
      Math.min(1, (event.clientX - (rect.left + rect.width / 2)) / (rect.width * 1.6)),
    )
    const y = Math.max(
      -1,
      Math.min(1, (event.clientY - (rect.top + rect.height / 2)) / (rect.height * 1.6)),
    )
    el.style.setProperty('--look-x', x.toFixed(3))
    el.style.setProperty('--look-y', y.toFixed(3))
  }, [])

  const handleLeave = useCallback(() => {
    const el = figureRef.current
    if (!el) return
    el.style.setProperty('--look-x', '0')
    el.style.setProperty('--look-y', '0')
  }, [])

  return (
    <section className={`companion companion--${mood}`} aria-label="阿墨">
      <aside className="companion__stage" onPointerMove={handleMove} onPointerLeave={handleLeave}>
        <button
          ref={figureRef}
          type="button"
          className={`companion__figure${pat ? ' is-pat' : ''}`}
          onClick={handlePat}
          aria-label="摸摸阿墨"
          title="点一下"
        >
          <span className="companion__halo" aria-hidden="true" />
          <span className="companion__floor" aria-hidden="true" />
          <span className="companion__tilt">
            <img className="companion__sprite" src="/whale-girl.png" alt="" draggable={false} />
          </span>
          {pat && (
            <span className="companion__pat" role="status">
              {pat}
            </span>
          )}
        </button>
      </aside>

      <div className="companion__session">
        <header className="companion__head">
          <span className="companion__name">阿墨</span>
          <span className={`companion__status is-${mood}`} role="status">
            <span className="companion__dot" aria-hidden="true" />
            {STATUS_TEXT[mood]}
          </span>
          {title && (
            <span className="companion__head-title" title={title}>
              {title}
            </span>
          )}
          <span className="companion__spacer" />
          {active && (
            <span className="companion__voice" aria-hidden="true">
              <i />
              <i />
              <i />
              <i />
            </span>
          )}
          <button
            type="button"
            className="btn btn--ghost btn--tiny companion__exit"
            onClick={onExit}
            title="回到完整对话界面（同一会话）"
          >
            <Icon name="message" size={14} />
            完整对话
          </button>
        </header>

        {children}
      </div>
    </section>
  )
}
