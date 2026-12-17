import { useCallback, useEffect, useRef, useState } from 'react'

import type { PermissionMode } from '../lib/types'
import { Fish } from './Fish'
import type { FishBaseMood } from './Fish'
import { Icon } from './Icon'
import { PermissionPicker } from './PermissionPicker'
import { QuotaCard } from './QuotaCard'

interface ComposerProps {
  streaming: boolean
  disabled: boolean
  permission: PermissionMode
  /** 案头鲸阿墨此刻的姿势（由 App 从运行状态派生，见 App.tsx 的 fishMood）。 */
  fishMood: FishBaseMood
  /** 出错时点鱼：顺手清掉错误条。 */
  onFishPoke?: () => void
  onPermissionChange: (mode: PermissionMode) => void
  onSend: (text: string) => void
  onStop: () => void
}

/** 输入框。Enter 发送 / Shift+Enter 换行，和大多数 IM 一致；流式中变成停止按钮。 */
export function Composer({
  streaming,
  disabled,
  permission,
  fishMood,
  onFishPoke,
  onPermissionChange,
  onSend,
  onStop,
}: ComposerProps) {
  const [text, setText] = useState('')
  const [quotaOpen, setQuotaOpen] = useState(false)
  const ref = useRef<HTMLTextAreaElement>(null)
  const closeQuota = useCallback(() => setQuotaOpen(false), [])
  const toggleQuota = useCallback(() => setQuotaOpen((prev) => !prev), [])

  // 高度跟着内容长，但到上限就内部滚动，避免输入框把对话区顶没。
  useEffect(() => {
    const node = ref.current
    if (!node) return
    node.style.height = 'auto'
    node.style.height = `${Math.min(node.scrollHeight, 220)}px`
  }, [text])

  const submit = () => {
    const value = text.trim()
    if (!value || streaming || disabled) return
    onSend(value)
    setText('')
  }

  return (
    <div className={`composer${permission === 'allow' ? ' composer--loose' : ''}`}>
      <div className="composer__inner">
        <Fish
          mood={fishMood}
          typing={text.length > 0}
          onPoke={onFishPoke}
          paused={quotaOpen}
          onQuota={toggleQuota}
        />
        <QuotaCard open={quotaOpen} onClose={closeQuota} />
        <div className="composer__box">
          <textarea
            ref={ref}
            className="composer__input"
            value={text}
            rows={1}
            aria-label="输入消息"
            placeholder={disabled ? '先选择一个会话' : '输入消息，Enter 发送'}
            disabled={disabled}
            onChange={(event) => setText(event.target.value)}
            onKeyDown={(event) => {
              if (event.key === 'Enter' && !event.shiftKey && !event.nativeEvent.isComposing) {
                event.preventDefault()
                submit()
              }
            }}
          />
          {streaming ? (
            <button className="composer__stop" onClick={onStop} type="button" aria-label="停止生成">
              <Icon name="stop" size={13} />
              停止
            </button>
          ) : (
            <button
              className="composer__send"
              onClick={submit}
              disabled={!text.trim() || disabled}
              type="button"
              aria-label="发送"
              title="发送（Enter）"
            >
              <Icon name="arrowUp" size={18} />
            </button>
          )}
        </div>
        <div className="composer__footer">
          <PermissionPicker value={permission} onChange={onPermissionChange} />
          <button
            type="button"
            className={`composer__quota${quotaOpen ? ' is-on' : ''}`}
            onClick={toggleQuota}
            aria-expanded={quotaOpen}
            title="阿墨的账本：看看当前模型的额度与用量（双击阿墨也行）"
          >
            <Icon name="sparkles" size={12} />
            <span className="composer__quota-text">阿墨账本</span>
          </button>
          <span className="composer__meta">
            <span className="composer__kbd">
              <kbd>Enter</kbd> 发送 · <kbd>Shift</kbd> + <kbd>Enter</kbd> 换行
            </span>
            {text.length > 0 && <span className="composer__count">{text.length} 字</span>}
          </span>
        </div>
      </div>
    </div>
  )
}
