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

const TABS: Array<{ key: OpsTab; label: string; icon: IconName }> = [
  { key: 'memory', label: '记忆', icon: 'sliders' },
  { key: 'experience', label: '经验', icon: 'sparkles' },
  { key: 'schedule', label: '调度与提醒', icon: 'zap' },
  { key: 'jobs', label: '后台作业', icon: 'loader' },
  { key: 'runtime', label: '运行与上下文', icon: 'panel' },
  { key: 'trace', label: '模型请求', icon: 'panel' },
]

/**
 * 操作台（FE-04）：把记忆 / 经验 / 调度与提醒 / 后台作业 / 运行与上下文收进
 * 一个统一入口，用标签切换，不为每个后端模块单独建页。
 * 每个面板自己读取数据；后端缺少对应能力时如实显示不可用（503 FEATURE_UNAVAILABLE），
 * 不模拟、不伪造。
 */
export function OpsCenter({
  sessions,
  currentId,
}: {
  sessions: SessionMeta[]
  currentId: string | null
}) {
  const [tab, setTab] = useState<OpsTab>('memory')
  return (
    <div className="ops">
      <header className="ops__head">
        <div>
          <h2 className="tasks__title">操作台</h2>
          <p className="tasks__sub">
            记忆 / 经验 / 调度与提醒 / 后台作业 / 运行与上下文。所有数据直接来自后端持久化服务，
            缺失的能力如实降级展示。
          </p>
        </div>
      </header>
      <div className="ops__tabs" role="tablist" aria-label="操作台分类">
        {TABS.map((item) => (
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
