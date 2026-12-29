import { cloneElement, isValidElement, useRef, useState, type ReactElement, type ReactNode } from 'react'
import ReactMarkdown, { type Components } from 'react-markdown'
import rehypeHighlight from 'rehype-highlight'
import remarkGfm from 'remark-gfm'

import { requestOpenFile } from './bus'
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
        components={{ pre: CodeBlock, table: TableBlock, code: InlineCode, p: Paragraph }}
      >
        {normalizeOrderedLists(text)}
      </ReactMarkdown>
    </div>
  )
}

const ORDERED_ITEM = /^ {0,3}\d+\.\s/
const ANY_LIST_ITEM = /^ {0,3}(?:[-*+]|\d+\.)\s/
const CODE_FENCE = /^(`{3,}|~{3,})/

/**
 * 给紧贴在段落后面的有序列表补空行。
 *
 * CommonMark 只允许以 `1.` 开头的有序列表中断段落；模型常写成
 * `**仅见标题/摘要（…）**` 后紧跟 `4. xxx`（前一个列表停在 3），按规范会被当成
 * 上一段的续行，整份来源清单糊成一大段。代码块内不处理，其余位置若有序列表项
 * 紧跟非列表文字则补一个空行，让它照常渲染成列表。
 */
export function normalizeOrderedLists(text: string): string {
  const out: string[] = []
  let fence: string | null = null
  for (const line of text.split('\n')) {
    const fenceMatch = CODE_FENCE.exec(line.trimStart())
    if (fenceMatch) {
      const marker = fenceMatch[1][0]
      fence = fence === null ? marker : fence === marker ? null : fence
      out.push(line)
      continue
    }
    if (fence === null && ORDERED_ITEM.test(line)) {
      const prev = out.length > 0 ? out[out.length - 1] : ''
      if (prev.trim() !== '' && !ANY_LIST_ITEM.test(prev)) out.push('')
    }
    out.push(line)
  }
  return out.join('\n')
}

// ————————————————— 正文里的文件路径（点击 → 右侧文件抽屉） —————————————————

/**
 * 行内 code 里的文件路径渲染成可点按钮：模型写完文件后总会在回答里提一句
 * `two_sum.py`，用户十有八九想看一眼——以前只能自己记住路径去工作区里翻。
 *
 * 判定必须保守：误伤一个普通 code（比如 `n ≤ 10⁹`、`Solution.twoSum(...)`）
 * 比少一个链接糟糕得多，所以字符集用白名单、扩展名用白名单，两条都要过。
 * 裸文本路径（没反引号）不处理：正则拆自由文本的误伤没法兜住。
 */
const FILE_REF_CHARS = /^[\w.\-~:/\\\p{Script=Han}]+$/u

const FILE_REF_EXTENSIONS = new Set([
  // 代码
  'py', 'pyi', 'ipynb', 'js', 'jsx', 'ts', 'tsx', 'mjs', 'cjs', 'mts', 'cts',
  'go', 'rs', 'java', 'kt', 'kts', 'scala', 'c', 'h', 'cpp', 'hpp', 'cc', 'hh',
  'cxx', 'hxx', 'cs', 'fs', 'fsx', 'php', 'rb', 'pl', 'lua', 'r', 'jl', 'swift',
  'dart', 'vue', 'svelte', 'astro',
  // 数据与配置
  'json', 'jsonc', 'yaml', 'yml', 'toml', 'ini', 'cfg', 'conf', 'env', 'lock',
  'properties', 'proto', 'graphql', 'gql', 'prisma', 'tf', 'hcl', 'nix',
  // 文档与文本
  'md', 'markdown', 'mdx', 'txt', 'log', 'rst', 'adoc', 'tex', 'csv', 'tsv',
  // Web
  'html', 'htm', 'css', 'scss', 'less', 'sass', 'xml', 'svg', 'sql',
  // Shell 与脚本
  'sh', 'bash', 'zsh', 'fish', 'bat', 'cmd', 'ps1',
])

/** 一个行内 code 的内容像不像值得预览的文件路径。 */
function looksLikeFilePath(raw: string): boolean {
  const value = raw.trim()
  if (value.length < 3 || value.length > 260) return false
  if (value.includes('://')) return false // URL 不是文件
  if (!FILE_REF_CHARS.test(value)) return false
  const last = value.split(/[\\/]/).pop() ?? ''
  const dot = last.lastIndexOf('.')
  if (dot <= 0 || dot === last.length - 1) return false
  return FILE_REF_EXTENSIONS.has(last.slice(dot + 1).toLowerCase())
}

// 仅当整段由行内文件路径组成时使用卡片排版，句子中的文件仍是行内引用。
const Paragraph: Components['p'] = ({ node, children }) => {
  const filesOnly = node?.children.every((child) => {
    if (child.type === 'text') return !child.value.trim()
    if (child.type !== 'element' || child.tagName !== 'code') return false
    const [text] = child.children
    return text?.type === 'text' && looksLikeFilePath(text.value)
  })
  return <p className={filesOnly ? 'md__files' : undefined}>{children}</p>
}

/**
 * 行内 code。react-markdown v10 没有 inline prop：块级 code 是 `pre > code`，
 * 块级标记由 CodeBlock 注入 `data-md-block`（highlight 检测不出语言时块级没有
 * `language-*` 类，单行块也不含换行，那两条兜不住，只能靠显式标记）。
 */
function InlineCode({
  className,
  children,
  'data-md-block': isBlock,
}: {
  className?: string
  children?: ReactNode
  'data-md-block'?: string
}) {
  const text = typeof children === 'string' ? children : null
  const block =
    isBlock === 'true' ||
    text === null ||
    /language-/.test(className ?? '') ||
    text.includes('\n')
  if (block || !looksLikeFilePath(text)) return <code className={className}>{children}</code>
  const path = text.trim().replace(/\\/g, '/')
  return (
    <button
      type="button"
      className="md__fileref"
      title={`在工作区预览 ${path}`}
      data-format={path.split('.').pop()?.toUpperCase()}
      aria-label={`预览文件 ${path}`}
      onClick={() => requestOpenFile(path)}
    >
      <Icon name="file" size={11} className="md__fileref-icon" />
      {text}
    </button>
  )
}

/** 给 fenced 块里的 code 打上块级标记：InlineCode 靠它区分行内与块级。 */
function markBlockCode(children: ReactNode): ReactNode {
  if (!isValidElement(children)) return children
  return cloneElement(children as ReactElement<{ 'data-md-block'?: string }>, {
    'data-md-block': 'true',
  })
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
      <pre ref={ref}>{markBlockCode(children)}</pre>
      <button className="codeblock__copy" type="button" onClick={() => void copy()}>
        <Icon name={copied ? 'check' : 'copy'} size={12} />
        {copied ? '已复制' : '复制'}
      </button>
    </div>
  )
}
