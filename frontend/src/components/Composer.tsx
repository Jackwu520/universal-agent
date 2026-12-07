import { useEffect, useRef, useState } from 'react'

import type { PermissionMode } from '../lib/types'
import { Icon } from './Icon'
import { PermissionPicker } from './PermissionPicker'

interface ComposerProps {
  streaming: boolean
  disabled: boolean
  permission: PermissionMode
  onPermissionChange: (mode: PermissionMode) => void
  onSend: (text: string) => void
  onStop: () => void
}

/** 输入框。Enter 发送 / Shift+Enter 换行，和大多数 IM 一致；流式中变成停止按钮。 */
export function Composer({
  streaming,
  disabled,
  permission,
  onPermissionChange,
  onSend,
  onStop,
}: ComposerProps) {
  const [text, setText] = useState('')
  const ref = useRef<HTMLTextAreaElement>(null)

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
