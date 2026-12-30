import DOMPurify from 'dompurify'
import { useCallback, useEffect, useMemo, useState } from 'react'
import type { MouseEvent } from 'react'

import { highlightCode, type LangInfo } from '../../shared/lang'

interface CodeViewProps {
  onEdit?: (text: string) => void
  content: string
  lang: LangInfo
  /** 当前行变化时通知外层（1 起算），给底部状态栏显示 Ln。 */
  onCaret?: (line: number) => void
}

/**
 * 代码视图：行号 + 语法高亮 + 当前行。
 *
 * 行号单独一列而不是拼进代码文本：拼进去复制时会连行号一起复制走，
 * 而复制代码是这个界面最常用的动作。两列的 line-height 必须完全一致
 * （都读 --code-line-h），否则滚到 300 行以后编号就和代码错位了。
 *
 * 当前行是一层绝对定位的色块，垫在代码下面，而不是把代码按行拆成 div：
 * highlight.js 输出的 <span> 会跨行，按行切割会切坏标签，只能整块渲染。
 */
export function CodeView({ content, lang, onCaret, onEdit }: CodeViewProps) {
  const lines = useMemo(() => content.split('\n'), [content])
  // 高亮结果是 HTML 字符串，本地文件也可能含 <script>：统一过一遍 DOMPurify。
  const html = useMemo(
    () => DOMPurify.sanitize(highlightCode(content, lang.id)),
    [content, lang.id],
  )

  const [active, setActive] = useState(0)

  // 换文件时回到第一行由调用方的 key 负责：组件按路径重挂载，active 自然归零。
  // 在这里用 effect 监听 content 归零，会多一次渲染，而且两处状态容易打架。

  useEffect(() => {
    onCaret?.(active + 1)
  }, [active, onCaret])

  // 点行号选中整行。事件委托到行号列上，避免给几千个行号各挂一个 onClick。
  const pickLine = useCallback((event: MouseEvent<HTMLDivElement>) => {
    const target = (event.target as HTMLElement).closest<HTMLElement>('[data-line]')
    if (!target) return
    const index = Number(target.dataset.line)
    if (Number.isInteger(index) && index >= 0) setActive(index)
  }, [])

  return (
    <div className="codeview">
      <div className="codeview__inner">
        <div className="codeview__gutter" onClick={pickLine} role="presentation">
          {lines.map((_, index) => (
            <span
              key={index}
              data-line={index}
              className={index === active ? 'is-active' : undefined}
            >
              {index + 1}
            </span>
          ))}
        </div>
        <div className="codeview__code">
          <div
            className="codeview__halo"
            aria-hidden="true"
            style={{ top: `calc(var(--code-pad-y) + ${active} * var(--code-line-h))` }}
          />
          <pre className="codeview__pre" aria-hidden={!!onEdit} tabIndex={onEdit ? -1 : 0}>
            <code
              className={`hljs language-${lang.id}`}
              dangerouslySetInnerHTML={{ __html: html }}
            />
          </pre>
          {onEdit && <textarea className="ide-input" aria-label="编辑代码" spellCheck={false}
            wrap="off" value={content}
            onChange={e=>onEdit(e.currentTarget.value)}
            onSelect={e=>setActive(e.currentTarget.value.slice(0,e.currentTarget.selectionStart).split('\n').length-1)}
            onKeyDown={e=>{
              if(e.key!=='Tab'||e.shiftKey)return
              e.preventDefault()
              const el=e.currentTarget
              const pos=el.selectionStart
              onEdit(content.slice(0,pos)+'    '+content.slice(el.selectionEnd))
              requestAnimationFrame(()=>el.setSelectionRange(pos+4,pos+4))
            }} />}

        </div>
      </div>
    </div>
  )
}
