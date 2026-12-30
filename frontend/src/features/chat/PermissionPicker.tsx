import type { PermissionMode } from '../../core/contracts/types'

interface Option {
  value: PermissionMode
  label: string
  /** 选中后一直显示在右边的一句话：说清"它会不问自答地做什么"。 */
  hint: string
  /** 悬浮说明：补上适用场景，避免用户靠猜。 */
  detail: string
}

// 三档是一条谱：从"只让我看"到"别来烦我"。每档都按同一个句式回答
// "哪些操作不经过你"——不然三个按钮看起来一样安全。
const OPTIONS: Option[] = [
  {
    value: 'readonly',
    label: '只读',
    hint: '写文件与跑命令一律拒绝',
    detail: '只能读文件、搜代码。适合看懂一个陌生仓库，或让它在别人的代码上做分析。',
  },
  {
    value: 'ask',
    label: '询问',
    hint: '读直接放行，写与执行先问你',
    detail: '读操作直接执行；写文件、跑命令弹审批，逐次确认。适合在不熟悉的环境里做事。',
  },
  {
    value: 'allow',
    label: '全自动',
    hint: '写与执行都不再询问',
    detail: '默认档。工具不经确认直接执行；带强制确认标记的操作仍需你逐次确认。',
  },
]

interface PermissionPickerProps {
  compact?: boolean
  value: PermissionMode
  disabled?: boolean
  onChange: (mode: PermissionMode) => void
}

export function PermissionPicker({ value, disabled, onChange, compact }: PermissionPickerProps) {
  const active = OPTIONS.find((option) => option.value === value) ?? OPTIONS[1]

  if (compact) {
    return (
      <label className={`slim-permission is-${active.value}`} title={active.detail}>
        <select aria-label="操作权限" value={value} disabled={disabled}
          onChange={e => onChange(e.target.value as PermissionMode)}>
          {OPTIONS.map(option => (
            <option key={option.value} value={option.value} title={option.detail}>{option.label}</option>
          ))}
        </select>
        {active.value === 'allow' && <small>{active.hint}</small>}
      </label>
    )
  }

  const step = (delta: number) => {
    const index = OPTIONS.findIndex((option) => option.value === value)
    const next = OPTIONS[(index + delta + OPTIONS.length) % OPTIONS.length]
    onChange(next.value)
  }

  return (
    <div className="perm">
      <div
        className="perm__group"
        role="radiogroup"
        aria-label="权限档位"
        onKeyDown={(event) => {
          // 单选组的方向键是标准行为，缺了它键盘用户只能 Tab 三次。
          if (event.key === 'ArrowRight' || event.key === 'ArrowDown') {
            event.preventDefault()
            step(1)
          } else if (event.key === 'ArrowLeft' || event.key === 'ArrowUp') {
            event.preventDefault()
            step(-1)
          }
        }}
      >
        {OPTIONS.map((option) => (
          <button
            key={option.value}
            type="button"
            role="radio"
            aria-checked={option.value === value}
            tabIndex={option.value === value ? 0 : -1}
            title={option.detail}
            disabled={disabled}
            className={`perm__opt perm__opt--${option.value}${
              option.value === value ? ' is-active' : ''
            }`}
            onClick={() => onChange(option.value)}
          >
            <span className="perm__dot" />
            {option.label}
          </button>
        ))}
      </div>
      <span className={`perm__hint perm__hint--${active.value}`} title={active.detail}>
        {active.hint}
      </span>
    </div>
  )
}
