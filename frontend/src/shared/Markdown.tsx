import { useRef, useState, type ReactNode } from 'react'
import ReactMarkdown from 'react-markdown'
import rehypeHighlight from 'rehype-highlight'
import remarkGfm from 'remark-gfm'

import { Icon } from './Icon'

/**
 * Markdown 渲染。只开放 GFM（表格 / 删除线 / 任务列表），不引入 raw HTML——
 * 模型输出里的 `<script>` 必须当字面量，不能当标签。
 */
export function Markdown({ text }: { text: string }) {
  return (
    <div className="md">
      <ReactMarkdown
        remarkPlugins={[remarkGfm]}
        rehypePlugins={[[rehypeHighlight, { detect: true, ignoreMissing: true }]]}
        components={{ pre: CodeBlock, table: TableBlock }}
      >
        {text}
      </ReactMarkdown>
    </div>
  )
}

/**
 * 表格套一层带边框的账页容器：宽表格在容器内横向滚动，不把整段正文撑破。
 * 不转发 table 的其余属性（markdown 表格不带属性，node 也不能透传到 DOM）。
 */
function TableBlock({ children }: { children?: ReactNode }) {
  return (
    <div className="table-wrap">
      <table>{children}</table>
    </div>
  )
}

/**
 * 代码块加复制按钮。
 *
 * 用 textContent 取内容而不是把 children 重新拼一遍：高亮后的代码是一堆
 * <span>，按节点拼容易漏行、漏缩进，而 textContent 就是它最终的样子。
 */
function CodeBlock({ children }: { children?: ReactNode }) {
  const ref = useRef<HTMLPreElement>(null)
  const [copied, setCopied] = useState(false)

  const copy = async () => {
    const value = ref.current?.textContent ?? ''
    if (!value) return
    try {
      await navigator.clipboard.writeText(value)
      setCopied(true)
      window.setTimeout(() => setCopied(false), 1500)
    } catch {
      // 非 HTTPS 或权限被拒时复制不可用，静默失败即可，不要弹一个报错打断阅读。
    }
  }

  return (
    <div className="codeblock">
      <pre ref={ref}>{children}</pre>
      <button className="codeblock__copy" type="button" onClick={() => void copy()}>
        <Icon name={copied ? 'check' : 'copy'} size={12} />
        {copied ? '已复制' : '复制'}
      </button>
    </div>
  )
}
