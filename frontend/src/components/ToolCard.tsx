import { useEffect, useState } from 'react'

import type { ToolItem } from '../lib/chat'
import { failureReason, toolSummary } from '../lib/summary'

const ICON: Record<ToolItem['status'], string> = {
  running: '◌',
  ok: '✓',
  error: '✕',
}

/**
 * 一次工具调用。默认折叠——对话里工具输出往往比回答长得多，
 * 全部展开会把正文挤到屏幕外。失败时自动展开，因为那时原因才是重点。
 */
export function ToolCard({ item }: { item: ToolItem }) {
  const [open, setOpen] = useState(item.status === 'error')

  useEffect(() => {
    // 从"运行中"变成"失败"时自动展开；成功则保持用户当前的折叠选择。
    if (item.status === 'error') setOpen(true)
  }, [item.status])

  const summary =
    item.status === 'error'
      ? failureReason(item.content)
      : toolSummary(item.name, item.args, item.value, item.content)
  // 兜底分支会返回"工具名 + 首行"，若首行恰好是工具名（或没有结果），
  // 右边就会重复左边一遍。宁可不显示，也别显示 "mock_observe mock_observe"。
  const showSummary = summary.length > 0 && summary !== item.name

  const hasArgs = Object.keys(item.args).length > 0
  const hasResult = item.content.trim().length > 0

  return (
    <div className={`tool tool--${item.status}`}>
      <button className="tool__head" onClick={() => setOpen((prev) => !prev)} type="button">
        <span className="tool__icon">{ICON[item.status]}</span>
        <span className="tool__name">{item.name}</span>
        {showSummary && <span className="tool__summary">{summary}</span>}
        <span className="tool__meta">
          {item.status === 'running' ? '运行中' : `${item.durationMs} ms`}
        </span>
        <span className="tool__meta">{open ? '▾' : '▸'}</span>
      </button>

      {open && (
        <div className="tool__body">
          {hasArgs && (
            <div className="tool__section">
              <div className="tool__label">参数</div>
              <pre className="tool__code">{JSON.stringify(item.args, null, 2)}</pre>
            </div>
          )}
          {hasResult && (
            <div className="tool__section">
              <div className="tool__label">{item.status === 'error' ? '错误' : '结果'}</div>
              <pre className={`tool__code${item.status === 'error' ? ' tool__code--error' : ''}`}>
                {item.content}
              </pre>
            </div>
          )}
          {item.decision && item.decision !== 'allow' && (
            <div className="tool__section">
              <div className="tool__label">审批</div>
              <div className="small muted">{item.decision}</div>
            </div>
          )}
        </div>
      )}
    </div>
  )
}
