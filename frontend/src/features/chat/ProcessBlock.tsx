import { useEffect, useState } from 'react'

import type { AssistantItem, ProcessItem, TurnMeta, TurnStatus } from '../../core/state/chat'
import { formatDuration } from '../../core/state/chat'
import { Icon, type IconName } from '../../shared/Icon'
import { cacheHitLabel, contextShareLabel } from '../../shared/usage'
import { AssistantMessage, NoteMessage } from './Message'
import { ToolCard } from './ToolCard'

/**
 * 一轮「思考与工具」的折叠块。
 *
 * 运行中默认展开，思考和工具卡实时可见；这一轮结束（或翻回历史会话）后
 * 自动收成一行摘要：`✓ 已完成 · 3 步 · 2 个工具 · 12.4s · 展开过程`。
 * 点一下能回看全部过程，再点收起。失败 / 被拦截时不藏原因，摘要行里直接写出来。
 *
 * 折叠状态用「绑在当前相位上的手动选择」表示：
 *   override.running === running 才生效；运行结束那一刻旧选择自动失效 → 折叠。
 * 这样不用 effect 里 setState，也不会在挂载时误触发一轮重渲染。
 */
interface ProcessBlockProps {
  meta: TurnMeta
  items: ProcessItem[]
  /** 上下文窗口（token，来自后端设置）；未知时摘要行只显示缓存命中，不显示占比。 */
  contextWindow?: number | null
}

const ICON: Record<TurnStatus, IconName> = {
  running: 'loader',
  done: 'check',
  error: 'alert',
  stopped: 'stop',
  blocked: 'alert',
  incomplete: 'alert',
}

const LABEL: Record<TurnStatus, string> = {
  running: '进行中',
  done: '已完成',
  error: '出错',
  stopped: '已停止',
  blocked: '已拦截',
  incomplete: '未完成',
}

export function ProcessBlock({ meta, items, contextWindow }: ProcessBlockProps) {
  const running = meta.status === 'running'
  const [override, setOverride] = useState<{ running: boolean; open: boolean } | null>(null)
  const expanded = override && override.running === running ? override.open : running

  // 运行中让摘要里的耗时每半秒走一格。只在计时器回调里取当前时间，渲染里不读时钟。
  const [now, setNow] = useState(0)
  useEffect(() => {
    if (!running) return
    const timer = window.setInterval(() => setNow(Date.now()), 500)
    return () => window.clearInterval(timer)
  }, [running])

  // 唯一能当正文的助手消息：本轮最后一条带文字的 assistant。
  // 它留在折叠块外面当回答，过程里只保留它的思考（如果同一条消息里既有思考又有回答）。
  let answerIndex = -1
  if (!running) {
    for (let index = items.length - 1; index >= 0; index -= 1) {
      const item = items[index]
      if (item.kind === 'assistant' && item.text.trim().length > 0) {
        answerIndex = index
        break
      }
    }
  }
  const answer = answerIndex >= 0 ? (items[answerIndex] as AssistantItem) : null

  const bodyItems: ProcessItem[] = []
  items.forEach((item, index) => {
    if (item.kind === 'assistant') {
      if (item.reasoning.trim().length > 0) bodyItems.push(item)
      else if (index !== answerIndex && (item.text.length > 0 || item.streaming)) bodyItems.push(item)
      return
    }
    bodyItems.push(item)
  })
  const hasBody = bodyItems.length > 0

  const tools = items.reduce((count, item) => count + (item.kind === 'tool' ? 1 : 0), 0)
  const elapsedMs = running
    ? Math.max(0, (now || (meta.startedAt ?? 0)) - (meta.startedAt ?? 0))
    : meta.startedAt !== null && meta.endedAt !== null
      ? Math.max(0, meta.endedAt - meta.startedAt)
      : 0
  const hasDuration = running || (meta.startedAt !== null && meta.endedAt !== null)

  const parts: string[] = []
  if (running) {
    // 刚开始跑、连第一步都还没登记时，说"思考中"比"0 步"像人话。
    if (meta.steps > 0) parts.push(`第 ${meta.steps} 步`)
    else if (tools === 0) parts.push('思考中')
  } else if (meta.steps > 0) {
    parts.push(`${meta.steps} 步`)
  }
  if (tools > 0) parts.push(`${tools} 个工具`)
  // 每轮都把缓存命中量摆在摘要行上：不用点开过程，也能知道这一轮省了多少 prompt。
  const usage = meta.usage
  if (
    usage.cache_read_tokens > 0 ||
    usage.input_tokens > 0 ||
    usage.cache_write_tokens > 0 ||
    usage.output_tokens > 0
  ) {
    parts.push(cacheHitLabel(usage))
  }
  // 上下文占比跟着同一轮走：窗口已知才有分母，不展开也能看到这一轮用了多少上下文。
  const share = contextShareLabel(meta.contextTokens, contextWindow)
  if (share) parts.push(share)
  if (hasDuration) parts.push(formatDuration(elapsedMs))
  if (!running && meta.error) parts.unshift(meta.error)

  const showSummary = running || hasBody || meta.status !== 'done'
  if (!showSummary) return answer ? <AssistantMessage item={answer} mode="answer" /> : null

  const toggle = () => setOverride({ running, open: !expanded })
  const metaText = parts.join(' · ')
  const title =
    meta.error && !metaText.includes(meta.error)
      ? meta.error
      : running
        ? '这一轮还在跑，点一下可以收起过程'
        : expanded
          ? '收起这一轮的思考与工具'
          : '展开这一轮的思考与工具'

  return (
    <>
      <div className={`process process--${meta.status}${expanded ? ' is-open' : ''}`} data-status={meta.status}>
        {hasBody ? (
          <button
            type="button"
            className="process__toggle"
            onClick={toggle}
            aria-expanded={expanded}
            title={title}
          >
            <span className="process__icon">
              <Icon name={ICON[meta.status]} size={14} />
            </span>
            <span className="process__label">{LABEL[meta.status]}</span>
            {metaText && <span className="process__meta">{metaText}</span>}
            <span className="process__hint">
              {expanded ? '收起过程' : '展开过程'}
              <Icon name={expanded ? 'chevronDown' : 'chevronRight'} size={13} />
            </span>
          </button>
        ) : (
          <div className="process__toggle process__toggle--static" title={title}>
            <span className="process__icon">
              <Icon name={ICON[meta.status]} size={14} />
            </span>
            <span className="process__label">{LABEL[meta.status]}</span>
            {metaText && <span className="process__meta">{metaText}</span>}
          </div>
        )}

        {expanded && hasBody && (
          <div className="process__body">
            {bodyItems.map((item) => {
              if (item.kind === 'tool') return <ToolCard key={item.key} item={item} />
              if (item.kind === 'note') return <NoteMessage key={item.key} item={item} />
              // 已经作为回答放在外面的那条：过程里只留它的思考，正文不重复显示。
              const reasoningOnly = answer !== null && item.key === answer.key
              return (
                <AssistantMessage
                  key={item.key}
                  item={reasoningOnly ? { ...item, text: '' } : item}
                  mode="process"
                />
              )
            })}
          </div>
        )}
      </div>

      {/* 回答放在折叠块外面：套进 .process 的 72px 缩进会和 .msg 的 72px 叠加成双层缩进。 */}
      {answer && <AssistantMessage item={answer} mode="answer" />}
    </>
  )
}
