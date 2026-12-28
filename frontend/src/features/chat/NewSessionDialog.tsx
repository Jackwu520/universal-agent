import { useState } from 'react'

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
 * 新建会话弹层：只建空白会话，不要求先选工作区。
 *
 * 项目/工作区是会话创建后在会话顶部随时挂载的（可切换、可创建独立 Git Worktree），
 * 这样开一个新会话不需要先想清楚要放到哪个项目里。
 */
export function NewSessionDialog({ onClose, onCreate }: NewSessionDialogProps) {
  const [title, setTitle] = useState('')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)

  useEscape(!busy, onClose)

  const submit = async () => {
    if (busy) return
    setBusy(true)
    setError(null)
    try {
      await onCreate({ title: title.trim() || '个人会话', personal: true })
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
        新会话默认不绑定项目。创建后可以随时在会话顶部选择电脑上的任意项目文件夹、
        切换工作区，或为这个会话创建独立 Git Worktree。
      </p>

      <label className="newsession__titlefield">
        <span>会话名称（可选）</span>
        <input
          type="text"
          value={title}
          maxLength={200}
          disabled={busy}
          placeholder="留空则命名为「个人会话」"
          onChange={(event) => setTitle(event.target.value)}
          onKeyDown={(event) => {
            if (event.key === 'Enter') void submit()
          }}
        />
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
        <button
          type="button"
          className="btn btn--primary"
          onClick={() => void submit()}
          disabled={busy}
        >
          {busy ? '创建中…' : '创建会话'}
        </button>
      </div>
    </Modal>
  )
}
