import { useState, type ReactNode } from 'react'
import { Robot } from '../../avatar/Robot'
import { enabled, savePreference } from '../../core/state/workspacePreferences'
import { Icon, type IconName } from '../../shared/Icon'
import { SwitchRow } from '../../shared/SwitchRow'

import type { Metrics, SessionMeta } from '../../core/contracts/types'
import type { AppearanceConfig } from '../../core/state/theme'
import { TabBar } from '../../shared/TabBar'
import { useNarrow } from '../../shared/useNarrow'
import { CapabilitySections } from '../capability/CapabilitySections'
import { LoginDevices } from '../auth/AuthPanel'
import { HomeApp } from '../home/HomeApp'
import { DiagnosticsPanel } from '../ops/DiagnosticsPanel'
import { OpsPage } from '../ops/OpsCenter'
import { VoiceSection } from '../voice/VoiceSection'
import { AdvancedPane, CapsPane, LookPane, ModelPane, RunInfo, WorkspaceSection } from './SettingsDialog'
import { SETTINGS_TABS, type SettingsTab } from './settingsTabs'

type Group = { label: string; icon: IconName; tabs: SettingsTab[] }
const groups: Group[] = [
  { label: '常规', icon: 'settings', tabs: ['look'] },
  { label: '模型', icon: 'grid', tabs: ['model'] },
  { label: '文件与权限', icon: 'folder', tabs: ['advanced', 'caps', 'memory'] },
  { label: '阿墨', icon: 'sparkles', tabs: ['device'] },
  { label: '帮助与诊断', icon: 'activity', tabs: ['diag'] },
]

interface SettingsPageProps {
  workspace?: {
    header: ReactNode
    permissions: ReactNode
    suggestions: boolean
    onSuggestions: () => void
    onDiagnostics: () => void
    onSchedules: () => void
    onAgents: () => void
  }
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
  workspace,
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

  const [avatar, setAvatar] = useState(false)
  const [intro, setIntro] = useState(() => enabled('intro'))
  const [inspect, setInspect] = useState(false)
  const robot = avatar && active === 'device'
  const content = (
    <>
          {active === 'model' && <ModelPane readOnly={narrow} />}
          {active === 'caps' && <CapsSettingsPane />}
          {active === 'memory' && (
            <OpsPage
              title="记忆与数据"
              subtitle="查看和管理阿墨记住的信息与积累的经验。"
              tabs={['memory', 'experience']}
              sessions={sessions}
              currentId={sessionId ?? null}
              embedded
            />
          )}
          {active === 'device' && <DeviceVoicePane />}
          {active === 'look' && <>
            <LoginDevices />
            <LookPane section={workspace ? 'general' : 'all'} appearance={appearance} onAppearance={onAppearance} />
          </>}
          {active === 'advanced' && workspace && (
            <div className="pane">
              {workspace.permissions}
              <WorkspaceSection onSwitched={onWorkspaceSwitched} />
            </div>
          )}
          {active === 'advanced' && !workspace && (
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
                  当前任务的运行步骤可在对话中展开。需要排查问题时，在这里查看详细记录。
                </p>
              </div>
              {workspace ? (
                <>
                  <button className="slim-link" type="button" onClick={workspace.onDiagnostics}>
                    运行记录与模型请求 <Icon name="chevronRight" size={15} />
                  </button>
                  <button className="slim-link" type="button" onClick={workspace.onSchedules}>
                    管理定时任务和提醒 <Icon name="chevronRight" size={15} />
                  </button>
                  <details className="slim-diagnostic" onToggle={e => setInspect(e.currentTarget.open)}>
                    <summary>查看诊断详情</summary>
                    {inspect && <DiagnosticsPanel sessions={sessions} currentId={sessionId ?? null} />}
                  </details>
                  <RunInfo metrics={metrics} sessionId={sessionId} />
                </>
              ) : <DiagnosticsPanel sessions={sessions} currentId={sessionId ?? null} />}
            </div>
          )}
    </>
  )

  if (workspace) {
    const current = groups.find(item => item.tabs.includes(active)) ?? groups[0]
    const select = (next: SettingsTab, showAvatar = false) => {
      setAvatar(showAvatar)
      setInspect(false)
      onTab(next)
    }
    return (
      <div className="slim-settings">
        <div className="slim-options">
          <h2>系统设置</h2>
          <nav aria-label="设置分组">
            {groups.map(item => (
              <button type="button" key={item.label} aria-pressed={item === current}
                onClick={() => select(item.tabs[0], item.tabs[0] === 'device')}>
                <Icon name={item.icon} size={17}/>{item.label}
              </button>
            ))}
          </nav>
        </div>
        <div className="slim-content">
          <div className="slim-bar"><h3>{current.label}</h3>{workspace.header}</div>
          {(current.tabs.length > 1 || active === 'device') && (
            <div className="slim-subtabs" role="tablist" aria-label="设置分类">
              {active === 'device' && <button type="button" role="tab" aria-selected={robot}
                onClick={() => select('device', true)}>角色与动效</button>}
              {current.tabs.map(key => (
                <button key={key} role="tab" type="button" aria-selected={!robot && active === key}
                  onClick={() => select(key)}>
                  {key === 'advanced' ? '工作区' : SETTINGS_TABS.find(tab => tab.key === key)?.label}
                </button>
              ))}
            </div>
          )}
          <div className="slim-scroll" key={robot ? 'robot' : active} role="region" aria-label={current.label}>
            {robot ? (
              <>
                <div className="slim-profile"><Robot mood="idle" className="slim-robot" />
                  <div><b>阿墨</b><p>月光银 · 个人智能体</p></div>
                </div>
                <SwitchRow checked={intro} title="启动时显示欢迎动画" hint="从桌面启动时播放，刷新页面不会重复播放"
                  onChange={() => { savePreference('intro', !intro); setIntro(!intro) }} />
                <LookPane section="robot" appearance={appearance} onAppearance={onAppearance} />
              </>
            ) : content}
            {active === 'look' && (
              <>
                <SwitchRow checked={workspace.suggestions} title="显示任务建议" hint="新建任务时显示常用指令"
                  onChange={workspace.onSuggestions} />
                <h3 className="pane__title pane__title--spaced">快捷键</h3>
                {['新建任务', '搜索任务', '检视面板', '终端'].map((name,i) => (
                  <div className="slim-key" key={name}>{name}<kbd>Ctrl + {['I','K','\\','`'][i]}</kbd></div>
                ))}
              </>
            )}
            {active === 'caps' && (
              <button className="slim-link" type="button" onClick={workspace.onAgents}>
                管理本机智能体 <Icon name="chevronRight" size={15} />
              </button>
            )}
          </div>
        </div>
      </div>
    )
  }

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
          {content}
        </div>
      </div>
    </div>
  )
}
