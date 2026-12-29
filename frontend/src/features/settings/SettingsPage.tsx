import { useState } from 'react'

import type { Metrics, SessionMeta } from '../../core/contracts/types'
import type { AppearanceConfig } from '../../core/state/theme'
import { TabBar } from '../../shared/TabBar'
import { useNarrow } from '../../shared/useNarrow'
import { CapabilitySections } from '../capability/CapabilitySections'
import { HomeApp } from '../home/HomeApp'
import { DiagnosticsPanel } from '../ops/DiagnosticsPanel'
import { OpsPage } from '../ops/OpsCenter'
import { VoiceSection } from '../voice/VoiceSection'
import { AdvancedPane, CapsPane, LookPane, ModelPane } from './SettingsDialog'
import { SETTINGS_TABS, type SettingsTab } from './settingsTabs'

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

const DEVICE_VOICE_TABS = [
  { key: 'device', label: '设备' },
  { key: 'voice', label: '语音' },
] as const

/** 设置 › 设备与语音：设备（原「设备中心」）+ 语音（原「语音交互」）。 */
function DeviceVoicePane() {
  const [sub, setSub] = useState<'device' | 'voice'>('device')
  return (
    <div className="pane">
      <div className="pane__head">
        <h3 className="pane__title">设备与语音</h3>
        <p className="pane__hint">设备接入与家居设备状态；语音输入、回答播报与使用方式。</p>
      </div>
      <TabBar items={DEVICE_VOICE_TABS} value={sub} onChange={setSub} label="设备与语音分类" />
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
  const active = SETTINGS_TABS.some((item) => item.key === tab) ? tab : 'model'

  return (
    <div className="page settingspage">
      <header className="page__head">
        <h2 className="tasks__title">系统设置</h2>
        <p className="tasks__sub">
          模型与额度、能力与工具组、记忆与数据、设备与语音、外观、高级、诊断。一次性管理都收在这里。
        </p>
      </header>

      <div className="settings2 settings2--page">
        <nav
          className="settings2__tabs"
          role="tablist"
          aria-label="设置分类"
          aria-orientation={narrow ? 'horizontal' : 'vertical'}
        >
          {SETTINGS_TABS.map((item) => (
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
          {active === 'diag' && (
            <div className="pane">
              <div className="pane__head">
                <h3 className="pane__title">诊断</h3>
                <p className="pane__hint">
                  从运行观测搬来的排障明细：工具态六栏、LLM 预算原始字段、会话上下文与任务记忆台账。平时不用看。
                </p>
              </div>
              <DiagnosticsPanel sessions={sessions} currentId={sessionId ?? null} />
            </div>
          )}
        </div>
      </div>
    </div>
  )
}
