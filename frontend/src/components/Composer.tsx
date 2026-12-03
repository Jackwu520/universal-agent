import { useEffect, useRef, useState } from 'react'

interface ComposerProps {
  streaming: boolean
  disabled: boolean
  onSend: (text: string) => void
  onStop: () => void
}

/** 输入框。Enter 发送 / Shift+Enter 换行，和大多数 IM 一致；流式中变成停止按钮。 */
export function Composer({ streaming, disabled, onSend, onStop }: ComposerProps) {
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
    <div className="composer">
      <div className="composer__inner">
        <div className="composer__box">
          <textarea
            ref={ref}
            className="composer__input"
            value={text}
            rows={1}
            placeholder={disabled ? '先选择一个会话' : '输入消息，Enter 发送，Shift+Enter 换行'}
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
            <button className="btn btn--danger" onClick={onStop} type="button">
              停止
            </button>
          ) : (
            <button
              className="btn btn--primary"
              onClick={submit}
              disabled={!text.trim() || disabled}
              type="button"
            >
              发送
            </button>
          )}
        </div>
        <div className="composer__hint">
          <span>工具调用默认需要审批，可在弹窗中选择「本会话全部允许」</span>
          <span>{text.length > 0 ? `${text.length} 字` : ''}</span>
        </div>
      </div>
    </div>
  )
}
