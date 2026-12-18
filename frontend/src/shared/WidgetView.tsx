import DOMPurify from 'dompurify'

import type { WidgetBlock } from '../core/contracts/types'

/**
 * 内联图表的安全渲染。
 *
 * 服务端已经按渲染契约校验过一次（见 visual/contract.py），这里**仍然**净化：
 * 事件日志可以被导出、重放，甚至人工编辑；只有两道关卡都在，才不依赖"上游永远正确"。
 * 模型永远看不到 markup 源码，也就不可能靠提示注入塞一段脚本进来。
 */
const RULES = {
  USE_PROFILES: { svg: true },
  FORBID_TAGS: ['foreignObject', 'script', 'style', 'a', 'image', 'use', 'animate', 'set'],
  FORBID_ATTR: ['onload', 'onerror', 'onclick', 'href', 'xlink:href', 'style', 'filter'],
}

export function WidgetView({ widget }: { widget: WidgetBlock }) {
  if (!widget.markup) return null
  const safe = DOMPurify.sanitize(widget.markup, RULES)
  if (!safe) return null

  return (
    <div className="widget">
      {widget.title ? <div className="widget__title">{widget.title}</div> : null}
      <div className="widget__canvas" dangerouslySetInnerHTML={{ __html: safe }} />
    </div>
  )
}
