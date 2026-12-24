import { useEffect, useState } from 'react'

import { api } from '../../core/api/client'
import type { ToolImage, ToolItem } from '../../core/state/chat'
import { requestOpenFile } from '../../shared/bus'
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

/** 变更卡：从 unified diff 统计增删行数（`+++`/`---` 文件头不计）。 */
function diffStats(diff: string): { added: number; removed: number } {
  let added = 0
  let removed = 0
  for (const line of diff.split('\n')) {
    if (line.startsWith('+++') || line.startsWith('---')) continue
    if (line.startsWith('+')) added += 1
    else if (line.startsWith('-')) removed += 1
  }
  return { added, removed }
}

/** diff 行的语义分类：文件头 / hunk 头 / 新增 / 删除 / 上下文。 */
function diffLineKind(line: string): string {
  if (line.startsWith('+++') || line.startsWith('---')) return 'file'
  if (line.startsWith('@@')) return 'hunk'
  if (line.startsWith('+')) return 'add'
  if (line.startsWith('-')) return 'del'
  return 'ctx'
}

/**
 * 附图 data URL 缓存：同一张图在折叠/展开、切换会话时反复渲染，
 * 每次都回后端读一遍既浪费也会闪一下加载态。只缓内存，不写存储。
 */
const imageCache = new Map<string, string>()

function imageLabel(image: ToolImage): string {
  if (image.caption) return image.caption
  if (image.path.startsWith('data:')) return '附图'
  const name = image.path.split(/[\\/]/).pop() ?? ''
  return name || '附图'
}

/** 工具附图缩略图：先占位，按需向 `/media/file` 要 data URL；失败如实标注。 */
function ToolImageThumb({
  image,
  onZoom,
}: {
  image: ToolImage
  onZoom: (image: ToolImage, src: string) => void
}) {
  const [src, setSrc] = useState(() =>
    image.path.startsWith('data:') ? image.path : (imageCache.get(image.path) ?? ''),
  )
  const [failed, setFailed] = useState(false)
  const label = imageLabel(image)

  useEffect(() => {
    if (src || image.path.length === 0 || image.path.startsWith('data:')) return
    let alive = true
    api
      .mediaFile(image.path)
      .then((preview) => {
        if (!alive) return
        if (preview.kind === 'image') {
          imageCache.set(image.path, preview.dataUrl)
          setSrc(preview.dataUrl)
        } else {
          setFailed(true)
        }
      })
      .catch(() => {
        if (alive) setFailed(true)
      })
    return () => {
      alive = false
    }
  }, [image.path, src])

  if (!src) {
    return (
      <div
        className={`tool__thumb tool__thumb--placeholder${failed ? ' tool__thumb--failed' : ''}`}
        title={failed ? `${label}（无法预览）` : `正在读取 ${label}`}
      >
        <span className="tool__thumb-box">
          <Icon name={failed ? 'file' : 'loader'} size={16} />
        </span>
        <span className="tool__thumb-caption">
          {failed ? `${label}（无法预览）` : label}
        </span>
      </div>
    )
  }

  return (
    <button
      type="button"
      className="tool__thumb"
      title={label}
      aria-label={`查看附图：${label}`}
      onClick={() => onZoom(image, src)}
    >
      <span className="tool__thumb-box">
        <img src={src} alt={label} loading="lazy" />
      </span>
      {image.caption ? <span className="tool__thumb-caption">{image.caption}</span> : null}
    </button>
  )
}

/** 点击缩略图后的放大预览：点遮罩、关闭按钮或按 Esc 收起。 */
function ImageLightbox({
  image,
  src,
  onClose,
}: {
  image: ToolImage
  src: string
  onClose: () => void
}) {
  useEffect(() => {
    const onKey = (event: KeyboardEvent) => {
      if (event.key === 'Escape') onClose()
    }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [onClose])

  return (
    <div
      className="backdrop media-zoom"
      role="dialog"
      aria-modal="true"
      aria-label="查看工具附图"
      onClick={onClose}
    >
      <figure className="media-zoom__frame" onClick={(event) => event.stopPropagation()}>
        <img src={src} alt={imageLabel(image)} />
        <figcaption className="media-zoom__bar">
          <span className="media-zoom__caption">{imageLabel(image)}</span>
          <button type="button" className="btn btn--ghost btn--tiny" onClick={onClose}>
            关闭
          </button>
        </figcaption>
      </figure>
    </div>
  )
}

/**
 * 一次工具调用。默认折叠——对话里工具输出往往比回答长得多，
 * 全部展开会把正文挤到屏幕外。失败时自动展开，因为那时原因才是重点。
 */
export function ToolCard({ item }: { item: ToolItem }) {
  const [open, setOpen] = useState(item.status === 'error')
  const [zoom, setZoom] = useState<{ image: ToolImage; src: string } | null>(null)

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

  // 变更卡：write_file / edit_file 的结果 value 里带 unified diff（diff / diff_truncated）。
  // 折叠时也能在头部看到 +N/−M 的改动规模，展开后按行着色显示完整 diff。
  const valueBag =
    item.value !== null && typeof item.value === 'object' && !Array.isArray(item.value)
      ? (item.value as Record<string, unknown>)
      : {}
  const diffText = typeof valueBag.diff === 'string' ? valueBag.diff : ''
  const diffTruncated = valueBag.diff_truncated === true
  const stats = diffText.length > 0 ? diffStats(diffText) : null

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
          {stats && stats.added + stats.removed > 0 && (
            <span className="tool__diff-stat" aria-label="变更行数">
              <span className="tool__diff-stat--add">+{stats.added}</span>
              <span className="tool__diff-stat--del">−{stats.removed}</span>
            </span>
          )}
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

      {item.images.length > 0 && (
        <div
          className={`tool__images${item.images.length === 1 ? ' tool__images--single' : ''}`}
          aria-label="工具附图"
        >
          {item.images.map((image, index) => (
            <ToolImageThumb
              key={`${image.path}-${index}`}
              image={image}
              onZoom={(next, src) => setZoom({ image: next, src })}
            />
          ))}
        </div>
      )}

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
          {diffText.length > 0 && (
            <div className="tool__section">
              <div className="tool__label">变更{diffTruncated ? '（已截断）' : ''}</div>
              <pre className="tool__diff" aria-label="文件变更 diff">
                {diffText.split('\n').map((line, index) => (
                  <span
                    key={index}
                    className={`tool__diff-line tool__diff-line--${diffLineKind(line)}`}
                  >
                    {line || ' '}
                  </span>
                ))}
              </pre>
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

      {zoom && (
        <ImageLightbox image={zoom.image} src={zoom.src} onClose={() => setZoom(null)} />
      )}
    </div>
  )
}
