import { useState } from 'react'

import type { SessionMeta } from '../../core/contracts/types'
import { Icon, type IconName } from '../../shared/Icon'
import { ExperiencePanel } from './ExperiencePanel'
import { JobsPanel } from './JobsPanel'
import { MemoryPanel } from './MemoryPanel'
import { RuntimePanel } from './RuntimePanel'
import { SchedulePanel } from './SchedulePanel'
import { TracePanel } from './TracePanel'

export type OpsTab = 'memory' | 'experience' | 'schedule' | 'jobs' | 'runtime' | 'trace'

export const OPS_TABS: Array<{ key: OpsTab; label: string; icon: IconName }> = [
  { key: 'memory', label: '记忆', icon: 'sliders' },
  { key: 'experience', label: '经验', icon: 'sparkles' },
  { key: 'schedule', label: '调度与提醒', icon: 'zap' },
  { key: 'jobs', label: '后台作业', icon: 'loader' },
  { key: 'runtime', label: '运行与上下文', icon: 'panel' },
  { key: 'trace', label: '模型请求', icon: 'panel' },
]

interface OpsPageProps {
  title: string
  subtitle: string
  /** 本页只展示哪些面板（顺序即标签顺序）；只有一个面板时不再画标签条。 */
  tabs: OpsTab[]
  initialTab?: OpsTab
  sessions: SessionMeta[]
  currentId: string | null
  /** 嵌在系统设置的标签面板里：不再画整页页头与外边距。 */
  embedded?: boolean
}

/**
 * 领域页的公共外壳：页头 + 可选标签条 + 面板。
 * 主动服务 / 运行观测两个页面都从这里出，面板自己读数据；后端缺少对应能力时
 * 如实显示不可用（503 FEATURE_UNAVAILABLE），不模拟、不伪造。
 */
export function OpsPage({
  title,
  subtitle,
  tabs,
  initialTab,
  sessions,
  currentId,
  embedded = false,
}: OpsPageProps) {
  const items = OPS_TABS.filter((item) => tabs.includes(item.key))
  const [tab, setTab] = useState<OpsTab>(initialTab && tabs.includes(initialTab) ? initialTab : (tabs[0] ?? 'memory'))

  return (
    <div className={`ops${embedded ? ' ops--embedded' : ''}`}>
      {embedded ? (
        <p className="ops__sub">{subtitle}</p>
      ) : (
        <header className="ops__head">
          <div>
            <h2 className="tasks__title">{title}</h2>
            <p className="tasks__sub">{subtitle}</p>
          </div>
        </header>
      )}
      {items.length > 1 && (
        <div className="ops__tabs" role="tablist" aria-label={`${title}分类`}>
          {items.map((item) => (
            <button
              key={item.key}
              type="button"
              role="tab"
              aria-selected={tab === item.key}
              className={`tasks__chip${tab === item.key ? ' is-on' : ''}`}
              onClick={() => setTab(item.key)}
            >
              <Icon name={item.icon} size={13} />
              {item.label}
            </button>
          ))}
        </div>
      )}
      <div className="ops__body">
        {tab === 'memory' && <MemoryPanel />}
        {tab === 'experience' && <ExperiencePanel />}
        {tab === 'schedule' && <SchedulePanel />}
        {tab === 'jobs' && <JobsPanel />}
        {tab === 'runtime' && <RuntimePanel sessions={sessions} currentId={currentId} />}
        {tab === 'trace' && <TracePanel currentId={currentId} />}
      </div>
    </div>
  )
}

/** 旧「操作台」聚合页（?view=ops 兼容与单元测试仍使用）。 */
export function OpsCenter({
  sessions,
  currentId,
}: {
  sessions: SessionMeta[]
  currentId: string | null
}) {
  return (
    <OpsPage
      title="操作台"
      subtitle="记忆 / 经验 / 调度与提醒 / 后台作业 / 运行与上下文。所有数据直接来自后端持久化服务，缺失的能力如实降级展示。"
      tabs={OPS_TABS.map((item) => item.key)}
      sessions={sessions}
      currentId={currentId}
    />
  )
}
