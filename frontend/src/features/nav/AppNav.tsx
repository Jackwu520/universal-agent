import type { View } from '../../app/urlState'
import { Icon, type IconName } from '../../shared/Icon'
import { useEscape } from '../../shared/useDismiss'

/** 左轨导航项：3 个工作台 + 2 个工具位（原 4 个领域中心已并入系统设置分区）。 */
interface NavItem {
  target: View
  label: string
  icon: IconName
}

/** 顶部工作台：每天用的三个。 */
const WORK_ITEMS: NavItem[] = [
  { target: 'chat', label: '对话', icon: 'message' },
  { target: 'tasks', label: '任务', icon: 'list' },
  { target: 'proactive', label: '主动服务', icon: 'bell' },
]

/** 底部工具位：排查与配置。 */
const TOOL_ITEMS: NavItem[] = [
  { target: 'observability', label: '运行观测', icon: 'activity' },
  { target: 'settings', label: '设置', icon: 'settings' },
]

interface AppNavProps {
  view: View
  /** 对话页将工作入口与工具入口嵌入会话栏。 */
  section?: 'work' | 'tools'
  /** 窄屏抽屉是否展开（桌面端常驻）。 */
  open: boolean
  onClose: () => void
  /** 点击导航项：外层按当前是否有会话决定「对话」去哪。 */
  onNavigate: (target: View) => void
  /** 当前会话是否在跑（挂到「对话」项上做转圈）。 */
  running: boolean
  /** 待审批数量（挂到「对话」项上做红点徽标）。 */
  pendingApprovals: number
}

export function AppNav({
  view,
  section,
  open,
  onClose,
  onNavigate,
  running,
  pendingApprovals,
}: AppNavProps) {
  // 窄屏抽屉打开时按 Esc 收起（和旧侧栏一致的行为）。
  useEscape(open && !section, onClose)

  const renderItem = (item: NavItem) => {
    const isActive = item.target === view
    const isChat = item.target === 'chat'
    return (
      <button
        key={item.target}
        type="button"
        className={`navrail__item${isActive ? ' is-on' : ''}`}
        aria-current={isActive ? 'page' : undefined}
        title={item.label}
        onClick={() => onNavigate(item.target)}
      >
        <Icon name={item.icon} size={20} className="navrail__icon" />
        <span className="navrail__label">
          {item.label}{section && item.target === 'tasks' && <span aria-hidden="true">中心</span>}
        </span>
        {isChat && pendingApprovals > 0 && (
          <span
            className="navrail__badge"
            role="status"
            aria-label={`${pendingApprovals} 个待审批`}
            title={`${pendingApprovals} 个待审批`}
          >
            {pendingApprovals}
          </span>
        )}
        {isChat && running && (
          <span className="session-spin navrail__spin" role="status" aria-label="对话运行中" />
        )}
      </button>
    )
  }

  if (section) {
    const tools = section === 'tools'
    return (
      <nav className={tools ? 'console-tools' : 'console-work'} aria-label={tools ? '工具' : '主导航'}>
        {(tools ? TOOL_ITEMS : WORK_ITEMS.filter((item) => item.target !== view)).map(renderItem)}
      </nav>
    )
  }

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
        {WORK_ITEMS.map(renderItem)}
        <span className="navrail__spacer" aria-hidden="true" />
        <span className="navrail__rule" aria-hidden="true" />
        {TOOL_ITEMS.map(renderItem)}
      </nav>
    </aside>
  )
}
