import { useState } from 'react'

import type { AssistantItem, NoteItem, UserItem } from '../../core/state/chat'
import { Icon } from '../../shared/Icon'
import { Markdown } from '../../shared/Markdown'
import { useCopy } from '../../shared/useCopy'

export function UserMessage({ item }: { item: UserItem }) {
  return (
    <div className="msg msg--user">
      <div className="msg__body">
        <div className="bubble bubble--user">{item.text}</div>
      </div>
    </div>
  )
}

/**
 * 助手消息的三种出场方式：
 *   full    —— 旧会话 / 没被分轮的过程记录：思考过程自己有折叠入口；
 *   answer  —— 一轮的最终回答：正文外面只显示它，思考收在过程折叠里，不再重复；
 *   process —— 过程折叠块内部：思考直接摊开（由外层统一折叠），不带头像、不占脊线、
 *              不给复制按钮（回答那份已经有了）。
 */
export function AssistantMessage({
  item,
  mode = 'full',
}: {
  item: AssistantItem
  mode?: 'full' | 'answer' | 'process'
}) {
  const [showReasoning, setShowReasoning] = useState(false)
  const embedded = mode === 'process'
  const reasoningVisible = embedded
    ? item.reasoning.length > 0
    : mode === 'full' && showReasoning && item.reasoning.length > 0
  const showToggle = mode === 'full' && item.reasoning.length > 0

  return (
    <div className={`msg${embedded ? ' msg--embedded' : ''}`}>
      {!embedded && <div className="msg__avatar" aria-hidden="true" />}
      <div className="msg__body">
        {item.senderName || item.sender ? (
          <div className="msg__sender">{item.senderName || item.sender}</div>
        ) : !embedded && (
          <div className="msg__sender msg__sender--default">Universal Agent</div>
        )}
        {/* 思维链默认折叠：它是过程，不是结论。但保留入口，出问题时要能回看。 */}
        {showToggle && (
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
        {reasoningVisible && <div className="bubble bubble--reasoning">{item.reasoning}</div>}
        {item.text && <Markdown text={item.text} />}
        {item.streaming && <span className="cursor" aria-hidden="true" />}
        {embedded ? null : item.text && !item.streaming && <CopyAction text={item.text} />}
      </div>
    </div>
  )
}

/** 复制回答。悬停才出现：常驻一排按钮会让每段回答都多一条尾巴。 */
function CopyAction({ text }: { text: string }) {
  // 非 HTTPS / 无权限时静默失败，不打断阅读。
  const { copied, copy } = useCopy()

  return (
    <div className="msg__actions">
      <button className="msg__action" type="button" onClick={() => void copy(text)}>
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
