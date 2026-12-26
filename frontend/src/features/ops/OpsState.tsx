import type { ReactNode } from 'react'

import { Icon, type IconName } from '../../shared/Icon'

/** 操作台各面板共用的报错条：点击即关闭，样式与原有 `.err` 完全一致。 */
export function OpsError({ error, onDismiss }: { error: string | null; onDismiss: () => void }) {
  if (!error) return null
  return (
    <div className="err" role="alert" onClick={onDismiss}>
      {error}
    </div>
  )
}

/** 操作台各面板共用的成功提示条：点击即关闭，样式与原有 `tasks__banner--ok` 一致。 */
export function OpsNotice({ notice, onDismiss }: { notice: string | null; onDismiss: () => void }) {
  if (!notice) return null
  return (
    <div className="tasks__banner tasks__banner--ok" role="status" onClick={onDismiss}>
      {notice}
    </div>
  )
}

/** 操作台各面板共用的空态 / 加载中文案。 */
export function OpsEmpty({ children }: { children: ReactNode }) {
  return <p className="ops__empty">{children}</p>
}

/** 列表卡片里重复出现的小号操作按钮（默认 ghost，可切 primary / danger）。 */
export function OpsActionButton({
  children,
  onClick,
  disabled = false,
  variant = 'ghost',
  icon,
}: {
  children: ReactNode
  onClick: () => void
  disabled?: boolean
  variant?: 'ghost' | 'primary' | 'danger'
  icon?: IconName
}) {
  return (
    <button
      type="button"
      className={`btn btn--${variant} btn--tiny`}
      onClick={onClick}
      disabled={disabled}
    >
      {icon ? <Icon name={icon} size={12} /> : null}
      {children}
    </button>
  )
}
