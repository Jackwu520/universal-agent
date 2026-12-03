import { useState } from 'react'

import type { AssistantItem, NoteItem, UserItem } from '../lib/chat'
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
  const empty = !item.text && !item.reasoning

  return (
    <div className="msg">
      <div className="msg__avatar">AI</div>
      <div className="msg__body">
        {/* 思维链默认折叠：它是过程，不是结论。但保留入口，出问题时要能回看。 */}
        {item.reasoning && (
          <div className="row small" style={{ marginBottom: 4 }}>
            <button
              className="btn btn--ghost"
              style={{ height: 22, padding: '0 6px', fontSize: 12 }}
              onClick={() => setShowReasoning((prev) => !prev)}
              type="button"
            >
              {showReasoning ? '▾' : '▸'} 思考过程
            </button>
          </div>
        )}
        {showReasoning && item.reasoning && (
          <div className="bubble" style={{ whiteSpace: 'pre-wrap', opacity: 0.85 }}>
            {item.reasoning}
          </div>
        )}
        {item.text && <Markdown text={item.text} />}
        {item.streaming && <span className={empty ? 'cursor' : 'cursor'} />}
      </div>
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
