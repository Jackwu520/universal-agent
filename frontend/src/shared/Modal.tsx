import { useEffect, type ReactNode } from 'react'

export interface ModalProps {
  onClose: () => void
  label: string
  width?: number | string
  /** 追加到 `.dialog` 上的修饰 class，例如 `dialog--settings dialog--narrow`。 */
  className?: string
  /** 点击遮罩是否关闭，默认 true。 */
  backdropClosable?: boolean
  /** 是否响应 Esc 关闭，默认 true（调用方已有 Esc 处理时可传 false）。 */
  escapeClosable?: boolean
  /** escapeClosable 的别名，便于按需关闭内部 Esc 监听。 */
  closeOnEscape?: boolean
  children: ReactNode
}

/** 最小弹窗外壳：统一 `.backdrop` + `.dialog`、事件冒泡拦截与 aria，标题结构留给调用方。 */
export function Modal({
  onClose,
  label,
  width,
  className = '',
  backdropClosable = true,
  escapeClosable,
  closeOnEscape,
  children,
}: ModalProps) {
  const escape = escapeClosable ?? closeOnEscape ?? true
  useEffect(() => {
    if (!escape) return
    const onKey = (event: KeyboardEvent) => {
      if (event.key === 'Escape') onClose()
    }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [escape, onClose])

  return (
    <div
      className="backdrop"
      onClick={() => {
        if (backdropClosable) onClose()
      }}
    >
      <div
        className={`dialog${className ? ` ${className}` : ''}`}
        style={width === undefined ? undefined : { width }}
        role="dialog"
        aria-modal="true"
        aria-label={label}
        onClick={(event) => event.stopPropagation()}
      >
        {children}
      </div>
    </div>
  )
}
