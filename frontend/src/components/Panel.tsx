import { useCallback, useEffect, useState } from 'react'

import { api } from '../lib/api'
import type { FilePreview, SkillInfo, ToolInfo, TreeEntry } from '../lib/types'

type Tab = 'files' | 'tools' | 'skills'

export function Panel({ onClose }: { onClose: () => void }) {
  const [tab, setTab] = useState<Tab>('files')

  return (
    <aside className="panel">
      <div className="panel__tabs">
        <button
          className={`tab${tab === 'files' ? ' active' : ''}`}
          onClick={() => setTab('files')}
          type="button"
        >
          文件
        </button>
        <button
          className={`tab${tab === 'tools' ? ' active' : ''}`}
          onClick={() => setTab('tools')}
          type="button"
        >
          工具
        </button>
        <button
          className={`tab${tab === 'skills' ? ' active' : ''}`}
          onClick={() => setTab('skills')}
          type="button"
        >
          技能
        </button>
        <span className="grow" />
        <button className="icon-btn" onClick={onClose} title="收起面板" type="button">
          ✕
        </button>
      </div>

      <div className="panel__body">
        {tab === 'files' && <FileBrowser />}
        {tab === 'tools' && <ToolList />}
        {tab === 'skills' && <SkillList />}
      </div>
    </aside>
  )
}

// ————————————————— 文件 —————————————————

function FileBrowser() {
  const [preview, setPreview] = useState<{ path: string; data: FilePreview } | null>(null)
  const [error, setError] = useState<string | null>(null)

  const open = useCallback(async (path: string) => {
    setError(null)
    try {
      const data = await api.file(path)
      setPreview({ path, data })
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err))
    }
  }, [])

  return (
    <div>
      <Dir path="." depth={0} onOpen={open} defaultOpen />
      {error && <div className="err" style={{ margin: '8px 0' }}>{error}</div>}
      {preview && (
        <div className="preview">
          <div className="preview__head">
            <span className="mono grow" style={{ overflow: 'hidden', textOverflow: 'ellipsis' }}>
              {preview.path}
            </span>
            <span className="faint">{formatSize(preview.data.size)}</span>
            <button className="icon-btn" onClick={() => setPreview(null)} type="button">
              ✕
            </button>
          </div>
          <PreviewBody data={preview.data} />
        </div>
      )}
    </div>
  )
}

function PreviewBody({ data }: { data: FilePreview }) {
  if (data.kind === 'text') {
    return (
      <div className="preview__body">
        <pre className="tool__code" style={{ border: 'none', borderRadius: 0, maxHeight: 'none' }}>
          {data.content}
        </pre>
        {data.truncated && (
          <div className="small faint" style={{ padding: '6px 10px' }}>
            内容过大，仅显示前 200 KB
          </div>
        )}
      </div>
    )
  }
  if (data.kind === 'image') {
    return (
      <div className="preview__body">
        <img src={data.dataUrl} alt="预览" />
      </div>
    )
  }
  if (data.kind === 'too-large') {
    return <div className="small faint">图片过大（{formatSize(data.size)}），不在面板内预览</div>
  }
  return <div className="small faint">二进制文件（{formatSize(data.size)}）</div>
}

function Dir({
  path,
  depth,
  onOpen,
  defaultOpen = false,
}: {
  path: string
  depth: number
  onOpen: (path: string) => void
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
        <button className="tree__row" onClick={() => setExpanded((prev) => !prev)} type="button">
          <span style={{ width: 10 }}>{expanded ? '▾' : '▸'}</span>
          <span>📁</span>
          <span className="tree__name">{path.split('/').pop()}</span>
        </button>
      )}

      {expanded && (
        <div className={depth > 0 ? 'tree__children' : undefined}>
          {failed && <div className="small" style={{ color: 'var(--danger)' }}>{failed}</div>}
          {entries === null && !failed && <div className="small faint">加载中…</div>}
          {entries?.length === 0 && <div className="small faint">空目录</div>}
          {entries?.map((entry) =>
            entry.isDir ? (
              <Dir key={entry.path} path={entry.path} depth={depth + 1} onOpen={onOpen} />
            ) : (
              <button
                key={entry.path}
                className="tree__row"
                onClick={() => onOpen(entry.path)}
                type="button"
                title={entry.path}
              >
                <span style={{ width: 10 }} />
                <span>📄</span>
                <span className="tree__name">{entry.name}</span>
              </button>
            ),
          )}
        </div>
      )}
    </div>
  )
}

// ————————————————— 工具 —————————————————

function ToolList() {
  const [tools, setTools] = useState<ToolInfo[] | null>(null)
  const [error, setError] = useState<string | null>(null)

  useEffect(() => {
    api
      .tools()
      .then(setTools)
      .catch((err: unknown) => setError(err instanceof Error ? err.message : String(err)))
  }, [])

  if (error) return <div className="small" style={{ color: 'var(--danger)' }}>{error}</div>
  if (!tools) return <div className="small faint">加载中…</div>

  return (
    <div>
      {tools.map((tool) => (
        <div className="card" key={tool.name}>
          <div className="card__title">
            <span className="mono">{tool.name}</span>
            <span className={`badge badge--${tool.danger}`}>{tool.danger}</span>
          </div>
          <div className="card__desc">{tool.description}</div>
          {tool.source && tool.source !== 'builtin' && (
            <div className="card__tags">
              <span className="tag">{tool.source}</span>
            </div>
          )}
        </div>
      ))}
    </div>
  )
}

// ————————————————— 技能 —————————————————

function SkillList() {
  const [skills, setSkills] = useState<SkillInfo[] | null>(null)
  const [error, setError] = useState<string | null>(null)

  useEffect(() => {
    api
      .skills()
      .then(setSkills)
      .catch((err: unknown) => setError(err instanceof Error ? err.message : String(err)))
  }, [])

  if (error) return <div className="small" style={{ color: 'var(--danger)' }}>{error}</div>
  if (!skills) return <div className="small faint">加载中…</div>
  if (skills.length === 0) {
    return (
      <div className="small faint">
        还没有技能。在 <span className="mono">.ua/skills/&lt;name&gt;/SKILL.md</span> 放一份说明，
        它会按 <span className="mono">when</span> 关键词自动激活。
      </div>
    )
  }

  return (
    <div>
      {skills.map((skill) => (
        <div className="card" key={skill.name}>
          <div className="card__title">
            <span className="status-dot status-dot--ok" />
            <span>{skill.name}</span>
          </div>
          <div className="card__desc">{skill.description}</div>
          <div className="card__tags">
            {skill.when.map((keyword) => (
              <span className="tag" key={keyword}>
                {keyword}
              </span>
            ))}
            {skill.tools.map((tool) => (
              <span className="tag" key={tool} style={{ opacity: 0.7 }}>
                🔧 {tool}
              </span>
            ))}
          </div>
        </div>
      ))}
    </div>
  )
}

function formatSize(size: number | null | undefined): string {
  if (size === null || size === undefined) return ''
  if (size < 1024) return `${size} B`
  if (size < 1024 * 1024) return `${(size / 1024).toFixed(1)} KB`
  return `${(size / (1024 * 1024)).toFixed(1)} MB`
}
