import type { ReactNode } from 'react'

export interface SwitchRowProps {
  checked: boolean
  title: ReactNode
  hint?: ReactNode
  onChange: () => void
  className?: string
}

/** `role="switch"` 开关行：语音自动播报、角色显示与界面动效共用同一结构。 */
export function SwitchRow({ checked, title, hint, onChange, className = '' }: SwitchRowProps) {
  return (
    <button
      type="button"
      role="switch"
      aria-checked={checked}
      className={`switchrow${checked ? ' is-on' : ''}${className ? ` ${className}` : ''}`}
      onClick={onChange}
    >
      <span className="switchrow__text">
        <b>{title}</b>
        {hint ? <span className="small faint">{hint}</span> : null}
      </span>
      <span className="switchrow__track" aria-hidden="true">
        <span className="switchrow__thumb" />
      </span>
    </button>
  )
}
