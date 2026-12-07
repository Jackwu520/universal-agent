import { useEffect, useState } from 'react'

import { api } from '../lib/api'
import { requestOpenFile } from '../lib/bus'
import type { SkillInfo, ToolInfo, TreeEntry } from '../lib/types'
import { FileBadge } from './FileBadge'
import { Icon } from './Icon'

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
  // 点文件不再在侧栏里挤一个小预览，而是把内容投到正面的工作区：
  // 侧栏只有 300 多像素宽，代码在那里永远是折行的，读不了；
  // PyCharm 的项目视图也是"点一下，编辑器打开"，不在这里就地展开。
  return (
    <div>
      <div className="panel__hint">点击文件会在工作区打开（只读）</div>
      <Dir path="." depth={0} onOpen={requestOpenFile} defaultOpen />
    </div>
  )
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
          <Icon
            name="chevronRight"
            size={11}
            className={`tree__chev${expanded ? ' is-open' : ''}`}
          />
          <Icon name={expanded ? 'folderOpen' : 'folder'} size={14} className="tree__icon" />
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

