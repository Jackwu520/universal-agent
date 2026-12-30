import { useCallback, useEffect, useRef, useState } from 'react'

import { api } from '../../core/api/client'
import type { FilePreview, TreeEntry } from '../../core/contracts/types'
import { formatBytes } from '../../shared/format'
import { langOf } from '../../shared/lang'
import { TerminalDock } from './TerminalDock'
import { CodeView } from './CodeView'
import { FileBadge } from './FileBadge'
import { Icon } from '../../shared/Icon'
import { baseName } from '../../shared/path'
import { useEscape } from '../../shared/useDismiss'

interface FileDrawerProps {
  /** 当前预览的工作区相对路径；null 表示从「文件」入口打开，直接落在目录树里。 */
  path: string | null
  maximized: boolean
  onPick: (path: string) => void
  onMaximize: (next: boolean) => void
  onClose: () => void
  /**
   * 固定内嵌在对话页中间栏（代码工作区）：不再是从右侧滑出的浮层，
   * 不画遮罩、不响应 Esc 关闭、不提供放大/关闭按钮；宽度由外层分隔条拖拽。
   */
  inline?: boolean
  drafts?: Map<string, string>
  workspace?: string | null
  onTerminal?: () => void
  terminalOpen?: boolean
  onNewWorkspace?: () => void
  /** 只读浏览的目标工作区根；不传时跟随全局当前工作区。 */
  root?: string | null
}

/**
 * 文件/代码面板：只读预览一个文件，或浏览整个工作区目录树。
 *
 * 对话页里以 `inline` 固定在中间栏（代码工作区），右侧留给智能体，中间可拖拽
 * 调整两栏宽度；窄屏（≤1100px）中间代码区收起，只留智能体对话。
 * 非 inline 时仍是从右侧滑出的浮层（独立用法：可放大到全屏、Esc 关闭）。
 */
export function FileDrawer({
  path,
  maximized,
  onPick,
  onMaximize,
  onClose,
  inline = false,
  drafts, workspace, onTerminal, terminalOpen, onNewWorkspace,
  root = null,
}: FileDrawerProps) {
  const [tabs, setTabs] = useState<string[]>([])
  const [wide, setWide] = useState(false)
  const [tree, setTree] = useState(!path)
  const bodyRef = useRef<HTMLDivElement>(null)
  const [light, setLight] = useState(false)
  const [line, setLine] = useState(1)
  const [run, setRun] = useState(false)
  const [version, setVersion] = useState(0)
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
    if (inline && path) setTabs(prev => prev.includes(path) ? prev : [...prev,path])
    if (!path) setTree(true)
    setRun(false)
    setMode(path ? 'preview' : 'browse')
  }, [path, inline])

  // 切换目标工作区时清掉按相对路径缓存的预览，避免 A 的同名文件串到 B。
  useEffect(() => {
    cache.current.clear()
  }, [root])

  // 工作区根目录名：浏览模式的页眉显示它，比一条绝对路径好读。
  useEffect(() => {
    let cancelled = false
    if (root) {
      setRootName(baseName(root) || root)
      return
    }
    api
      .workspaces()
      .then((view) => {
        if (cancelled) return
        setRootName(baseName(view.current))
      })
      .catch(() => undefined)
    return () => {
      cancelled = true
    }
  }, [root])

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
      .file(path, ...rootArg)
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
  }, [path, mode, root])

  // Esc：先退出全屏，再按一次关闭。内嵌的代码工作区常驻，不参与 Esc 关闭。
  const onEscape = useCallback(() => {
    if (maximized) onMaximize(false)
    else onClose()
  }, [maximized, onMaximize, onClose])
  useEscape(!inline, onEscape)

  const pick = useCallback(
    (next: string) => {
      if (bodyRef.current && bodyRef.current.clientWidth <= 460) setTree(false)
      setMode('preview')
      onPick(next)
    },
    [onPick],
  )

  const browsing = mode === 'browse'
  const lang = path ? langOf(path) : null
  const rootArg = root ? ([root] as const) : ([] as const)

  const pane = (
    <>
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
              <FileBadge name={previewBaseName(path ?? '')} />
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
          {inline && (
            <button
              type="button"
              className="icon-btn"
              onClick={onClose}
              title="关闭代码工作区（关闭后可右键左侧工作区 › 查看文件再打开）"
              aria-label="关闭代码工作区"
            >
              <Icon name="x" size={15} />
            </button>
          )}
          {!inline && (
            <>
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
            </>
          )}
        </div>

        <div className="file-drawer__body">
          {browsing ? (
            <div className="file-browse">
              <div className="file-browse__hint">点文件夹展开，点文件只读预览</div>
              <Dir path="." depth={0} onOpen={pick} activePath={path} defaultOpen root={root} />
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
              <span>{formatBytes(data?.size ?? null, { empty: '—' })}</span>
              <span>只读</span>
            </>
          )}
        </div>
    </>
  )

  if (inline) {
    const key = (name: string) => JSON.stringify([root || workspace, name])
    const selected = path && !browsing && data && cache.current.get(path) === data ? data : null
    const editable = selected?.kind === 'text' && !selected.truncated && path && (root || workspace) && drafts
    const buffer = selected?.kind === 'text' && path ? drafts?.get(key(path)) ?? selected.content : ''
    const dirty = path && drafts?.has(key(path))
    const save = () => {
      if (!path || !editable) return
      const url = URL.createObjectURL(new Blob([buffer], {type:'text/plain;charset=utf-8'}))
      const a = document.createElement('a')
      a.href = url
      a.download = baseName(path)
      a.click()
      window.setTimeout(()=>URL.revokeObjectURL(url),3000)
    }
    const executable = path && /\.(py|js|mjs|cjs)$/i.test(path)
    const safePath = path && /^[\p{L}\p{N}_. /-]+$/u.test(path) &&
      !path.split('/').some(part=>!part || part==='..' || part==='.')
    // The user may have changed directory since the terminal connected.
    const directory = (root || workspace || '').replaceAll('\\', '/').replace(/\/$/, '')
    const safeDirectory = /^(?:[A-Za-z]:)?\/[\p{L}\p{N}_. /-]+$/u.test(directory)
    const command = editable && !dirty && safePath && safeDirectory && executable && (!root || root === workspace)
      ? (path.toLowerCase().endsWith('.py') ? 'python' : 'node') + ' "' + directory + '/' + path + '"' : undefined
    const showRun = () => {
      setRun(true)
      if (!terminalOpen) onTerminal?.()
    }
    const closeTab = (name:string) => {
      const rest = tabs.filter(t=>t!==name)
      setTabs(rest)
      if (path === name) onPick(rest.at(-1) ?? '.')
    }
    return (
      <section
        className={'file-drawer file-drawer--inline ide' + (wide?' ide-wide':'') + (light?' ide-light':'')}
        data-version={version}
        onKeyDown={event=>{
          if ((event.target as HTMLElement).closest('.termdock__body')) return
          if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === 's' && editable) {
            event.preventDefault()
            save()
          }
          if (event.shiftKey && event.key==='F10' && editable && executable) {
            event.preventDefault()
            showRun()
          }
        }}
        role="region"
        aria-label="代码工作区"
        aria-busy={loading || undefined}
      >
        <div className="ide-top">
          <button title="切换项目树" onClick={()=>setTree(!tree)}><Icon name="menu"/></button>
          <b>{rootName ?? '项目'}</b>
          <span className="ide-fill" />
          <button onClick={save} disabled={!editable} title="导出当前编辑副本 (Ctrl+S)">另存为</button>
          <button className="ide-play" disabled={!executable || !editable} onClick={showRun}
            title="在终端手动运行磁盘文件 (Shift+F10)">▷ 运行</button>
          <button title="切换编辑器主题" onClick={()=>setLight(!light)}><Icon name={light?'moon':'sun'}/></button>
          <button title={wide?'还原':'全屏编辑'} onClick={()=>setWide(!wide)}><Icon name={wide?'collapse':'expand'}/></button>
          <button aria-label="关闭代码工作区" title="返回工作台" onClick={onClose}><Icon name="x"/></button>
        </div>
        <div className="ide-main" ref={bodyRef}>
          <div className="ide-rail">
            <button title="项目" aria-pressed={tree} onClick={()=>setTree(!tree)}><Icon name="folderOpen" size={19}/></button>
            <button title="新建工作区" onClick={()=>{setWide(false);onNewWorkspace?.()}}><Icon name="plus" size={19}/></button>
            <div className="ide-fill"/>
            <button title="终端" aria-pressed={terminalOpen} onClick={onTerminal}><Icon name="terminal" size={19}/></button>
          </div>
          {tree && <div className="ide-project">
            <strong>项目　⌄</strong>
            <Dir path="." depth={0} onOpen={pick} activePath={path} defaultOpen root={root}/>
          </div>}
          <div className="ide-center">
            <div className="ide-tabs">{tabs.map(t=><div className={t===path?'current':''} key={t}>
              <button title={t} onClick={()=>pick(t)}><FileBadge name={t}/>{baseName(t)}{drafts?.has(key(t))?' ●':''}</button>
              <button title="关闭标签，保留草稿" aria-label={'关闭 '+t} onClick={()=>closeTab(t)}><Icon name="x" size={13}/></button>
            </div>)}</div>
            {!path ? <div className="ide-hint"><Icon name="terminal" size={38}/><strong>选择项目文件</strong>从项目树打开文件，编辑副本或启动终端。<button onClick={()=>setTree(true)}>查看项目</button></div>
            : error ? <div className="ide-hint" role="alert">{error}</div>
            : !selected ? <div className="ide-hint">正在打开…</div>
            : editable && lang ? <CodeView key={path} content={buffer} lang={lang} onCaret={setLine}
              onEdit={value=>{
                if (value===selected.content) drafts.delete(key(path))
                else drafts.set(key(path),value)
                setVersion(v=>v+1)
              }}/> : <div className="file-drawer__body"><FileBody path={path} data={selected}/></div>}
          </div>
        </div>
        {run && path && terminalOpen && <div className="ide-run">
          <b>运行 · {baseName(path)}</b>　{dirty?'草稿尚未写回，另存后请在终端运行保存的文件。':root && root !== workspace?'终端从默认工作区启动，请核对项目路径后手动运行。':command?'确认当前目录后填入命令，按回车执行。':'请核对终端目录和文件路径，手动执行。'}
          {command && <code>{command}</code>}
          <button title="收起运行提示" onClick={()=>setRun(false)}><Icon name="x"/></button>
        </div>}
        {terminalOpen && onTerminal && <TerminalDock command={run ? command : undefined} open onToggle={onTerminal} workspace={workspace ?? null}/>}
        <div className="ide-foot"><span>{path ?? rootName}</span><span className="ide-fill"/>
          {editable ? <>{dirty?'草稿 · 未写回':'编辑副本'}　第 {line} 行　 UTF-8　{lang?.label}</> : '只读'}
        </div>
      </section>
    )
  }

  return (
    <>
      <div className="drawer-scrim" onClick={onClose} aria-hidden="true" />
      <aside
        className={`file-drawer${maximized ? ' is-max' : ''}`}
        role="dialog"
        aria-label={browsing ? '工作区文件' : '文件预览'}
        aria-modal="false"
      >
        {pane}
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
        图片过大（{formatBytes(data.size, { empty: '—' })}），不在页面内预览
      </div>
    )
  }
  return (
    <div className="file-drawer__state">
      <Icon name="file" size={18} />
      二进制文件（{formatBytes(data.size, { empty: '—' })}），无法预览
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
  root = null,
}: {
  path: string
  depth: number
  onOpen: (path: string) => void
  activePath?: string | null
  defaultOpen?: boolean
  root?: string | null
}) {
  const [entries, setEntries] = useState<TreeEntry[] | null>(null)
  const [expanded, setExpanded] = useState(defaultOpen)
  const [failed, setFailed] = useState<string | null>(null)

  const rootArg = root ? ([root] as const) : ([] as const)

  useEffect(() => {
    if (!expanded || entries !== null) return
    let cancelled = false
    api
      .tree(path, ...rootArg)
      .then((response) => {
        if (!cancelled) setEntries(response.entries)
      })
      .catch((err: unknown) => {
        if (!cancelled) setFailed(err instanceof Error ? err.message : String(err))
      })
    return () => {
      cancelled = true
    }
  }, [expanded, entries, path, root])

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
                root={root}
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

/**
 * 预览标题旁的文件徽标名：保留旧规则（只按 `/` 切、不剥尾斜杠、不拆反斜杠）。
 * 与 `shared/path` 的 `baseName` 在 `/`、`a/b/`、含反斜杠的输入上结果不同
 * （如 `/` 旧为 `/`、新为 `''`；`a/b/` 旧为 `a/b/`、新为 `b`），为保持零行为变化暂不合并。
 */
function previewBaseName(path: string): string {
  return path.slice(path.lastIndexOf('/') + 1) || path
}

