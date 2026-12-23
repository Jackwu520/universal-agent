import { useEffect, useState } from 'react'

import type { Metrics } from '../../core/contracts/types'
import type { AppearanceConfig } from '../../core/state/theme'
import {
  AdvancedPane,
  CapsPane,
  LookPane,
  ModelPane,
  type SettingsTab,
} from './SettingsDialog'

const TABS: Array<{ key: SettingsTab; label: string }> = [
  { key: 'model', label: '模型与额度' },
  { key: 'caps', label: '能力与工具组' },
  { key: 'look', label: '外观' },
  { key: 'advanced', label: '高级' },
]

interface SettingsPageProps {
  tab: SettingsTab
  onTab: (next: SettingsTab) => void
  appearance: AppearanceConfig
  onAppearance: (next: AppearanceConfig) => void
  metrics: Metrics | null
  sessionId?: string | null
  onWorkspaceSwitched: () => void
}

function useNarrow(): boolean {
  const [narrow, setNarrow] = useState(() => window.matchMedia('(max-width: 720px)').matches)
  useEffect(() => {
    const query = window.matchMedia('(max-width: 720px)')
    const onChange = () => setNarrow(query.matches)
    query.addEventListener('change', onChange)
    return () => query.removeEventListener('change', onChange)
  }, [])
  return narrow
}

/** 系统设置整页：沿用原来的四个标签页与内容（模型与额度 / 能力与工具组 / 外观 / 高级）。 */
export function SettingsPage({
  tab,
  onTab,
  appearance,
  onAppearance,
  metrics,
  sessionId,
  onWorkspaceSwitched,
}: SettingsPageProps) {
  const narrow = useNarrow()
  const tabs = narrow ? TABS.filter((item) => item.key === 'model' || item.key === 'look') : TABS
  const active = tabs.some((item) => item.key === tab) ? tab : 'model'

  return (
    <div className="page settingspage">
      <header className="page__head">
        <h2 className="tasks__title">系统设置</h2>
        <p className="tasks__sub">
          {narrow ? '手机端只保留模型只读与外观，避免误触；其余设置请到桌面端。' : '模型与额度、能力与工具组、外观、高级。一次性管理都收在这里。'}
        </p>
      </header>

      <div className="settings2 settings2--page">
        <nav
          className="settings2__tabs"
          role="tablist"
          aria-label="设置分类"
          aria-orientation={narrow ? 'horizontal' : 'vertical'}
        >
          {tabs.map((item) => (
            <button
              key={item.key}
              type="button"
              role="tab"
              id={`settings-tab-${item.key}`}
              aria-selected={active === item.key}
              aria-controls={`settings-pane-${item.key}`}
              className={`settings2__tab${active === item.key ? ' is-on' : ''}`}
              onClick={() => onTab(item.key)}
            >
              {item.label}
            </button>
          ))}
          {!narrow && (
            <p className="settings2__note">
              配置、能力开关、外观，以及工作区与运行统计。左侧导航的「能力中心」是同一份能力开关的独立入口。
            </p>
          )}
        </nav>

        <div
          className="settings2__pane"
          role="tabpanel"
          id={`settings-pane-${active}`}
          aria-labelledby={`settings-tab-${active}`}
        >
          {active === 'model' && <ModelPane readOnly={narrow} />}
          {active === 'caps' && <CapsPane />}
          {active === 'look' && <LookPane appearance={appearance} onAppearance={onAppearance} />}
          {active === 'advanced' && (
            <AdvancedPane
              metrics={metrics}
              onWorkspaceSwitched={onWorkspaceSwitched}
              sessionId={sessionId}
            />
          )}
        </div>
      </div>
    </div>
  )
}
