import { useEffect } from 'react'

import type { View } from '../../app/urlState'
import { Icon, type IconName } from '../../shared/Icon'

/** 左侧九项导航：与「对话首页 + 各领域页面」一一对应。 */
interface NavItem {
  /** 点击后去哪；「对话」由外层决定是回当前会话还是首页。 */
  target: View
  label: string
  icon: IconName
  /** 哪些视图算这一项选中（「对话」在首页与对话页都高亮）。 */
  active: View[]
}

const ITEMS: NavItem[] = [
  { target: 'chat', label: '对话', icon: 'message', active: ['home', 'chat'] },
  { target: 'tasks', label: '任务中心', icon: 'list', active: ['tasks'] },
  { target: 'proactive', label: '主动服务', icon: 'bell', active: ['proactive'] },
  { target: 'memory', label: '记忆中心', icon: 'brain', active: ['memory'] },
  { target: 'capability', label: '能力中心', icon: 'grid', active: ['capability'] },
  { target: 'device', label: '设备中心', icon: 'home', active: ['device'] },
  { target: 'voice', label: '语音交互', icon: 'mic', active: ['voice'] },
  { target: 'observability', label: '运行观测', icon: 'activity', active: ['observability'] },
  { target: 'settings', label: '系统设置', icon: 'settings', active: ['settings'] },
]

interface AppNavProps {
  view: View
  /** 装了家居/设备世界才出现「设备中心」；已经停在该页时也保留，避免入口消失。 */
  worldEnabled: boolean | null
  /** 窄屏抽屉是否展开（桌面端常驻）。 */
  open: boolean
  onClose: () => void
  /** 点击导航项：外层按当前是否有会话决定「对话」去哪。 */
  onNavigate: (target: View) => void
  /** 当前会话是否在跑（挂到「对话」项上做转圈）。 */
  running: boolean
  /** 待审批数量（挂到「对话」项上做红点）。 */
  pendingApprovals: number
}

export function AppNav({
  view,
  worldEnabled,
  open,
  onClose,
  onNavigate,
  running,
  pendingApprovals,
}: AppNavProps) {
  const items = ITEMS.filter(
    (item) => item.target !== 'device' || worldEnabled === true || view === 'device',
  )

  // 窄屏抽屉打开时锁住滚动（和旧侧栏一致的行为）。
  useEffect(() => {
    if (!open) return
    const onKey = (event: KeyboardEvent) => {
      if (event.key === 'Escape') onClose()
    }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [open, onClose])

  return (
    <aside className={`navrail${open ? ' is-open' : ''}`} aria-label="主导航栏">
      <div className="navrail__head">
        <span className="navrail__eyebrow">导航</span>
        <button
          type="button"
          className="icon-btn navrail__close"
          onClick={onClose}
          aria-label="收起导航"
          title="收起导航"
        >
          <Icon name="x" size={15} />
        </button>
      </div>
      <nav className="navrail__list" aria-label="主导航">
        {items.map((item) => {
          const isActive = item.active.includes(view)
          const isChat = item.target === 'chat'
          return (
            <button
              key={item.target}
              type="button"
              className={`navrail__item${isActive ? ' is-on' : ''}`}
              aria-current={isActive ? 'page' : undefined}
              onClick={() => onNavigate(item.target)}
            >
              <Icon name={item.icon} size={16} className="navrail__icon" />
              <span className="navrail__label">{item.label}</span>
              {isChat && pendingApprovals > 0 && (
                <span
                  className="navrail__dot"
                  role="status"
                  aria-label={`${pendingApprovals} 个待审批`}
                  title={`${pendingApprovals} 个待审批`}
                />
              )}
              {isChat && running && (
                <span className="session-spin navrail__spin" role="status" aria-label="对话运行中" />
              )}
            </button>
          )
        })}
      </nav>
    </aside>
  )
}
