import { useCallback, useEffect, useRef, useState } from 'react'
import { createPortal } from 'react-dom'

import { api } from '../../core/api/client'
import type { WorkspaceOption } from '../../core/contracts/types'
import { Icon } from '../../shared/Icon'
import { Modal } from '../../shared/Modal'
import { useClickOutside, useEscape } from '../../shared/useDismiss'

export interface SessionWorkspaceInput {
  path: string | null
  worktree?: boolean
  detach?: boolean
}

interface SessionWorkspaceDialogProps {
  starting?: boolean
  creatingInitially?: boolean
  currentPath: string | null
  onClose: () => void
  onApply: (input: SessionWorkspaceInput) => Promise<void>
}

/**
 * 会话内挂载/切换工作区：会话创建后随时把当前会话放到任意本机项目，
 * 也可为这个会话单独创建 Git Worktree，或取消挂载回到个人会话。
 */
export function SessionWorkspaceDialog({
  starting = false,
  creatingInitially = false,
  currentPath,
  onClose,
  onApply,
}: SessionWorkspaceDialogProps) {
  const [options, setOptions] = useState<WorkspaceOption[] | null>(null)
  const [listError, setListError] = useState<string | null>(null)
  const [loadingOptions, setLoadingOptions] = useState(true)
  const [listRequest, setListRequest] = useState(0)
  const [hiddenOptions, setHiddenOptions] = useState<WorkspaceOption[]>([])
  const [selected, setSelected] = useState<string | null>(currentPath)
  const [worktree, setWorktree] = useState(false)
  const [busy, setBusy] = useState(false)
  const [hiding, setHiding] = useState(false)
  const [picking, setPicking] = useState(false)
  const [creating, setCreating] = useState(creatingInitially)
  const [creatingBusy, setCreatingBusy] = useState(false)
  const [newName, setNewName] = useState('')
  const [parentPath, setParentPath] = useState<string | null>(null)
  const [manualPath, setManualPath] = useState('')
  const [adding, setAdding] = useState(false)
  const [restoring, setRestoring] = useState(false)
  const [error, setError] = useState<string | null>(null)
  // 候选目录行右键菜单：confirming=true 时按钮变朱砂色并要求二次确认。
  const [rowMenu, setRowMenu] = useState<{
    x: number
    y: number
    option: WorkspaceOption
    confirming: boolean
  } | null>(null)
  const menuRef = useRef<HTMLDivElement | null>(null)
  const closeMenu = useCallback(() => setRowMenu(null), [])

  useEffect(() => {
    let cancelled = false
    setLoadingOptions(true)
    api
      .workspaces()
      .then((view) => {
        if (cancelled) return
        setListError(null)
        setOptions(
          view.options.filter((item) => item.exists || item.path === currentPath),
        )
        setHiddenOptions(view.hidden ?? [])
      })
      .catch((err: unknown) => {
        // A failed read is not an empty registry. Preserve the last known list.
        if (!cancelled) setListError(err instanceof Error ? err.message : String(err))
      })
      .finally(() => {
        if (!cancelled) setLoadingOptions(false)
      })
    return () => {
      cancelled = true
    }
  }, [currentPath, listRequest])

  useClickOutside(menuRef, Boolean(rowMenu), closeMenu, {
    target: 'window',
    event: 'pointerdown',
    capture: true,
  })
  useEscape(Boolean(rowMenu), closeMenu)
  useEffect(() => {
    if (!rowMenu) return
    window.addEventListener('blur', closeMenu)
    window.addEventListener('resize', closeMenu)
    window.addEventListener('scroll', closeMenu, true)
    return () => {
      window.removeEventListener('blur', closeMenu)
      window.removeEventListener('resize', closeMenu)
      window.removeEventListener('scroll', closeMenu, true)
    }
  }, [rowMenu, closeMenu])

  useEscape(
    !busy && !picking && !creatingBusy && !rowMenu,
    !creating ? onClose : () => setCreating(false),
  )

  const openRowMenu = (event: React.MouseEvent, option: WorkspaceOption) => {
    event.preventDefault()
    event.stopPropagation()
    if (busy || picking || creatingBusy || adding || restoring) return
    const x = Math.min(event.clientX, Math.max(8, window.innerWidth - 236))
    const y = Math.min(event.clientY, Math.max(8, window.innerHeight - 128))
    setRowMenu({ x, y, option, confirming: false })
  }

  const hideOption = async (option: WorkspaceOption) => {
    if (busy || option.current || option.path === currentPath) return
    closeMenu()
    setBusy(true)
    setHiding(true)
    setError(null)
    try {
      const view = await api.hideWorkspace(option.path)
      setOptions(
        (view?.options ?? (options ?? []).filter((item) => item.path !== option.path)).filter(
          (item) => item.exists || item.path === currentPath,
        ),
      )
      setHiddenOptions(view?.hidden ?? [])
      setSelected((prev) => (prev === option.path ? null : prev))
      setWorktree(false)
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err))
    } finally {
      setBusy(false)
      setHiding(false)
    }
  }

  const restoreHidden = async () => {
    if (busy || restoring) return
    setRestoring(true)
    setError(null)
    try {
      const view = await api.restoreWorkspace()
      setOptions(
        (view?.options ?? []).filter((item) => item.exists || item.path === currentPath),
      )
      setHiddenOptions(view?.hidden ?? [])
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err))
    } finally {
      setRestoring(false)
    }
  }

  const pickParent = async () => {
    if (busy || picking || creatingBusy) return
    setPicking(true)
    setError(null)
    try {
      const { path } = await api.pickWorkspaceFolder(parentPath || null)
      if (path) setParentPath(path)
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err))
    } finally {
      setPicking(false)
    }
  }

  const createFolder = async () => {
    if (busy || creatingBusy) return
    const name = newName.trim()
    if (!name) {
      setError('请输入新工作区名称')
      return
    }
    setCreatingBusy(true)
    setError(null)
    try {
      const parent = parentPath?.trim() ? parentPath.trim() : null
      const option = await api.createWorkspace(name, parent)
      setOptions((prev) => [...(prev ?? []).filter((item) => item.path !== option.path), option])
      setSelected(option.path)
      setWorktree(false)
      setCreating(false)
      setNewName('')
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err))
    } finally {
      setCreatingBusy(false)
    }
  }

  const pickFolder = async () => {
    if (busy || picking) return
    setPicking(true)
    setError(null)
    try {
      const { path } = await api.pickWorkspaceFolder(selected ?? currentPath ?? null)
      if (!path) return
      const option = await api.addWorkspace(path)
      setOptions((prev) => [...(prev ?? []).filter((item) => item.path !== option.path), option])
      setSelected(option.path)
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err))
    } finally {
      setPicking(false)
    }
  }

  const addManualPath = async () => {
    if (busy || picking || adding || creatingBusy) return
    const raw = manualPath.trim().replace(/^"(.*)"$/, '$1')
    if (!raw) {
      setError('请输入文件夹的完整路径，例如 D:\\projects\\my-app')
      return
    }
    setAdding(true)
    setError(null)
    try {
      const option = await api.addWorkspace(raw)
      setOptions((prev) => [...(prev ?? []).filter((item) => item.path !== option.path), option])
      setSelected(option.path)
      setWorktree(false)
      setManualPath('')
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err))
    } finally {
      setAdding(false)
    }
  }

  const apply = async (input: SessionWorkspaceInput) => {
    if (busy) return
    setBusy(true)
    setError(null)
    try {
      await onApply(input)
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err))
      setBusy(false)
    }
  }

  return (
    <Modal
      onClose={() => { if (!busy) onClose() }}
      label="选择会话工作区"
      className="newsession__box"
      backdropClosable={!busy}
      escapeClosable={false}
    >
      <div className="newsession__head">
        <h2 className="newsession__title">{creatingInitially ? '新建工作区' : '选择会话工作区'}</h2>
        <button
          type="button"
          className="icon-btn"
          onClick={onClose}
          disabled={busy}
          aria-label="关闭工作区选择"
          title="关闭（Esc）"
        >
          <Icon name="x" size={15} />
        </button>
      </div>
      <p className="newsession__hint">
        把这个会话放到任意项目目录：文件工具、Shell 与项目规范都在该目录工作；
        也可以随时换到别的项目或取消挂载。
      </p>

      <div className="newsession__list" role="radiogroup" aria-label="工作区">
        {loadingOptions && <p className="railfoot" role="status">正在读取工作区列表…</p>}
        {options?.map((item) => (
          <div
            key={item.path}
            className="newsession__optrow"
            onContextMenu={(event) => openRowMenu(event, item)}
          >
            <button
              type="button"
              role="radio"
              aria-checked={selected === item.path}
              className={`newsession__opt${selected === item.path ? ' is-on' : ''}`}
              disabled={busy || !item.exists}
              onClick={() => {
                setSelected(item.path)
                setWorktree(false)
              }}
            >
              <span className="newsession__radio" aria-hidden="true" />
              <span className="newsession__text">
                <span className="newsession__name">
                  {item.name}
                  {item.path === currentPath && <span className="newsession__tag">当前</span>}
                  {!item.exists && <span className="newsession__tag">目录不存在</span>}
                </span>
                <span className="newsession__path" title={item.path}>
                  {item.path}
                </span>
              </span>
            </button>
            <button
              type="button"
              className="newsession__optmore"
              aria-label={`更多操作 ${item.name}`}
              title="更多操作（移除登记 / 复制路径）"
              disabled={busy}
              onClick={(event) => openRowMenu(event, item)}
            >
              ⋮
            </button>
          </div>
        ))}
        {!loadingOptions && !listError && options !== null && options.length === 0 && (
          <p className="railfoot">还没有登记的工作区，可以从电脑直接选一个项目目录。</p>
        )}
      </div>

      {listError && (
        <div>
          <p className="newsession__error" role="alert">
            工作区列表读取失败：{listError}。可重试，或手动输入路径；已加载的列表将保留。
          </p>
          <button
            type="button"
            className="btn"
            onClick={() => setListRequest((value) => value + 1)}
            disabled={loadingOptions || busy || picking || creatingBusy}
          >
            {loadingOptions ? '正在重试读取工作区' : '重试读取工作区'}
          </button>
        </div>
      )}

      <div className="newsession__pick">
        <button
          type="button"
          className="btn"
          onClick={() => void pickFolder()}
          disabled={busy || picking || creatingBusy}
        >
          <Icon name="folderOpen" size={14} />
          {picking ? '等待选择…' : '从电脑选择项目文件夹…'}
        </button>
        <button
          type="button"
          className="btn"
          onClick={() => {
            setCreating((prev) => !prev)
            setError(null)
          }}
          disabled={busy || picking || creatingBusy}
        >
          <Icon name="plus" size={14} />
          {creating ? '收起新建' : '新建工作区…'}
        </button>
        <span className="newsession__pickhint">选中的目录会记住，下次可直接选用</span>
      </div>

      <div className="newsession__manual">
        <input
          type="text"
          value={manualPath}
          maxLength={1000}
          placeholder="也可以直接粘贴路径，例如 D:\\projects\\my-app"
          aria-label="手动输入工作区路径"
          spellCheck={false}
          onChange={(event) => setManualPath(event.target.value)}
          onKeyDown={(event) => {
            if (event.key === 'Enter') {
              event.preventDefault()
              void addManualPath()
            }
          }}
        />
        <button
          type="button"
          className="btn"
          onClick={() => void addManualPath()}
          disabled={busy || picking || adding || creatingBusy || !manualPath.trim()}
        >
          {adding ? '添加中…' : '添加路径'}
        </button>
      </div>

      {creating && (
        <div className="newsession__create">
          <label className="newsession__titlefield">
            新工作区名称
            <input
              type="text"
              value={newName}
              maxLength={80}
              placeholder="例如：my-project"
              autoFocus
              onChange={(event) => setNewName(event.target.value)}
              onKeyDown={(event) => {
                if (event.key === 'Enter') void createFolder()
              }}
            />
          </label>
          <div className="newsession__createpos">
            <span title={parentPath ?? undefined}>
              创建位置：{parentPath ?? '用户主目录（默认）'}
            </span>
            <button
              type="button"
              className="btn"
              onClick={() => void pickParent()}
              disabled={busy || picking || creatingBusy}
            >
              {picking ? '等待选择…' : '选择位置…'}
            </button>
          </div>
          <div className="newsession__createfoot">
            <button
              type="button"
              className="btn btn--primary"
              onClick={() => void createFolder()}
              disabled={busy || creatingBusy || !newName.trim()}
            >
              {creatingBusy ? '创建中…' : '创建并选用'}
            </button>
          </div>
        </div>
      )}

      {!starting && <label className={`newsession__worktree${selected ? '' : ' is-disabled'}`}>
        <input
          type="checkbox"
          checked={worktree}
          disabled={busy || !selected}
          onChange={(event) => setWorktree(event.target.checked)}
        />
        <span>
          <strong>为此会话创建独立 Git Worktree</strong>
          <small>
            {selected
              ? '从该 Git 仓库 HEAD 拉独立分支与工作树，该会话的改动与其他会话互不干扰'
              : '请先选择一个项目工作区（或从电脑选择项目文件夹）'}
          </small>
        </span>
      </label>}

      {error && (
        <p className="newsession__error" role="alert">
          {error}
        </p>
      )}

      <div className="newsession__foot">
        {currentPath && (
          <button
            type="button"
            className="btn btn--danger"
            onClick={() => void apply({ path: null, detach: true })}
            disabled={busy}
          >
            取消挂载
          </button>
        )}
        {hiddenOptions.length > 0 && (
          <button
            type="button"
            className="btn"
            onClick={() => void restoreHidden()}
            disabled={busy || restoring}
          >
            {restoring ? '恢复中…' : `恢复已隐藏 ${hiddenOptions.length} 项`}
          </button>
        )}
        <span className="chathead__spacer" />
        <button type="button" className="btn" onClick={onClose} disabled={busy}>
          取消
        </button>
        <button
          type="button"
          className="btn btn--primary"
          disabled={busy || !selected || (!worktree && selected === currentPath)}
          onClick={() => void apply({ path: selected, worktree })}
        >
          {hiding ? '隐藏中…' : busy ? '切换中…' : starting ? '在此新建任务' : '挂载到会话'}
        </button>
      </div>

      {rowMenu &&
        createPortal(
          <div
            ref={menuRef}
            className="ctxmenu wsctx"
            role="menu"
            aria-label={`${rowMenu.option.name} 工作区操作`}
            style={{ left: rowMenu.x, top: rowMenu.y }}
            onContextMenu={(event) => event.preventDefault()}
          >
            <button
              type="button"
              className={`ctxmenu__item wsctx__hide${rowMenu.confirming ? ' is-confirm' : ''}`}
              role="menuitem"
              autoFocus
              disabled={busy || rowMenu.option.current || rowMenu.option.path === currentPath}
              onClick={() => {
                if (!rowMenu.confirming) {
                  setRowMenu({ ...rowMenu, confirming: true })
                  return
                }
                void hideOption(rowMenu.option)
              }}
            >
              <Icon name="trash" size={14} />
              <span>{rowMenu.confirming ? '确认从列表隐藏？' : '移除登记（不删磁盘）'}</span>
            </button>
            <button
              type="button"
              className="ctxmenu__item"
              role="menuitem"
              onClick={() => {
                void navigator.clipboard?.writeText(rowMenu.option.path).catch(() => undefined)
                closeMenu()
              }}
            >
              <Icon name="copy" size={14} />
              <span>复制路径</span>
            </button>
            <p className="wsctx__note">
              {rowMenu.option.current || rowMenu.option.path === currentPath
                ? '当前执行根不可隐藏，请先切换或取消挂载。'
                : '只从列表隐藏，不删磁盘文件、不改配置、不影响已有会话'}
            </p>
          </div>,
          document.body,
        )}
    </Modal>
  )
}
