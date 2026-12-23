import { useEffect, useState } from 'react'

import type { Metrics, SessionMeta } from '../../core/contracts/types'
import type { AppearanceConfig } from '../../core/state/theme'
import { CapabilitySections } from '../capability/CapabilitySections'
import { HomeApp } from '../home/HomeApp'
import { OpsPage } from '../ops/OpsCenter'
import { VoiceSection } from '../voice/VoiceSection'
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
  { key: 'memory', label: '记忆与数据' },
  { key: 'device', label: '设备与语音' },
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
  sessions: SessionMeta[]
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

/** 设置 › 能力与工具组：工具组开关 + 已安装技能 + MCP 扩展（原「能力中心」）。 */
function CapsSettingsPane() {
  return (
    <div className="pane">
      <div className="pane__head">
        <h3 className="pane__title">能力与工具组</h3>
        <p className="pane__hint">
          工具组开关、已安装技能与 MCP 扩展。开关只决定模型能不能看到这组工具，不会断开后台连接。
        </p>
      </div>
      <CapsPane />
      <CapabilitySections />
    </div>
  )
}

/** 设置 › 设备与语音：设备（原「设备中心」）+ 语音（原「语音交互」）。 */
function DeviceVoicePane() {
  const [sub, setSub] = useState<'device' | 'voice'>('device')
  return (
    <div className="pane">
      <div className="pane__head">
        <h3 className="pane__title">设备与语音</h3>
        <p className="pane__hint">设备接入与家居设备状态；语音输入、回答播报与使用方式。</p>
      </div>
      <div className="ops__tabs" role="tablist" aria-label="设备与语音分类">
        <button
          type="button"
          role="tab"
          aria-selected={sub === 'device'}
          className={`tasks__chip${sub === 'device' ? ' is-on' : ''}`}
          onClick={() => setSub('device')}
        >
          设备
        </button>
        <button
          type="button"
          role="tab"
          aria-selected={sub === 'voice'}
          className={`tasks__chip${sub === 'voice' ? ' is-on' : ''}`}
          onClick={() => setSub('voice')}
        >
          语音
        </button>
      </div>
      {sub === 'device' ? <HomeApp embedded /> : <VoiceSection />}
    </div>
  )
}

/**
 * 系统设置整页：原有配置分区 + 并入的四个领域中心
 * （能力与工具组 / 记忆与数据 / 设备与语音），窄屏也显示全部分区，避免手机上找不到入口。
 */
export function SettingsPage({
  tab,
  onTab,
  appearance,
  onAppearance,
  metrics,
  sessionId,
  sessions,
  onWorkspaceSwitched,
}: SettingsPageProps) {
  const narrow = useNarrow()
  const active = TABS.some((item) => item.key === tab) ? tab : 'model'

  return (
    <div className="page settingspage">
      <header className="page__head">
        <h2 className="tasks__title">系统设置</h2>
        <p className="tasks__sub">
          模型与额度、能力与工具组、记忆与数据、设备与语音、外观、高级。一次性管理都收在这里。
        </p>
      </header>

      <div className="settings2 settings2--page">
        <nav
          className="settings2__tabs"
          role="tablist"
          aria-label="设置分类"
          aria-orientation={narrow ? 'horizontal' : 'vertical'}
        >
          {TABS.map((item) => (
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
        </nav>

        <div
          className="settings2__pane"
          role="tabpanel"
          id={`settings-pane-${active}`}
          aria-labelledby={`settings-tab-${active}`}
        >
          {active === 'model' && <ModelPane readOnly={narrow} />}
          {active === 'caps' && <CapsSettingsPane />}
          {active === 'memory' && (
            <OpsPage
              title="记忆与数据"
              subtitle="长期记忆与经验沉淀。所有数据直接来自后端持久化服务，缺失的能力如实降级展示。"
              tabs={['memory', 'experience']}
              sessions={sessions}
              currentId={sessionId ?? null}
              embedded
            />
          )}
          {active === 'device' && <DeviceVoicePane />}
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
