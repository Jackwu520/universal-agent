import { useCallback, useEffect, useRef, useState } from 'react'

import { api } from '../../core/api/client'
import type { FilePreview, TreeEntry } from '../../core/contracts/types'
import { langOf } from '../../shared/lang'
import { CodeView } from './CodeView'
import { FileBadge } from './FileBadge'
import { Icon } from '../../shared/Icon'

interface FileDrawerProps {
  /** 当前预览的工作区相对路径；null 表示从「文件」入口打开，直接落在目录树里。 */
  path: string | null
  maximized: boolean
  onPick: (path: string) => void
  onMaximize: (next: boolean) => void
  onClose: () => void
}

/**
 * 文件抽屉：从右侧滑出的临时浮层，只读预览一个文件，或浏览整个工作区目录树。
 *
 * 方案 A「净台」：对话列永远占满宽度，文件不再是常驻的第三列，也不再把整页
 * 切成"代码工作区"。点工具卡上的文件路径就滑出来，看完关掉即走；想读整屏
 * 可以点「放大」铺满窗口。窄屏（≤720px）整个抽屉不出现——手机上只发指令、看结果。
 */
export function FileDrawer({ path, maximized, onPick, onMaximize, onClose }: FileDrawerProps) {
  const [mode, setMode] = useState<'preview' | 'browse'>(path ? 'preview' : 'browse')
  const [data, setData] = useState<FilePreview | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [loading, setLoading] = useState(false)
  const [rootName, setRootName] = useState<string | null>(null)
  // 读过的文件缓存：在「浏览」里点来点去不用每次重新拉。
  const cache = useRef<Map<string, FilePreview>>(new Map())
  // 快速连续点文件时，慢的请求不能盖掉后点的那个。
  const req = useRef(0)

  // 外部换文件（工具卡再点一个路径、或点「文件」清空路径）时跟着切换模式。
  useEffect(() => {
    setMode(path ? 'preview' : 'browse')
  }, [path])

  // 工作区根目录名：浏览模式的页眉显示它，比一条绝对路径好读。
  useEffect(() => {
    let cancelled = false
    api
      .workspaces()
      .then((view) => {
        if (cancelled) return
        const clean = view.current.replace(/[\\/]+$/, '')
        const cut = Math.max(clean.lastIndexOf('/'), clean.lastIndexOf('\\'))
        setRootName(clean.slice(cut + 1) || clean)
      })
      .catch(() => undefined)
    return () => {
      cancelled = true
    }
  }, [])

  useEffect(() => {
    if (mode !== 'preview' || !path) return
    const token = ++req.current
    setError(null)
    const cached = cache.current.get(path)
    if (cached) {
      setData(cached)
      setLoading(false)
      return
    }
    setData(null)
    setLoading(true)
    api
      .file(path)
      .then((preview) => {
        if (token !== req.current) return
        cache.current.set(path, preview)
        setData(preview)
      })
      .catch((exc: unknown) => {
        if (token === req.current) setError(exc instanceof Error ? exc.message : String(exc))
      })
      .finally(() => {
        if (token === req.current) setLoading(false)
      })
  }, [path, mode])

  // Esc：先退出全屏，再按一次关闭。
  useEffect(() => {
    const onKey = (event: KeyboardEvent) => {
      if (event.key !== 'Escape') return
      if (maximized) onMaximize(false)
      else onClose()
    }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [maximized, onMaximize, onClose])

  const pick = useCallback(
    (next: string) => {
      setMode('preview')
      onPick(next)
    },
    [onPick],
  )

  const browsing = mode === 'browse'
  const lang = path ? langOf(path) : null

  return (
    <>
      <div className="drawer-scrim" onClick={onClose} aria-hidden="true" />
      <aside
        className={`file-drawer${maximized ? ' is-max' : ''}`}
        role="dialog"
        aria-label={browsing ? '工作区文件' : '文件预览'}
        aria-modal="false"
      >
        <div className="file-drawer__head">
          {browsing ? (
            <>
              <Icon name="folderOpen" size={16} className="file-drawer__ficon" />
              <span className="file-drawer__path" title="工作区根目录">
                {rootName ?? '工作区'}
              </span>
              <span className="file-drawer__tag">文件</span>
            </>
          ) : (
            <>
              <FileBadge name={baseName(path ?? '')} />
              <span className="file-drawer__path" title={path ?? ''}>
                {path}
              </span>
            </>
          )}
          <span className="grow" />
          {path && (
            <button
              type="button"
              className="btn btn--ghost btn--tiny file-drawer__browse"
              onClick={() => setMode((prev) => (prev === 'browse' ? 'preview' : 'browse'))}
              title={browsing ? '回到文件预览' : '浏览工作区里的其他文件'}
              aria-pressed={browsing}
            >
              <Icon name={browsing ? 'file' : 'folder'} size={13} />
              <span>{browsing ? '预览' : '浏览'}</span>
            </button>
          )}
          <button
            type="button"
            className="icon-btn"
            onClick={() => onMaximize(!maximized)}
            title={maximized ? '还原' : '放大到全屏'}
            aria-label={maximized ? '还原文件抽屉' : '放大到全屏'}
          >
            <Icon name={maximized ? 'collapse' : 'expand'} size={15} />
          </button>
          <button
            type="button"
            className="icon-btn"
            onClick={onClose}
            title="关闭（Esc）"
            aria-label={browsing ? '关闭文件浏览' : '关闭文件预览'}
          >
            <Icon name="x" size={15} />
          </button>
        </div>

        <div className="file-drawer__body">
          {browsing ? (
            <div className="file-browse">
              <div className="file-browse__hint">点文件夹展开，点文件只读预览</div>
              <Dir path="." depth={0} onOpen={pick} activePath={path} defaultOpen />
            </div>
          ) : loading ? (
            <div className="file-drawer__state">
              <Icon name="loader" size={16} />
              正在读取…
            </div>
          ) : error ? (
            <div className="file-drawer__state file-drawer__state--bad" role="alert">
              <Icon name="alert" size={16} />
              {error}
            </div>
          ) : data ? (
            <FileBody path={path ?? ''} data={data} />
          ) : null}
        </div>

        <div className="file-drawer__foot">
          {browsing ? (
            <>
              <span>工作区</span>
              <span>{rootName ?? '—'}</span>
              <span className="grow" />
              <span>只读</span>
            </>
          ) : (
            <>
              <span>{data && data.kind === 'text' ? `${data.lines} 行` : kindLabel(data)}</span>
              <span>{lang?.label ?? '—'}</span>
              <span className="grow" />
              <span>{formatSize(data?.size ?? null)}</span>
              <span>只读</span>
            </>
          )}
        </div>
      </aside>
    </>
  )
}

function FileBody({ path, data }: { path: string; data: FilePreview }) {
  if (data.kind === 'text') {
    return (
      <>
        {/* key 跟着路径走：换文件时整个代码视图重挂，当前行与滚动位置一起归零。 */}
        <CodeView key={path} content={data.content} lang={langOf(path)} />
        {data.truncated && <div className="viewer__notice">文件较大，仅显示前 200 KB</div>}
      </>
    )
  }
  if (data.kind === 'image') {
    return (
      <div className="viewer__image">
        <img src={data.dataUrl} alt={path} />
      </div>
    )
  }
  if (data.kind === 'too-large') {
    return (
      <div className="file-drawer__state">
        <Icon name="alert" size={18} />
        图片过大（{formatSize(data.size)}），不在页面内预览
      </div>
    )
  }
  return (
    <div className="file-drawer__state">
      <Icon name="file" size={18} />
      二进制文件（{formatSize(data.size)}），无法预览
    </div>
  )
}

// ————————————————— 工作区目录树（按需展开） —————————————————

/** 目录是不是 activePath 的祖先（含自身）：是就默认展开，让当前文件在树里可见。 */
function isAncestor(dirPath: string, activePath: string | null): boolean {
  return activePath !== null && activePath.startsWith(`${dirPath}/`)
}

function Dir({
  path,
  depth,
  onOpen,
  activePath = null,
  defaultOpen = false,
}: {
  path: string
  depth: number
  onOpen: (path: string) => void
  activePath?: string | null
  defaultOpen?: boolean
}) {
  const [entries, setEntries] = useState<TreeEntry[] | null>(null)
  const [expanded, setExpanded] = useState(defaultOpen)
  const [failed, setFailed] = useState<string | null>(null)

  useEffect(() => {
    if (!expanded || entries !== null) return
    let cancelled = false
    api
      .tree(path)
      .then((response) => {
        if (!cancelled) setEntries(response.entries)
      })
      .catch((err: unknown) => {
        if (!cancelled) setFailed(err instanceof Error ? err.message : String(err))
      })
    return () => {
      cancelled = true
    }
  }, [expanded, entries, path])

  return (
    <div className="tree">
      {depth > 0 && (
        <button
          className={`tree__row tree__row--dir${expanded ? ' is-open' : ''}`}
          onClick={() => setExpanded((prev) => !prev)}
          type="button"
          aria-expanded={expanded}
          title={path}
        >
          <Icon
            name="chevronRight"
            size={12}
            className={`tree__chev${expanded ? ' is-open' : ''}`}
          />
          <Icon name={expanded ? 'folderOpen' : 'folder'} size={14} className="tree__icon" />
          <span className="tree__name">{path.split('/').pop()}</span>
        </button>
      )}

      {expanded && (
        <div className={depth > 0 ? 'tree__children' : 'tree__root'}>
          {failed && <div className="small cap__error tree__note">{failed}</div>}
          {entries === null && !failed && <div className="small faint tree__note">加载中…</div>}
          {entries?.length === 0 && <div className="small faint tree__note">空目录</div>}
          {entries?.map((entry) =>
            entry.isDir ? (
              <Dir
                key={entry.path}
                path={entry.path}
                depth={depth + 1}
                onOpen={onOpen}
                activePath={activePath}
                defaultOpen={isAncestor(entry.path, activePath)}
              />
            ) : (
              <button
                key={entry.path}
                className={`tree__row${entry.path === activePath ? ' is-on' : ''}`}
                onClick={() => onOpen(entry.path)}
                type="button"
                title={entry.path}
                aria-current={entry.path === activePath ? 'true' : undefined}
              >
                <span className="tree__chev-spacer" />
                <FileBadge name={entry.name} />
                <span className="tree__name">{entry.name}</span>
              </button>
            ),
          )}
        </div>
      )}
    </div>
  )
}

function kindLabel(data: FilePreview | null): string {
  if (!data) return ''
  if (data.kind === 'image') return '图片'
  if (data.kind === 'binary' || data.kind === 'too-large') return '二进制'
  return '文本'
}

function baseName(path: string): string {
  return path.slice(path.lastIndexOf('/') + 1) || path
}

function formatSize(size: number | null | undefined): string {
  if (size === null || size === undefined) return '—'
  if (size < 1024) return `${size} B`
  if (size < 1024 * 1024) return `${(size / 1024).toFixed(1)} KB`
  return `${(size / (1024 * 1024)).toFixed(1)} MB`
}
