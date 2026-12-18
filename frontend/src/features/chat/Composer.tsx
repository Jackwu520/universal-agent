import { useCallback, useEffect, useRef, useState } from 'react'

import { AvatarStage, type AvatarMood } from '../../avatar/AvatarStage'
import { QuotaCard } from '../../avatar/QuotaCard'
import type { PermissionMode } from '../../core/contracts/types'
import type { AvatarId } from '../../core/state/theme'
import { Icon } from '../../shared/Icon'
import { PermissionPicker } from './PermissionPicker'

interface ComposerProps {
  streaming: boolean
  disabled: boolean
  permission: PermissionMode
  /** 角色此刻的姿势（由外层从运行状态派生）。 */
  fishMood: AvatarMood
  /** 当前角色 id 与开关：与主题皮肤解耦，可单独关闭。 */
  avatarId: AvatarId
  avatarEnabled: boolean
  /** 出错时点角色：顺手清掉错误条。 */
  onFishPoke?: () => void
  onPermissionChange: (mode: PermissionMode) => void
  onSend: (text: string) => void
  /** 运行中追加指令：走 `POST /sessions/{id}/steer`，下一个 step 边界进上下文。 */
  onSteer: (text: string) => void
  onStop: () => void
}

/**
 * 输入台。空闲时 Enter 发送 / Shift+Enter 换行；运行中不锁输入框——
 * 输入的文字变成「插话」发给后端，在下一个 step 边界进入上下文（TASK-06）。
 */
export function Composer({
  streaming,
  disabled,
  permission,
  fishMood,
  avatarId,
  avatarEnabled,
  onFishPoke,
  onPermissionChange,
  onSend,
  onSteer,
  onStop,
}: ComposerProps) {
  const [text, setText] = useState('')
  const [quotaOpen, setQuotaOpen] = useState(false)
  const ref = useRef<HTMLTextAreaElement>(null)
  const closeQuota = useCallback(() => setQuotaOpen(false), [])
  const toggleQuota = useCallback(() => setQuotaOpen((prev) => !prev), [])

  // 高度跟着内容长，但到上限就内部滚动，避免输入框把对话区顶没。
  useEffect(() => {
    const node = ref.current
    if (!node) return
    node.style.height = 'auto'
    node.style.height = `${Math.min(node.scrollHeight, 220)}px`
  }, [text])

  const submit = () => {
    const value = text.trim()
    if (!value || disabled) return
    if (streaming) {
      onSteer(value)
      setText('')
      return
    }
    onSend(value)
    setText('')
  }

  return (
    <div className={`composer${permission === 'allow' ? ' composer--loose' : ''}`}>
      <div className="composer__inner">
        <AvatarStage
          avatarId={avatarId}
          enabled={avatarEnabled}
          mood={fishMood}
          typing={text.length > 0}
          onPoke={onFishPoke}
          paused={quotaOpen}
          onQuota={toggleQuota}
        />
        <QuotaCard open={quotaOpen} onClose={closeQuota} />
        <div className="composer__box">
          <textarea
            ref={ref}
            className="composer__input"
            value={text}
            rows={1}
            aria-label="输入消息"
            placeholder={
              disabled
                ? '先选择一个会话'
                : streaming
                  ? '运行中：可以在这里追加指令，会在下一步生效（Enter 发送）'
                  : '输入消息，Enter 发送'
            }
            disabled={disabled}
            onChange={(event) => setText(event.target.value)}
            onKeyDown={(event) => {
              if (event.key === 'Enter' && !event.shiftKey && !event.nativeEvent.isComposing) {
                event.preventDefault()
                submit()
              }
            }}
          />
          {streaming ? (
            <div className="composer__running">
              {text.trim() ? (
                <button
                  className="composer__steer"
                  onClick={submit}
                  type="button"
                  aria-label="发送插话"
                  title="插话：下一个 step 边界进入上下文"
                >
                  <Icon name="arrowUp" size={14} />
                  插话
                </button>
              ) : null}
              <button className="composer__stop" onClick={onStop} type="button" aria-label="停止生成">
                <Icon name="stop" size={13} />
                停止
              </button>
            </div>
          ) : (
            <button
              className="composer__send"
              onClick={submit}
              disabled={!text.trim() || disabled}
              type="button"
              aria-label="发送"
              title="发送（Enter）"
            >
              <Icon name="arrowUp" size={18} />
            </button>
          )}
        </div>
        <div className="composer__footer">
          <PermissionPicker value={permission} onChange={onPermissionChange} />
          <button
            type="button"
            className={`composer__quota${quotaOpen ? ' is-on' : ''}`}
            onClick={toggleQuota}
            aria-expanded={quotaOpen}
            title="阿墨的账本：看看当前模型的额度与用量（双击阿墨也行）"
          >
            <Icon name="sparkles" size={12} />
            <span className="composer__quota-text">阿墨账本</span>
          </button>
          <span className="composer__meta">
            <span className="composer__kbd">
              <kbd>Enter</kbd> {streaming ? '插话' : '发送'} · <kbd>Shift</kbd> + <kbd>Enter</kbd> 换行
            </span>
            {text.length > 0 && <span className="composer__count">{text.length} 字</span>}
          </span>
        </div>
      </div>
    </div>
  )
}
