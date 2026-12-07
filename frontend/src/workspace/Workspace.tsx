import { Fragment, useCallback, useEffect, useRef, useState } from 'react'
import type { CSSProperties } from 'react'

import { CodeView } from '../components/CodeView'
import { FileBadge } from '../components/FileBadge'
import { Icon } from '../components/Icon'
import { api } from '../lib/api'
import { langOf } from '../lib/lang'
import type { FilePreview, TreeEntry } from '../lib/types'

interface WorkspaceProps {
  initialFile: string | null
  /** 用户在这里换了文件时通知外层，让 URL 能记住位置。 */
  onOpenFile: (path: string) => void
}

const RECENT_KEY = 'ua.recentFiles'
/** 标签页上限：再多一行就放不下，也说明该关几个了。 */
const MAX_TABS = 12
/** 读过的文件缓存多少份。图片的 dataUrl 很占内存，所以有上限。 */
const MAX_CACHED = 40

/**
 * 工作区：只读的代码浏览器，布局与配色对齐 PyCharm。
 *
 * 目录是**按需加载**的：工作区根目录下有 frontend/node_modules 这类几万个文件的
 * 目录，一次性递归拉完整棵树会先卡住后端、再卡住浏览器。展开一层拉一层，
 * 拉过的结果缓存在内存里，来回折叠不再发请求。
 */
export function Workspace({ initialFile, onOpenFile }: WorkspaceProps) {
  const [dirs, setDirs] = useState<Record<string, TreeEntry[]>>({})
  const [expanded, setExpanded] = useState<Record<string, boolean>>({ '.': true })
  const [loading, setLoading] = useState<Record<string, boolean>>({})
  const [dirError, setDirError] = useState<Record<string, string>>({})

  /** 打开过的文件按打开顺序排在标签栏里，当前看的就是 selected。 */
  const [tabs, setTabs] = useState<string[]>(initialFile ? [initialFile] : [])
  const [selected, setSelected] = useState<string | null>(initialFile)
  const [file, setFile] = useState<FilePreview | null>(null)
  const [fileError, setFileError] = useState<string | null>(null)
  const [fileLoading, setFileLoading] = useState(false)
  const [recent, setRecent] = useState<string[]>(readRecent)
  const [copied, setCopied] = useState<'code' | 'path' | null>(null)
  // 状态栏里的 Ln：由 CodeView 点行号时回报。
  const [caret, setCaret] = useState(1)

  // 已加载/加载中的目录放 ref：它们只用来去重，不该触发重渲染。
  const loaded = useRef<Set<string>>(new Set())
  const inFlight = useRef<Set<string>>(new Set())
  // 快速连续点文件时，慢的那个请求不能覆盖后点的那个。
  const fileReq = useRef(0)
  const fileCache = useRef<Map<string, FilePreview>>(new Map())

  const ensureDir = useCallback(async (path: string) => {
    if (loaded.current.has(path) || inFlight.current.has(path)) return
    inFlight.current.add(path)
    setLoading((prev) => ({ ...prev, [path]: true }))
    try {
      const response = await api.tree(path)
      loaded.current.add(path)
      setDirs((prev) => ({ ...prev, [path]: response.entries }))
      setDirError((prev) => removeKey(prev, path))
    } catch (error) {
      setDirError((prev) => ({ ...prev, [path]: message(error) }))
    } finally {
      inFlight.current.delete(path)
      setLoading((prev) => removeKey(prev, path))
    }
  }, [])

  useEffect(() => {
    void ensureDir('.')
  }, [ensureDir])

  const remember = useCallback((path: string) => {
    setRecent((prev) => {
      const next = [path, ...prev.filter((item) => item !== path)].slice(0, 8)
      try {
        localStorage.setItem(RECENT_KEY, JSON.stringify(next))
      } catch {
        // 隐私模式下写不进去，最近文件只是便利功能，不需要报错。
      }
      return next
    })
  }, [])

  const openFile = useCallback(
    async (path: string, options: { force?: boolean } = {}) => {
      const token = ++fileReq.current
      setSelected(path)
      // 打开过就在标签栏留个位子；重复点同一个文件不新增标签。
      setTabs((prev) =>
        prev.includes(path) ? prev : [...prev, path].slice(-MAX_TABS),
      )
      setFileError(null)

      const cached = options.force ? undefined : fileCache.current.get(path)
      if (cached) {
        // 切回读过的标签：直接用缓存，不闪一次"正在读取"，也不重复打后端。
        setFile(cached)
        setFileLoading(false)
        remember(path)
        onOpenFile(path)
        return
      }

      setFile(null)
      setFileLoading(true)
      try {
        const data = await api.file(path)
        if (token !== fileReq.current) return
        fileCache.current.set(path, data)
        pruneCache(fileCache.current)
        setFile(data)
        remember(path)
        onOpenFile(path)
      } catch (error) {
        if (token === fileReq.current) setFileError(message(error))
      } finally {
        if (token === fileReq.current) setFileLoading(false)
      }
    },
    [onOpenFile, remember],
  )

  /** 展开某个目录的整条祖先链，用于从 URL / 最近文件定位。 */
  const revealDir = useCallback(
    async (dir: string) => {
      const chain = ancestorChain(dir)
      setExpanded((prev) => {
        const next = { ...prev }
        for (const item of chain) next[item] = true
        return next
      })
      await Promise.all(chain.slice(1).map((item) => ensureDir(item)))
    },
    [ensureDir],
  )

  const revealFile = useCallback(
    async (path: string) => {
      const parent = path.includes('/') ? path.slice(0, path.lastIndexOf('/')) : ''
      if (parent) await revealDir(parent)
      await openFile(path)
    },
    [openFile, revealDir],
  )

  // initialFile 只在挂载时用一次：切走再切回来会重新挂载，此时用外层的"最后打开的文件"
  // 恢复位置；但用户在本组件里点文件时外层也会更新它，不该反过来触发一次重复读取。
  const bootFile = useRef(initialFile)
  useEffect(() => {
    if (bootFile.current) void revealFile(bootFile.current)
    // 只在挂载时跑一次；revealFile / revealDir 都是稳定的 useCallback。
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [])

  // 已经停在工作区时，外层换目标文件（工具卡片的"打开"、地址栏里的 ?file）
  // 不能只是改个 prop 就完事——上面的 effect 已经跑过了，这里得跟上。
  const lastExternal = useRef(initialFile)
  useEffect(() => {
    if (!initialFile || initialFile === lastExternal.current) return
    lastExternal.current = initialFile
    // 自己点文件导致的回传：选中项已经是它了，不用再读一次。
    if (initialFile === selected) return
    void revealFile(initialFile)
  }, [initialFile, revealFile, selected])

  const toggleDir = useCallback(
    (path: string) => {
      const willOpen = !expanded[path]
      setExpanded((prev) => ({ ...prev, [path]: !prev[path] }))
      if (willOpen) void ensureDir(path)
    },
    [expanded, ensureDir],
  )

  const refreshTree = useCallback(() => {
    loaded.current.clear()
    inFlight.current.clear()
    fileCache.current.clear()
    setDirs({})
    setDirError({})
    setExpanded({ '.': true })
    void ensureDir('.')
  }, [ensureDir])

  /**
   * 关闭标签。
   *
   * 关掉的正好是当前文件时，要接着显示相邻的那个：关一个标签就整块变空白，
   * 是编辑器里最让人措手不及的反馈。关的是最后一个才回到空状态。
   */
  const closeTab = useCallback(
    (path: string) => {
      const index = tabs.indexOf(path)
      if (index < 0) return
      const next = tabs.filter((item) => item !== path)
      setTabs(next)
      if (path !== selected) return
      const fallback = next[Math.min(index, next.length - 1)]
      if (fallback) {
        void openFile(fallback)
        return
      }
      // 在途请求作废，否则它回来时会把已经关掉的文件又塞回编辑器。
      fileReq.current += 1
      setSelected(null)
      setFile(null)
      setFileError(null)
      setFileLoading(false)
    },
    [openFile, selected, tabs],
  )

  const copy = useCallback(
    async (kind: 'code' | 'path') => {
      const value =
        kind === 'code' ? (file?.kind === 'text' ? file.content : '') : (selected ?? '')
      if (!value) return
      try {
        await navigator.clipboard.writeText(value)
        setCopied(kind)
        window.setTimeout(() => setCopied(null), 1500)
      } catch {
        // 非 HTTPS / 无权限时静默失败。
      }
    },
    [file, selected],
  )

  const handleCaret = useCallback((line: number) => setCaret(line), [])

  // 换文件要回到左上角：滚动容器是外面这一层，CodeView 重挂载并不会带走它的偏移，
  // 否则点开一个新文件会先看到它第 400 行的样子。
  const bodyRef = useRef<HTMLDivElement>(null)
  useEffect(() => {
    if (!bodyRef.current) return
    bodyRef.current.scrollTop = 0
    bodyRef.current.scrollLeft = 0
  }, [selected])

  // 选中项可能在折叠区域里：展开后把它滚进视野，否则用户看不出点了哪儿。
  useEffect(() => {
    if (!selected) return
    const rows = document.querySelectorAll<HTMLElement>('.explorer__row')
    for (const row of rows) {
      if (row.dataset.path === selected) {
        row.scrollIntoView({ block: 'nearest' })
        break
      }
    }
  }, [selected, dirs])

  const lang = selected ? langOf(selected) : null

  const renderLevel = (path: string, depth: number) => {
    // 缩进用 CSS 变量传给行，而不是靠嵌套容器的宽度：
    // 容器缩进会让深层行的宽度一层层变窄，选中/悬停背景的右边缘就成了阶梯。
    const indent = { '--depth': depth } as CSSProperties
    const entries = dirs[path]
    if (!entries) {
      if (loading[path]) {
        return (
          <div className="explorer__hint" style={indent}>
            加载中…
          </div>
        )
      }
      if (dirError[path]) {
        return (
          <div className="explorer__hint explorer__hint--error" style={indent} title={dirError[path]}>
            读取失败
          </div>
        )
      }
      return null
    }
    if (entries.length === 0) {
      return (
        <div className="explorer__hint" style={indent}>
          空目录
        </div>
      )
    }

    return sortEntries(entries).map((entry) => {
      const isSelected = selected === entry.path
      // 展开态单独存一份：箭头要转、文件夹图标要变成"打开"，两处都读它。
      const isOpen = entry.isDir && Boolean(expanded[entry.path])
      return (
        <Fragment key={entry.path}>
          <button
            type="button"
            data-path={entry.path}
            className={`explorer__row${entry.isDir ? ' is-dir' : ''}${
              isSelected ? ' is-active' : ''
            }`}
            style={indent}
            onClick={() => (entry.isDir ? toggleDir(entry.path) : void openFile(entry.path))}
            title={entry.path}
          >
            {entry.isDir ? (
              <Icon
                name="chevronRight"
                size={12}
                className={`explorer__chev${isOpen ? ' is-open' : ''}`}
              />
            ) : (
              <span className="explorer__chev-spacer" />
            )}
            {entry.isDir ? (
              <Icon
                name={isOpen ? 'folderOpen' : 'folder'}
                size={15}
                className="explorer__icon"
              />
            ) : (
              <FileBadge name={entry.name} />
            )}
            <span className="explorer__label">{entry.name}</span>
          </button>
          {isOpen && renderLevel(entry.path, depth + 1)}
        </Fragment>
      )
    })
  }

  return (
    <div className="workspace">
      <aside className="explorer" aria-label="项目">
        <div className="explorer__head">
          <span className="explorer__title">项目</span>
          <button
            className="icon-btn"
            type="button"
            title="刷新目录"
            aria-label="刷新目录"
            onClick={refreshTree}
          >
            <Icon name="refresh" size={14} />
          </button>
          <button
            className="icon-btn"
            type="button"
            title="全部折叠"
            aria-label="全部折叠"
            onClick={() => setExpanded({ '.': true })}
          >
            <Icon name="collapse" size={14} />
          </button>
        </div>

        <div className="explorer__body" role="tree">
          {renderLevel('.', 0)}
        </div>

        <div className="explorer__foot">隐藏 node_modules / .git / .ua 等运行目录</div>
      </aside>

      <section className="viewer" aria-label="文件内容">
        {tabs.length > 0 && (
          <div className="tabs" role="tablist" aria-label="已打开的文件">
            {tabs.map((path) => {
              const isActive = path === selected
              return (
                <div key={path} className={`tabs__tab${isActive ? ' is-active' : ''}`}>
                  <button
                    className="tabs__pick"
                    type="button"
                    role="tab"
                    aria-selected={isActive}
                    title={path}
                    onClick={() => void openFile(path)}
                  >
                    <FileBadge name={path} />
                    <span className="tabs__name">{baseName(path)}</span>
                  </button>
                  <button
                    className="tabs__close"
                    type="button"
                    title="关闭"
                    aria-label={`关闭 ${baseName(path)}`}
                    onClick={() => closeTab(path)}
                  >
                    <Icon name="x" size={11} />
                  </button>
                </div>
              )
            })}
          </div>
        )}

        {selected ? (
          <header className="viewer__head">
            <nav className="crumbs" aria-label="文件路径">
              {selected.split('/').map((segment, index, list) => {
                const path = list.slice(0, index + 1).join('/')
                const isLast = index === list.length - 1
                return (
                  <Fragment key={path}>
                    {index > 0 && <span className="crumbs__sep">/</span>}
                    <button
                      className="crumbs__seg"
                      type="button"
                      title={path}
                      onClick={() => (isLast ? void openFile(path) : void revealDir(path))}
                    >
                      {segment}
                    </button>
                  </Fragment>
                )
              })}
            </nav>

            <span className="viewer__meta">{lang?.label}</span>

            <div className="viewer__actions">
              <button
                className="icon-btn"
                type="button"
                title="复制路径"
                aria-label="复制路径"
                onClick={() => void copy('path')}
              >
                <Icon name={copied === 'path' ? 'check' : 'copy'} size={14} />
              </button>
              <button
                className="icon-btn"
                type="button"
                title="复制代码"
                aria-label="复制代码"
                disabled={file?.kind !== 'text'}
                onClick={() => void copy('code')}
              >
                <Icon name={copied === 'code' ? 'check' : 'copy'} size={14} />
              </button>
              <button
                className="icon-btn"
                type="button"
                title="重新读取"
                aria-label="重新读取"
                onClick={() => void openFile(selected, { force: true })}
              >
                <Icon name="refresh" size={14} />
              </button>
            </div>
          </header>
        ) : null}

        <div className="viewer__body" ref={bodyRef}>
          {!selected ? (
            <EmptyState recent={recent} onOpen={openFile} />
          ) : fileLoading ? (
            <div className="viewer__status">
              <Icon name="loader" size={18} className="spin" />
              正在读取文件…
            </div>
          ) : fileError ? (
            <div className="viewer__status viewer__status--error">
              <Icon name="alert" size={18} />
              <div>
                <div>读取失败</div>
                <div className="small muted">{fileError}</div>
              </div>
            </div>
          ) : file ? (
            <FileBody path={selected} data={file} onCaret={handleCaret} />
          ) : null}
        </div>

        <div className="statusbar" aria-label="文件状态">
          {file?.kind === 'text' && selected ? (
            <span className="statusbar__item">
              {caret} : 1
            </span>
          ) : null}
          <span className="statusbar__item">{lang?.label ?? '—'}</span>
          {file?.kind === 'text' ? (
            <span className="statusbar__item">UTF-8</span>
          ) : null}
          <span className="statusbar__spacer" />
          {file ? (
            <span className="statusbar__item">{formatSize(file.size)}</span>
          ) : null}
          {file?.kind === 'text' ? (
            <span className="statusbar__item">{file.lines} 行</span>
          ) : null}
          <span className="statusbar__item">只读</span>
        </div>
      </section>
    </div>
  )
}

function FileBody({
  path,
  data,
  onCaret,
}: {
  path: string
  data: FilePreview
  onCaret: (line: number) => void
}) {
  if (data.kind === 'text') {
    return (
      <>
        {/* key 跟着路径走：换文件时整个代码视图重挂，当前行和滚动位置一起归零。 */}
        <CodeView key={path} content={data.content} lang={langOf(path)} onCaret={onCaret} />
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
      <div className="viewer__status">
        <Icon name="alert" size={18} />
        图片过大（{formatSize(data.size)}），不在页面内预览
      </div>
    )
  }
  return (
    <div className="viewer__status">
      <Icon name="file" size={18} />
      二进制文件（{formatSize(data.size)}），无法预览
    </div>
  )
}

function EmptyState({
  recent,
  onOpen,
}: {
  recent: string[]
  onOpen: (path: string) => void
}) {
  return (
    <div className="viewer__empty">
      <span className="viewer__empty-icon">
        <Icon name="file" size={22} />
      </span>
      <h2>选择一个文件</h2>
      <p>从左侧展开文件夹并点击文件名；这里只读，不会改动工作区。</p>

      {recent.length > 0 && (
        <div className="recent">
          <div className="recent__title">最近打开</div>
          {recent.map((path) => (
            <button
              key={path}
              className="recent__item"
              type="button"
              onClick={() => onOpen(path)}
            >
              <FileBadge name={path} />
              <span className="recent__path">{path}</span>
              <Icon name="chevronRight" size={13} />
            </button>
          ))}
        </div>
      )}
    </div>
  )
}

/**
 * 目录排在文件前面，再按名称自然序（`file2` 在 `file10` 之前）。
 *
 * 层级感一半来自缩进，一半来自顺序：目录和文件混着按字母排，展开一层就
 * 看不出"这些是同一个目录下的东西"，只像一列平铺的名字。
 * 后端只保证返回这一层的条目，顺序不作为契约，所以在这里定。
 */
function sortEntries(entries: TreeEntry[]): TreeEntry[] {
  return [...entries].sort((left, right) => {
    if (left.isDir !== right.isDir) return left.isDir ? -1 : 1
    return left.name.localeCompare(right.name, undefined, {
      numeric: true,
      sensitivity: 'base',
    })
  })
}

/** 目录的祖先链，根目录用 `.` 表示（后端约定的工作区根）。 */
function ancestorChain(path: string): string[] {
  const chain = ['.']
  let acc = ''
  for (const segment of path.split('/').filter(Boolean)) {
    acc = acc ? `${acc}/${segment}` : segment
    chain.push(acc)
  }
  return chain
}

/** 超量的缓存按插入顺序丢最早的几份，避免翻过一整个目录后把内存吃满。 */
function pruneCache(cache: Map<string, FilePreview>): void {
  while (cache.size > MAX_CACHED) {
    const oldest = cache.keys().next()
    if (oldest.done) return
    cache.delete(oldest.value)
  }
}

function baseName(path: string): string {
  return path.slice(path.lastIndexOf('/') + 1) || path
}

function formatSize(size: number | null): string {
  if (size === null || size === undefined) return '—'
  if (size < 1024) return `${size} B`
  if (size < 1024 * 1024) return `${(size / 1024).toFixed(1)} KB`
  return `${(size / (1024 * 1024)).toFixed(1)} MB`
}

function readRecent(): string[] {
  try {
    const raw = localStorage.getItem(RECENT_KEY)
    if (!raw) return []
    const parsed = JSON.parse(raw) as unknown
    if (!Array.isArray(parsed)) return []
    return parsed.filter((item): item is string => typeof item === 'string').slice(0, 8)
  } catch {
    return []
  }
}

function removeKey<T>(record: Record<string, T>, key: string): Record<string, T> {
  const next = { ...record }
  delete next[key]
  return next
}

function message(error: unknown): string {
  return error instanceof Error ? error.message : String(error)
}
