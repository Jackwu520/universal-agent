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
import { Markdown } from '../../shared/Markdown'

const STATUS_TEXT: Record<AvatarMood, string> = {
  idle: '待命中',
  streaming: '正在回复',
  tool: '正在调用工具',
  approval: '等你批准',
  error: '出了点问题',
  done: '已完成',
}

/** 还没有任何回复时角色自己说的话：按当前姿势给一句，不让气泡空着。 */
const IDLE_REPLY: Record<AvatarMood, string> = {
  idle: '我在。直接说你想做什么，我来动手。',
  streaming: '让我想想…',
  tool: '正在处理，稍等一下。',
  approval: '有个操作需要你确认，同意后我就继续。',
  error: '这一步没走通。可以让我再试一次，或者换个说法。',
  done: '做好了。',
}

interface CompanionViewProps {
  /** 会话标题。 */
  title: string
  mood: AvatarMood
  /** 最新一条助手输出（流式中持续增长）。 */
  reply: string
  /** 还没有正文时的思考摘要。 */
  thinking?: string
  active: boolean
  /** 空会话时的起手式：点一下就发出去。 */
  prompts?: readonly string[]
  onPrompt?: (text: string) => void
  /** 退出角色模式，回完整对话界面。 */
  onExit: () => void
  /** 输入台（复用 Composer，小号立绘由外层关掉）。 */
  children: ReactNode
}

/**
 * 角色模式舞台：大立绘 + 说话气泡 + 输入台。
 *
 * 纯展示层：状态（mood / 最近回复 / 是否在跑）都由 App 派生传入，渲染器只负责把
 * 「此刻的智能体状态」表现成姿势与气泡；没有新增后端字段。
 * 立绘用设定图原图（public/whale-girl.png，透明底），眨眼/口型等分层动作待分层素材到位
 * 后在 `AvatarStage` 的渲染器边界内替换，舞台与对话链路不需要改。
 */
export function CompanionView({
  title,
  mood,
  reply,
  thinking,
  active,
  prompts,
  onPrompt,
  onExit,
  children,
}: CompanionViewProps) {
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

  // 视线跟随：鼠标在舞台里移动时，整个人微微朝指针偏一点（动效克制，只改 1–2 度）。
  const handleMove = useCallback((event: ReactPointerEvent<HTMLDivElement>) => {
    const el = figureRef.current
    if (!el) return
    const rect = el.getBoundingClientRect()
    if (!rect.width || !rect.height) return
    const x = Math.max(-1, Math.min(1, (event.clientX - (rect.left + rect.width / 2)) / (rect.width * 1.6)))
    const y = Math.max(-1, Math.min(1, (event.clientY - (rect.top + rect.height / 2)) / (rect.height * 1.6)))
    el.style.setProperty('--look-x', x.toFixed(3))
    el.style.setProperty('--look-y', y.toFixed(3))
  }, [])

  const handleLeave = useCallback(() => {
    const el = figureRef.current
    if (!el) return
    el.style.setProperty('--look-x', '0')
    el.style.setProperty('--look-y', '0')
  }, [])

  const text = reply || thinking || IDLE_REPLY[mood]
  const thinkingOnly = !reply && Boolean(thinking)
  // 流式阶段先按纯文本追字（末端带光标），收尾后再切成排版好的 Markdown，避免整段重排闪烁。
  const richReply = Boolean(reply) && !active
  const showPrompts =
    Boolean(prompts?.length && onPrompt) && !reply && !thinking && !active && mood === 'idle'

  return (
    <section className={`companion companion--${mood}`} aria-label="角色模式">
      <header className="companion__bar">
        <span className="companion__eyebrow">角色模式</span>
        <h2 className="companion__title" title={title}>
          {title}
        </h2>
        <span className="companion__spacer" />
        <button
          type="button"
          className="btn btn--ghost btn--tiny companion__exit"
          onClick={onExit}
          title="回到完整对话界面"
        >
          <Icon name="message" size={14} />
          完整对话
        </button>
      </header>

      <div className="companion__main" onPointerMove={handleMove} onPointerLeave={handleLeave}>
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

        <div className={`companion__bubble${mood === 'error' ? ' is-error' : ''}`}>
          <div className="companion__bubble-head">
            <span className="companion__name">阿墨</span>
            <span className={`companion__status is-${mood}`} role="status">
              <span className="companion__dot" aria-hidden="true" />
              {STATUS_TEXT[mood]}
            </span>
            {active && (
              <span className="companion__voice" aria-hidden="true">
                <i />
                <i />
                <i />
                <i />
              </span>
            )}
          </div>
          <div className={`companion__text${thinkingOnly ? ' is-thinking' : ''}`}>
            {richReply ? <Markdown text={reply} /> : text}
            {active && reply ? <span className="companion__caret" aria-hidden="true" /> : null}
          </div>
          {showPrompts && prompts && onPrompt && (
            <div className="companion__quick">
              {prompts.map((item) => (
                <button
                  key={item}
                  type="button"
                  className="companion__prompt"
                  onClick={() => onPrompt(item)}
                >
                  {item}
                </button>
              ))}
            </div>
          )}
        </div>
      </div>

      <div className="companion__dock">{children}</div>
    </section>
  )
}
