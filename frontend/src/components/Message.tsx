import { useState } from 'react'

import type { AssistantItem, NoteItem, UserItem } from '../lib/chat'
import { Icon } from './Icon'
import { Markdown } from './Markdown'

export function UserMessage({ item }: { item: UserItem }) {
  return (
    <div className="msg msg--user">
      <div className="msg__body">
        <div className="bubble bubble--user">{item.text}</div>
      </div>
    </div>
  )
}

export function AssistantMessage({ item }: { item: AssistantItem }) {
  const [showReasoning, setShowReasoning] = useState(false)

  return (
    <div className="msg">
      <div className="msg__avatar" aria-hidden="true">
        AI
      </div>
      <div className="msg__body">
        {/* 思维链默认折叠：它是过程，不是结论。但保留入口，出问题时要能回看。 */}
        {item.reasoning && (
          <button
            className={`reasoning-toggle${showReasoning ? ' is-open' : ''}`}
            onClick={() => setShowReasoning((prev) => !prev)}
            type="button"
            aria-expanded={showReasoning}
          >
            <Icon name={showReasoning ? 'chevronDown' : 'chevronRight'} size={13} />
            思考过程
          </button>
        )}
        {showReasoning && item.reasoning && (
          <div className="bubble bubble--reasoning">{item.reasoning}</div>
        )}
        {item.text && <Markdown text={item.text} />}
        {item.streaming && <span className="cursor" aria-hidden="true" />}
        {item.text && !item.streaming && <CopyAction text={item.text} />}
      </div>
    </div>
  )
}

/** 复制回答。悬停才出现：常驻一排按钮会让每段回答都多一条尾巴。 */
function CopyAction({ text }: { text: string }) {
  const [copied, setCopied] = useState(false)

  const copy = async () => {
    try {
      await navigator.clipboard.writeText(text)
      setCopied(true)
      window.setTimeout(() => setCopied(false), 1500)
    } catch {
      // 非 HTTPS / 无权限时静默失败，不打断阅读。
    }
  }

  return (
    <div className="msg__actions">
      <button className="msg__action" type="button" onClick={() => void copy()}>
        <Icon name={copied ? 'check' : 'copy'} size={13} />
        {copied ? '已复制' : '复制'}
      </button>
    </div>
  )
}

/** 系统注记（目前只有"上下文已压缩"）。刻意做得比消息轻：它是解释，不是对话。 */
export function NoteMessage({ item }: { item: NoteItem }) {
  return (
    <div className="note" role="note">
      <span className="note__line" />
      <span className="note__text" title={item.hint}>
        {item.text}
      </span>
      <span className="note__line" />
    </div>
  )
}
