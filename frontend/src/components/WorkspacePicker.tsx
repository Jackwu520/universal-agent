import { useEffect, useRef, useState } from 'react'

import { api } from '../lib/api'
import type { WorkspacesView } from '../lib/types'

/**
 * 工作区选择器。只列白名单里的目录——后端会再校验一次，前端不自己拼路径。
 *
 * 切换成功后调用 `onSwitched`：外层负责刷新文件树、关掉旧工作区打开的文件标签。
 * 这里不直接改全局状态，是因为"工作区变了"影响多个视图，归 App 统一协调更清楚。
 */
export function WorkspacePicker({ onSwitched }: { onSwitched: (path: string) => void }) {
  const [view, setView] = useState<WorkspacesView | null>(null)
  const [open, setOpen] = useState(false)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const rootRef = useRef<HTMLDivElement>(null)

  const load = () => {
    api
      .workspaces()
      .then(setView)
      .catch((err: unknown) => setError(err instanceof Error ? err.message : String(err)))
  }

  useEffect(load, [])

  // 点菜单外面收起。不这么做的话下拉会一直挡着文件树。
  useEffect(() => {
    if (!open) return
    const onDocClick = (event: MouseEvent) => {
      if (!rootRef.current?.contains(event.target as Node)) setOpen(false)
    }
    document.addEventListener('mousedown', onDocClick)
    return () => document.removeEventListener('mousedown', onDocClick)
  }, [open])

  const current = view?.options.find((item) => item.current)
  const label = current?.name ?? '工作区'

  const choose = async (path: string) => {
    if (path === current?.path) {
      setOpen(false)
      return
    }
    setBusy(true)
    setError(null)
    try {
      const result = await api.switchWorkspace(path)
      setOpen(false)
      load()
      onSwitched(result.path)
    } catch (err: unknown) {
      setError(err instanceof Error ? err.message : String(err))
    } finally {
      setBusy(false)
    }
  }

  return (
    <div className="ws-picker" ref={rootRef}>
      <button
        className="ws-picker__button"
        onClick={() => setOpen((prev) => !prev)}
        disabled={busy}
        title={view?.current ?? '切换工作区'}
        aria-label="切换工作区"
        aria-expanded={open}
        type="button"
      >
        <span className="ws-picker__label">{label}</span>
        <span className="ws-picker__chev" aria-hidden="true">
          ▾
        </span>
      </button>

      {open && (
        <div className="ws-picker__menu" role="menu">
          <div className="ws-picker__heading">切换工作区</div>
          {view?.options.map((item) => (
            <button
              className={`ws-picker__item${item.current ? ' is-current' : ''}`}
              key={item.path}
              onClick={() => void choose(item.path)}
              disabled={!item.exists || busy}
              role="menuitem"
              type="button"
            >
              <span className="ws-picker__item-name">{item.name}</span>
              <span className="ws-picker__item-path">{item.path}</span>
              {!item.exists && <span className="ws-picker__badge">不可用</span>}
              {item.current && <span className="ws-picker__badge is-on">当前</span>}
            </button>
          ))}
          {view?.options.length === 0 && <div className="ws-picker__empty">没有可用工作区</div>}
          {error && <div className="ws-picker__error">{error}</div>}
          <div className="ws-picker__hint">在 .env 的 UA_WORKSPACES 里添加目录</div>
        </div>
      )}
    </div>
  )
}
