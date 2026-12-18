import { useCallback, useEffect, useRef, useState } from 'react'

import { api, errorText } from '../../core/api/client'
import type { WorkspacesView } from '../../core/contracts/types'
import { Icon } from '../../shared/Icon'

interface WorkspaceSwitcherProps {
  /** 工作区切换成功后通知外层（文件树缓存失效、当前工作区名刷新）。 */
  onSwitched?: () => void
}

/** 左侧导航里的工作区切换（TASK-05）：真实调用 `/workspaces` 与 `/workspace/switch`。 */
export function WorkspaceSwitcher({ onSwitched }: WorkspaceSwitcherProps) {
  const [view, setView] = useState<WorkspacesView | null>(null)
  const [open, setOpen] = useState(false)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const rootRef = useRef<HTMLDivElement>(null)

  const load = useCallback(async () => {
    try {
      setView(await api.workspaces())
      setError(null)
    } catch (err) {
      setError(errorText(err))
    }
  }, [])

  useEffect(() => {
    void load()
  }, [load])

  useEffect(() => {
    if (!open) return
    const onDocClick = (event: MouseEvent) => {
      if (rootRef.current && !rootRef.current.contains(event.target as Node)) setOpen(false)
    }
    const onKey = (event: KeyboardEvent) => {
      if (event.key === 'Escape') setOpen(false)
    }
    document.addEventListener('mousedown', onDocClick)
    document.addEventListener('keydown', onKey)
    return () => {
      document.removeEventListener('mousedown', onDocClick)
      document.removeEventListener('keydown', onKey)
    }
  }, [open])

  const current = view?.options.find((item) => item.current) ?? null
  const label = current?.name ?? (view ? basename(view.current) : '工作区')

  const choose = async (path: string) => {
    setBusy(true)
    setError(null)
    try {
      await api.switchWorkspace(path)
      await load()
      setOpen(false)
      onSwitched?.()
    } catch (err) {
      setError(errorText(err))
    } finally {
      setBusy(false)
    }
  }

  return (
    <div className="ws" ref={rootRef}>
      <button
        type="button"
        className="ws__btn"
        onClick={() => {
          setOpen((prev) => !prev)
          if (!open) void load()
        }}
        aria-expanded={open}
        aria-haspopup="listbox"
        title={view?.current ?? '切换工作区'}
      >
        <Icon name="folderOpen" size={14} />
        <span className="ws__name">{label}</span>
        <Icon name="chevronDown" size={12} />
      </button>
      {open && (
        <div className="ws__menu" role="listbox" aria-label="工作区">
          <div className="ws__menuhead">切换工作区</div>
          {!view && <div className="ws__hint">正在读取…</div>}
          {view?.options.map((option) => (
            <button
              key={option.path}
              type="button"
              role="option"
              aria-selected={option.current}
              disabled={busy || option.current || !option.exists}
              className={`ws__opt${option.current ? ' is-on' : ''}`}
              onClick={() => void choose(option.path)}
              title={option.path}
            >
              <span className="ws__optname">{option.name}</span>
              {option.current ? (
                <span className="ws__optmeta">当前</span>
              ) : !option.exists ? (
                <span className="ws__optmeta">路径不存在</span>
              ) : (
                <span className="ws__optmeta">{option.path}</span>
              )}
            </button>
          ))}
          {error && <div className="ws__err">{error}</div>}
          <div className="ws__hint">切换后新会话落在新工作区；已有会话保持不变。</div>
        </div>
      )}
    </div>
  )
}

function basename(path: string): string {
  const parts = path.replace(/[\\/]+$/, '').split(/[\\/]/)
  return parts[parts.length - 1] || path
}
