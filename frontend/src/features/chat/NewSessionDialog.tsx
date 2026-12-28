import { useEffect, useState } from 'react'

import { api } from '../../core/api/client'
import type { WorkspaceOption } from '../../core/contracts/types'
import { Icon } from '../../shared/Icon'
import { Modal } from '../../shared/Modal'
import { useEscape } from '../../shared/useDismiss'

export interface NewSessionInput {
  title: string
  personal: boolean
  workspaceRoot?: string
  worktree?: boolean
}

interface NewSessionDialogProps {
  onClose: () => void
  /** 创建成功后由调用方关闭弹层；失败时抛错，这里显示原因。 */
  onCreate: (input: NewSessionInput) => Promise<void>
}

/**
 * 新建会话弹层：显式选「个人会话」或某个项目工作区。
 *
 * 为什么不用 `window.prompt`：原生输入框不能列出工作区、无法校验，也不好看；
 * 个人会话不加载项目 AGENTS.md，项目会话必须绑定后端白名单里真实存在的工作区。
 */
export function NewSessionDialog({ onClose, onCreate }: NewSessionDialogProps) {
  const [options, setOptions] = useState<WorkspaceOption[] | null>(null)
  const [selected, setSelected] = useState<string>('personal')
  const [busy, setBusy] = useState(false)
  const [picking, setPicking] = useState(false)
  const [worktree, setWorktree] = useState(false)
  const [error, setError] = useState<string | null>(null)

  useEffect(() => {
    let cancelled = false
    api
      .workspaces()
      .then((view) => {
        if (cancelled) return
        setOptions(view.options.filter((item) => item.exists))
      })
      .catch(() => {
        if (!cancelled) setOptions([])
      })
    return () => {
      cancelled = true
    }
  }, [])

  useEscape(!busy && !picking, onClose)

  /** 调起本机原生目录选择框，把选中的项目目录登记进工作区候选并选中。 */
  const pickFolder = async () => {
    if (busy || picking) return
    setPicking(true)
    setError(null)
    try {
      const { path } = await api.pickWorkspaceFolder()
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

  const submit = async () => {
    if (busy) return
    let input: NewSessionInput
    if (selected === 'personal') {
      input = { title: '个人会话', personal: true }
    } else {
      const picked = options?.find((item) => item.path === selected)
      if (!picked) {
        setError('请选择一个有效的工作区')
        return
      }
      input = {
        title: `项目会话 · ${picked.name}`,
        personal: false,
        workspaceRoot: picked.path,
        ...(worktree ? { worktree: true } : {}),
      }
    }
    setBusy(true)
    setError(null)
    try {
      await onCreate(input)
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err))
      setBusy(false)
    }
  }

  return (
    <Modal
      onClose={onClose}
      label="新建会话"
      className="newsession__box"
      backdropClosable={!busy}
      escapeClosable={false}
    >
        <div className="newsession__head">
          <h2 className="newsession__title">新建会话</h2>
          <button
            type="button"
            className="icon-btn"
            onClick={onClose}
            aria-label="关闭新建会话"
            title="关闭（Esc）"
          >
            <Icon name="x" size={15} />
          </button>
        </div>
        <p className="newsession__hint">
          个人会话不加载项目规范；项目会话会绑定到所选工作区，文件与 Shell 都在该目录里工作。
          可以从电脑直接选择任意项目文件夹。
        </p>

        <div className="newsession__list" role="radiogroup" aria-label="会话类型">
          <button
            type="button"
            role="radio"
            aria-checked={selected === 'personal'}
            className={`newsession__opt${selected === 'personal' ? ' is-on' : ''}`}
            onClick={() => {
              setSelected('personal')
              setWorktree(false)
            }}
          >
            <span className="newsession__radio" aria-hidden="true" />
            <span className="newsession__text">
              <span className="newsession__name">
                个人会话 <span className="newsession__tag">不绑定项目</span>
              </span>
              <span className="newsession__path">日常问答与个人事务，不读取项目 AGENTS.md</span>
            </span>
          </button>

          {options === null && <p className="railfoot">正在读取工作区列表…</p>}
          {options?.map((item) => (
            <button
              key={item.path}
              type="button"
              role="radio"
              aria-checked={selected === item.path}
              className={`newsession__opt${selected === item.path ? ' is-on' : ''}`}
              onClick={() => setSelected(item.path)}
            >
              <span className="newsession__radio" aria-hidden="true" />
              <span className="newsession__text">
                <span className="newsession__name">
                  {item.name}
                  {item.current && <span className="newsession__tag">当前工作区</span>}
                </span>
                <span className="newsession__path" title={item.path}>
                  {item.path}
                </span>
              </span>
            </button>
          ))}
          {options !== null && options.length === 0 && (
            <p className="railfoot">还没有工作区，可以从电脑选择一个项目目录。</p>
          )}
        </div>

        <div className="newsession__pick">
          <button
            type="button"
            className="btn"
            onClick={() => void pickFolder()}
            disabled={busy || picking}
          >
            <Icon name="folderOpen" size={14} />
            {picking ? '等待选择…' : '从电脑选择项目文件夹…'}
          </button>
          <span className="newsession__pickhint">选中的目录会记住，下次可直接选用</span>
        </div>

        <label
          className={`newsession__worktree${selected === 'personal' ? ' is-disabled' : ''}`}
        >
          <input
            type="checkbox"
            checked={worktree}
            disabled={busy || selected === 'personal'}
            onChange={(event) => setWorktree(event.target.checked)}
          />
          <span>
            <strong>为此会话创建独立 Git Worktree</strong>
            <small>
              {selected === 'personal'
                ? '请先在上方选择一个项目工作区（或点「从电脑选择项目文件夹…」），即可为会话拉独立分支'
                : '从项目仓库 HEAD 拉独立分支与工作树，该会话的改动与其他会话互不干扰'}
            </small>
          </span>
        </label>

        {error && (
          <p className="newsession__error" role="alert">
            {error}
          </p>
        )}

        <div className="newsession__foot">
          <button type="button" className="btn" onClick={onClose} disabled={busy}>
            取消
          </button>
          <button type="button" className="btn btn--primary" onClick={() => void submit()} disabled={busy}>
            {busy ? '创建中…' : '创建会话'}
          </button>
        </div>
    </Modal>
  )
}
