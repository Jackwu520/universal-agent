import { useEffect, useState } from 'react'

import { requestOpenFile } from '../../shared/bus'
import type { ToolItem } from '../../core/state/chat'
import { failureReason, toolSummary } from '../../shared/summary'
import { Icon, type IconName } from '../../shared/Icon'
import { WidgetView } from '../../shared/WidgetView'

const ICON: Record<ToolItem['status'], IconName> = {
  running: 'loader',
  ok: 'check',
  error: 'alert',
}

/** 只有"对一个文件动手"的工具才值得给"打开"入口；list_dir 的 path 是目录。 */
const FILE_TOOLS = new Set(['read_file', 'write_file', 'edit_file'])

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

  // 参数里的路径：模型改了这个文件，用户十有八九想看一眼——原来只能自己记住路径，
  // 再去工作区里一层层点开。
  const targetPath = typeof item.args.path === 'string' ? item.args.path : ''
  const canOpen =
    targetPath.length > 0 &&
    !targetPath.startsWith('/') &&
    !targetPath.includes('..') &&
    FILE_TOOLS.has(item.name)

  return (
    <div className={`tool tool--${item.status}`}>
      <div className="tool__row">
        <button
          className="tool__head"
          onClick={() => setOpen((prev) => !prev)}
          type="button"
          aria-expanded={open}
        >
          <span className="tool__icon">
            <Icon name={ICON[item.status]} size={14} />
          </span>
          <span className="tool__name">{item.name}</span>
          {showSummary && <span className="tool__summary">{summary}</span>}
          <span className="tool__meta">
            {item.status === 'running' ? '运行中' : `${item.durationMs} ms`}
          </span>
        </button>
        {canOpen && (
          <button
            className="tool__open"
            type="button"
            title={`在文件抽屉中打开 ${targetPath}`}
            aria-label={`在文件抽屉中打开 ${targetPath}`}
            onClick={() => requestOpenFile(targetPath)}
          >
            <Icon name="file" size={12} />
            <span className="tool__open-text">打开</span>
          </button>
        )}
        {/* 折叠箭头留在最右边：它是"这行能展开"的信号，被「打开」挡住就失效了。 */}
        <Icon
          name={open ? 'chevronDown' : 'chevronRight'}
          size={14}
          className="tool__chev"
        />
      </div>

      {item.widgets.map((widget, index) => (
        <WidgetView key={index} widget={widget} />
      ))}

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
