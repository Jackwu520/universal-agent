import { Icon, type IconName } from './Icon'

export interface TabItem<T extends string = string> {
  key: T
  label: string
  icon?: IconName
}

export interface TabBarProps<T extends string = string> {
  items: readonly TabItem<T>[]
  value: T
  onChange: (next: T) => void
  label: string
}

/** `role="tab"` + `tasks__chip` 标签条；只有一个标签时不渲染。 */
export function TabBar<T extends string = string>({
  items,
  value,
  onChange,
  label,
}: TabBarProps<T>) {
  if (items.length <= 1) return null
  return (
    <div className="ops__tabs" role="tablist" aria-label={label}>
      {items.map((item) => (
        <button
          key={item.key}
          type="button"
          role="tab"
          aria-selected={value === item.key}
          className={`tasks__chip${value === item.key ? ' is-on' : ''}`}
          onClick={() => onChange(item.key)}
        >
          {item.icon ? <Icon name={item.icon} size={13} /> : null}
          {item.label}
        </button>
      ))}
    </div>
  )
}
