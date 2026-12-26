import { readToolState, TOOL_STATE_KEYS, TOOL_STATE_LABELS } from '../core/api/client'
import type { ToolInfo } from '../core/contracts/types'

export interface ToolStateTagsProps {
  tool: ToolInfo
  /** 单个标签 Span 的 class：`tag`（设置弹层）或 `ops__meta`（运行面板）。 */
  className?: string
  /** title 后缀；运行面板可传空串以只显示栏名。 */
  titleSuffix?: string
}

/** 工具态六栏：只读后端 /tools 字段，缺字段显示 unknown（不按来源/风险推断）。 */
export function ToolStateTags({
  tool,
  className = 'tag',
  titleSuffix = '：后端字段，缺失显示 unknown',
}: ToolStateTagsProps) {
  return (
    <>
      {TOOL_STATE_KEYS.map((key) => (
        <span
          className={className}
          key={key}
          title={`${TOOL_STATE_LABELS[key]}${titleSuffix}`}
        >
          {TOOL_STATE_LABELS[key]}：{readToolState(tool, key)}
        </span>
      ))}
    </>
  )
}
