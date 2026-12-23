import { useCallback, useEffect, useState } from 'react'

import {
  ApiError,
  api,
  readToolState,
  TOOL_STATE_KEYS,
  TOOL_STATE_LABELS,
} from '../../core/api/client'
import type {
  Metrics,
  SettingsPatch,
  SettingsView,
  SkillError,
  SkillInfo,
  TokenGuardView,
  ToolInfo,
  UsageView,
  WorldInfo,
  WorkspacesView,
} from '../../core/contracts/types'
import {
  COLOR_MODES,
  SKINS,
  type AppearanceConfig,
  type ColorMode,
} from '../../core/state/theme'
import { Icon } from '../../shared/Icon'
import {
  FISH_MODE_OPTIONS,
  readFishMode,
  writeFishMode,
  type FishMode,
} from '../../avatar/fishBrain'

export type SettingsTab = 'model' | 'caps' | 'memory' | 'device' | 'look' | 'advanced'

const TABS: Array<{ key: SettingsTab; label: string }> = [
  { key: 'model', label: '模型与额度' },
  { key: 'caps', label: '能力与工具组' },
  { key: 'look', label: '外观' },
  { key: 'advanced', label: '高级' },
]

const WINDOW_LABEL: Record<string, string> = {
  rolling: '短窗口',
  weekly: '本周',
  monthly: '本月',
}

interface SettingsDialogProps {
  tab: SettingsTab
  onTab: (next: SettingsTab) => void
  /** 外观配置：皮肤 × 明暗模式 × 角色开关 × 动效（与主题解耦）。 */
  appearance: AppearanceConfig
  onAppearance: (next: AppearanceConfig) => void
  metrics: Metrics | null
  /** 当前会话；传给 /tools 才能让 declared/invoked 取真实证据，缺失仍显示 unknown。 */
  sessionId?: string | null
  onWorkspaceSwitched: () => void
  onClose: () => void
}

/** ≤720px 时设置只保留「看」：模型只读 + 外观可切。 */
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

/**
 * 设置：一个对话框收住所有一次性管理。
 *
 * 方案 A「净台」：顶栏只留主题与这一枚齿轮，侧栏底部也只有「设置」。
 * 模型连接 / 额度和原先的「能力」抽屉合并为左边四个标签页；工作区切换、
 * 工具与技能清单、运行统计原先散在顶栏和右侧面板里，现在都收进「高级」。
 * 窄屏上只保留模型只读与外观——避免在手机上误触改坏配置或把助手关掉。
 */
export function SettingsDialog({
  tab,
  onTab,
  appearance,
  onAppearance,
  metrics,
  sessionId,
  onWorkspaceSwitched,
  onClose,
}: SettingsDialogProps) {
  const narrow = useNarrow()
  const tabs = narrow ? TABS.filter((item) => item.key === 'model' || item.key === 'look') : TABS
  const active = tabs.some((item) => item.key === tab) ? tab : 'model'

  useEffect(() => {
    const onKey = (event: KeyboardEvent) => {
      if (event.key === 'Escape') onClose()
    }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [onClose])

  return (
    <div className="backdrop" onClick={onClose}>
      <div
        className={`dialog dialog--settings${narrow ? ' dialog--narrow' : ''}`}
        role="dialog"
        aria-modal="true"
        aria-label="设置"
        onClick={(event) => event.stopPropagation()}
      >
        <div className="dialog__head dialog__head--row">
          <div className="dialog__title">
            设置
            <span className="faint small">{narrow ? '只读模型 · 外观' : '模型 · 能力 · 外观 · 高级'}</span>
          </div>
          <button
            type="button"
            className="icon-btn"
            onClick={onClose}
            aria-label="关闭设置"
            title="关闭（Esc）"
          >
            <Icon name="x" size={16} />
          </button>
        </div>

        <div className="settings2">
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
                一次性管理都收在这里：配置、能力开关、外观，以及原先散在顶栏的工作区与运行统计。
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
              <AdvancedPane metrics={metrics} onWorkspaceSwitched={onWorkspaceSwitched} sessionId={sessionId} />
            )}
          </div>
        </div>
      </div>
    </div>
  )
}

// ————————————————— 模型与额度 —————————————————

export function ModelPane({ readOnly }: { readOnly: boolean }) {
  const [settings, setSettings] = useState<SettingsView | null>(null)
  const [usage, setUsage] = useState<UsageView | null>(null)
  const [draft, setDraft] = useState<Record<string, string>>({})
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [notice, setNotice] = useState('')

  useEffect(() => {
    let alive = true
    Promise.all([api.settings(), api.usage()])
      .then(([nextSettings, nextUsage]) => {
        if (!alive) return
        setSettings(nextSettings)
        setUsage(nextUsage)
        setDraft({
          base_url: nextSettings.base_url,
          model: nextSettings.model,
          provider: nextSettings.provider,
          session_header: nextSettings.session_header,
          timeout: String(nextSettings.timeout),
          max_tokens: String(nextSettings.max_tokens),
          api_key: '',
          // 预算三项后端 `GET /settings` 只回**解析后**的 token_guard，不回原始配置值，
          // 所以不预填：留空 = 不修改，避免把"当前生效的窗口"误写成显式覆盖。
          context_window: '',
          max_output_tokens: '',
          safety_margin_tokens: '',
        })
      })
      .catch((exc: unknown) => {
        if (alive) setError(message(exc))
      })
    return () => {
      alive = false
    }
  }, [])

  function set(key: string, value: string) {
    setDraft((prev) => ({ ...prev, [key]: value }))
    setNotice('')
  }

  async function save() {
    if (busy) return
    setBusy(true)
    setError(null)
    setNotice('')
    try {
      const patch: SettingsPatch = {
        base_url: draft.base_url ?? '',
        model: draft.model ?? '',
        provider: draft.provider ?? '',
        session_header: draft.session_header ?? '',
        timeout: Number(draft.timeout) || 120,
        max_tokens: Number(draft.max_tokens) || 2048,
      }
      // 上下文预算三项只在填了数字时提交：空 = 不改（后端 0 表示"未声明/自动"）。
      const budget: Array<['context_window' | 'max_output_tokens' | 'safety_margin_tokens', string]> = [
        ['context_window', draft.context_window ?? ''],
        ['max_output_tokens', draft.max_output_tokens ?? ''],
        ['safety_margin_tokens', draft.safety_margin_tokens ?? ''],
      ]
      for (const [key, raw] of budget) {
        const trimmed = raw.trim()
        if (trimmed === '') continue
        const value = Number(trimmed)
        if (!Number.isInteger(value) || value < 0) {
          setError(
            key === 'context_window'
              ? '上下文窗口必须是非负整数（0 = 未声明）'
              : key === 'max_output_tokens'
                ? '输出预留必须是非负整数（0 = 沿用 max_tokens）'
                : '安全余量必须是非负整数（0 = 自动 5%）',
          )
          setBusy(false)
          return
        }
        patch[key] = value
      }
      // 密钥输入框留空表示"不改"：GET 只回掩码，把掩码写回去等于把密钥毁掉。
      if (draft.api_key) patch.api_key = draft.api_key
      const next = await api.patchSettings(patch)
      setSettings(next)
      setDraft((prev) => ({ ...prev, api_key: '' }))
      setNotice('已保存，下一轮对话起生效')
      setUsage(await api.usage())
    } catch (exc: unknown) {
      setError(message(exc))
    } finally {
      setBusy(false)
    }
  }

  async function refreshUsage() {
    try {
      setUsage(await api.usage())
    } catch (exc: unknown) {
      setError(message(exc))
    }
  }

  const remote = usage?.remote

  if (readOnly) {
    return (
      <div className="pane">
        <h3 className="pane__title">
          模型连接 <span className="pane__tag">只读</span>
        </h3>
        {error ? (
          <div className="small cap__error">{error}</div>
        ) : !settings ? (
          <div className="small faint">读取中…</div>
        ) : (
          <dl className="readlist">
            <div>
              <dt>模型</dt>
              <dd>{settings.model || '未设置'}</dd>
            </div>
            <div>
              <dt>服务地址</dt>
              <dd className="mono">{settings.base_url || '未设置'}</dd>
            </div>
            <div>
              <dt>API Key</dt>
              <dd className="mono">{settings.api_key_set ? settings.api_key_masked : '未设置'}</dd>
            </div>
          </dl>
        )}
        <p className="pane__hint">
          手机上不提供修改模型与能力开关，避免误触把助手关掉；要改这些请到桌面端。
        </p>
        <UsageBlocks usage={usage} remote={remote} />
      </div>
    )
  }

  return (
    <div className="pane">
      <div className="pane__head">
        <h3 className="pane__title">模型连接</h3>
        <span className="small faint mono">{settings?.config_path ?? '读取中…'}</span>
        <div className="grow" />
        <button type="button" className="btn btn--ghost btn--tiny" onClick={() => void refreshUsage()}>
          刷新用量
        </button>
      </div>

      {!settings && !error ? (
        <div className="small faint">读取中…</div>
      ) : (
        <div className="settings__grid">
          <label className="field">
            <span className="field__label">Base URL</span>
            <input
              className="field__input"
              value={draft.base_url ?? ''}
              onChange={(event) => set('base_url', event.target.value)}
            />
          </label>
          <label className="field">
            <span className="field__label">模型</span>
            <input
              className="field__input"
              value={draft.model ?? ''}
              onChange={(event) => set('model', event.target.value)}
            />
          </label>
          <label className="field">
            <span className="field__label">Provider 名</span>
            <input
              className="field__input"
              value={draft.provider ?? ''}
              onChange={(event) => set('provider', event.target.value)}
            />
          </label>
          <label className="field">
            <span className="field__label">API Key（留空不改）</span>
            <input
              className="field__input"
              type="password"
              placeholder={settings?.api_key_set ? settings.api_key_masked : '未设置'}
              value={draft.api_key ?? ''}
              onChange={(event) => set('api_key', event.target.value)}
              autoComplete="off"
            />
          </label>
          <label className="field">
            <span className="field__label">会话头</span>
            <input
              className="field__input"
              value={draft.session_header ?? ''}
              onChange={(event) => set('session_header', event.target.value)}
              placeholder="无则留空"
            />
          </label>
          <label className="field">
            <span className="field__label">超时 / 秒</span>
            <input
              className="field__input"
              type="number"
              min="1"
              value={draft.timeout ?? ''}
              onChange={(event) => set('timeout', event.target.value)}
            />
          </label>
          <label className="field">
            <span className="field__label">上下文窗口 / tokens（0 或留空 = 未声明）</span>
            <input
              className="field__input"
              type="number"
              min="0"
              value={draft.context_window ?? ''}
              placeholder="例如 128000"
              onChange={(event) => set('context_window', event.target.value)}
            />
          </label>
          <label className="field">
            <span className="field__label">输出预留 / tokens（0 或留空 = 沿用最大输出）</span>
            <input
              className="field__input"
              type="number"
              min="0"
              value={draft.max_output_tokens ?? ''}
              placeholder="例如 8192"
              onChange={(event) => set('max_output_tokens', event.target.value)}
            />
          </label>
          <label className="field">
            <span className="field__label">安全余量 / tokens（0 或留空 = 自动 5%）</span>
            <input
              className="field__input"
              type="number"
              min="0"
              value={draft.safety_margin_tokens ?? ''}
              placeholder="例如 4000"
              onChange={(event) => set('safety_margin_tokens', event.target.value)}
            />
          </label>
        </div>
      )}

      {settings?.token_guard && <TokenGuardCard guard={settings.token_guard} />}

      <div className="pane__actions">
        <span className="small faint grow">
          密钥只回显前缀；保存后立即重建 provider，无需重启。
        </span>
        {notice ? <span className="small settings__notice">{notice}</span> : null}
        {error ? <span className="small cap__error">{error}</span> : null}
        <button
          type="button"
          className="btn btn--primary"
          disabled={busy || !settings}
          onClick={() => void save()}
        >
          {busy ? '保存中…' : '保存'}
        </button>
      </div>

      <UsageBlocks usage={usage} remote={remote} />
    </div>
  )
}

/**
 * token 保护的只读状态卡：把后端 `token_guard` 的判定原样展示出来。
 *
 * 前端不重算预算（窗口识别、预留与余量都在后端 `effective_input_budget` 里）；
 * 这里只回答两个问题：现在启用了吗、为什么没启用。
 */
export function TokenGuardCard({ guard }: { guard: TokenGuardView }) {
  return (
    <div className="tgcard" aria-label="上下文预算保护">
      <div className="tgcard__head">
        {guard.enabled && <span className="status-dot status-dot--ok" />}
        <span className="tgcard__title">上下文保护 {guard.enabled ? '已启用' : '未启用'}</span>
        <span className="small faint">{guard.source}</span>
      </div>
      {guard.enabled ? (
        <div className="tgcard__grid">
          <span>窗口：{guard.context_window ?? '—'}</span>
          <span>输入预算：{guard.effective_input_budget ?? '—'}</span>
          <span>输出预留：{guard.output_reserve ?? '—'}</span>
          <span>最近估算输入：{guard.last_estimated_input ?? '—'}</span>
          <span>最近 prompt tokens：{guard.last_prompt_tokens ?? '—'}</span>
          <span>
            当前压力：
            {typeof guard.context_pressure === 'number'
              ? `${Math.round(guard.context_pressure * 100)}%`
              : '—'}
          </span>
        </div>
      ) : (
        <p className="small faint tgcard__reason">
          原因：{guard.reason || '上下文窗口未知'}。未启用时不做事前 token 估算，压缩仍按字符口径触发；在上方填入上下文窗口可启用。
        </p>
      )}
    </div>
  )
}

/** 额度条 + 本地累计：桌面与手机只读视图共用一份。 */
function UsageBlocks({
  usage,
  remote,
}: {
  usage: UsageView | null
  remote: UsageView['remote'] | undefined
}) {
  return (
    <>
      <h3 className="pane__title pane__title--spaced">额度与用量</h3>
      {remote?.available ? (
        <div className="quota">
          {remote.windows.map((window) => (
            <div className="quota__row" key={window.name}>
              <span className="quota__name">{WINDOW_LABEL[window.name] ?? window.name}</span>
              <div className="bar">
                <div
                  className="bar__fill"
                  style={{ width: `${Math.min(100, Math.max(0, window.used_percent))}%` }}
                />
              </div>
              <span className="quota__value">
                已用 {Math.round(window.used_percent)}%
                {window.resets_at ? ` · ${shortTime(window.resets_at)} 重置` : ''}
                {window.status !== 'ok' ? ` · ${window.status}` : ''}
              </span>
            </div>
          ))}
          {remote.stale ? (
            <div className="small faint">拉取失败，显示的是上次成功读数：{remote.error}</div>
          ) : null}
        </div>
      ) : (
        <div className="small faint">{remote?.reason ?? '读取中…'}</div>
      )}

      {usage ? (
        <div className="small faint settings__local">
          本地累计：{usage.local.total_tokens.toLocaleString()} tokens
          （输入 {usage.local.input_tokens.toLocaleString()} · 输出{' '}
          {usage.local.output_tokens.toLocaleString()} · 缓存读{' '}
          {usage.local.cache_read_tokens.toLocaleString()}） · {usage.local.turns} 轮 /{' '}
          {usage.local.sessions} 个会话
        </div>
      ) : null}
    </>
  )
}

// ————————————————— 能力与工具组 —————————————————

/**
 * 能力开关。
 *
 * 文案上必须诚实两件事，否则开关会给人假的安全感：
 * ① 关掉只是模型看不到，不改变后台连接（MQTT 的线程还在）；
 * ② 关掉 ≠ 禁止——`shell` 还在，模型照样能敲 adb 命令碰手机。
 */
export function CapsPane() {
  const [worlds, setWorlds] = useState<WorldInfo[] | null>(null)
  const [totalTools, setTotalTools] = useState<number | null>(null)
  const [busy, setBusy] = useState<string | null>(null)
  const [error, setError] = useState<string | null>(null)

  useEffect(() => {
    let alive = true
    Promise.all([api.worlds(), api.tools()])
      .then(([list, tools]) => {
        if (alive) {
          setWorlds(list)
          setTotalTools(tools.length)
        }
      })
      .catch((exc: unknown) => {
        if (alive) setError(message(exc))
      })
    return () => {
      alive = false
    }
  }, [])

  async function toggle(world: WorldInfo) {
    if (busy) return
    setBusy(world.name)
    setError(null)
    try {
      const updated = await api.setWorld(world.name, !world.enabled)
      setWorlds((prev) =>
        prev ? prev.map((item) => (item.name === updated.name ? updated : item)) : prev,
      )
    } catch (exc: unknown) {
      setError(message(exc))
    } finally {
      setBusy(null)
    }
  }

  // 常驻工具（文件 / 命令 / 记忆）不属于任何能力组，关掉全部开关后依然存在。
  const groupTools = worlds?.reduce((sum, world) => sum + (world.enabled ? world.tool_count : 0), 0)
  const alwaysOn = totalTools !== null && groupTools !== undefined ? totalTools - groupTools : null

  return (
    <div className="pane">
      <div className="pane__head">
        <h3 className="pane__title">能力开关</h3>
        {totalTools !== null ? (
          <span className="small faint mono">
            共 {totalTools} 个工具可用{alwaysOn !== null ? ` · 其中 ${alwaysOn} 个常驻` : ''}
          </span>
        ) : null}
      </div>
      <p className="pane__hint">
        关掉一组，模型下一轮就看不到它。正在跑的这一轮不受影响。
        <br />
        文件、命令、记忆是常驻工具，不在这几个开关里。
      </p>

      {worlds === null && error === null ? <div className="small faint">读取中…</div> : null}

      {worlds?.map((world) => (
        <div className="cap" key={world.name}>
          <div className="cap__text">
            <div className="cap__label">
              {world.label}
              <span className="faint small">
                {world.available ? ` · ${world.tool_count} 个工具` : ' · 不可用'}
              </span>
            </div>
            <div className="small faint">{world.detail}</div>
          </div>
          <button
            type="button"
            role="switch"
            aria-checked={world.enabled}
            aria-label={`${world.label}${world.enabled ? '已开启' : '已关闭'}`}
            className={`cap__switch${world.enabled ? ' cap__switch--on' : ''}`}
            disabled={busy !== null || !world.available}
            onClick={() => void toggle(world)}
          >
            <span className="cap__knob" />
          </button>
        </div>
      ))}

      {worlds?.length === 0 ? <div className="small faint">这个版本没有可开关的能力组。</div> : null}
      {error !== null ? <div className="small cap__error">{error}</div> : null}

      <p className="pane__hint pane__hint--last">
        开关只决定模型能不能看到这组工具，不会断开后台连接。它也不等于禁用——
        <code>shell</code> 仍然可用，模型照样能敲 adb 命令碰到手机。
      </p>
    </div>
  )
}

// ————————————————— 外观 —————————————————

export function LookPane({
  appearance,
  onAppearance,
}: {
  appearance: AppearanceConfig
  onAppearance: (next: AppearanceConfig) => void
}) {
  const [fishMode, setFishMode] = useState<FishMode>(readFishMode)

  const chooseFishMode = (next: FishMode) => {
    setFishMode(next)
    writeFishMode(next)
  }

  const patch = (next: Partial<AppearanceConfig>) => onAppearance({ ...appearance, ...next })

  return (
    <div className="pane">
      <h3 className="pane__title">主题皮肤</h3>
      <div className="look-grid" role="radiogroup" aria-label="主题皮肤">
        {SKINS.map((skin) => (
          <button
            key={skin.id}
            type="button"
            role="radio"
            aria-checked={appearance.themeId === skin.id}
            className={`look-card${appearance.themeId === skin.id ? ' is-on' : ''}`}
            onClick={() => patch({ themeId: skin.id })}
          >
            <span
              className={`look-card__swatch look-card__swatch--${skin.id === 'whale' ? 'whale' : 'pro'}`}
              aria-hidden="true"
            >
              <i />
              <i />
              <i />
            </span>
            <span className="look-card__text">
              <b>{skin.label}</b>
              <span className="small faint">{skin.desc}</span>
            </span>
            {appearance.themeId === skin.id && <Icon name="check" size={14} />}
          </button>
        ))}
      </div>
      <p className="pane__hint">
        皮肤只改变视觉：切换主题不会影响会话、任务、权限与长期记忆；角色与主题互相独立。
      </p>

      <h3 className="pane__title pane__title--spaced">颜色模式</h3>
      <div className="look-grid look-grid--three" role="radiogroup" aria-label="颜色模式">
        {COLOR_MODES.map((mode: { id: ColorMode; label: string }) => (
          <button
            key={mode.id}
            type="button"
            role="radio"
            aria-checked={appearance.colorMode === mode.id}
            className={`look-card look-card--compact${appearance.colorMode === mode.id ? ' is-on' : ''}`}
            onClick={() => patch({ colorMode: mode.id })}
          >
            <span className="look-card__text">
              <b>{mode.label}</b>
              <span className="small faint">
                {mode.id === 'system' ? '跟随系统明暗自动切换' : mode.id === 'light' ? '明亮纸面' : '深色夜幕'}
              </span>
            </span>
            {appearance.colorMode === mode.id && <Icon name="check" size={14} />}
          </button>
        ))}
      </div>
      <p className="pane__hint">
        外观选择会记在这台设备上；顶栏的 ◐ 按钮可以随时在浅色 / 深色之间切换。
      </p>

      <h3 className="pane__title pane__title--spaced">角色 · 案头鲸阿墨</h3>
      <button
        type="button"
        role="switch"
        aria-checked={appearance.avatarEnabled}
        className={`switchrow${appearance.avatarEnabled ? ' is-on' : ''}`}
        onClick={() => patch({ avatarEnabled: !appearance.avatarEnabled })}
      >
        <span className="switchrow__text">
          <b>显示角色</b>
          <span className="small faint">关闭后输入台不再挂载阿墨，其余功能不受影响</span>
        </span>
        <span className="switchrow__track" aria-hidden="true">
          <span className="switchrow__thumb" />
        </span>
      </button>
      <div className="fishmode" role="radiogroup" aria-label="案头鲸互动频率">
        {FISH_MODE_OPTIONS.map((option) => (
          <button
            key={option.value}
            type="button"
            role="radio"
            aria-checked={fishMode === option.value}
            className={`fishmode__opt${fishMode === option.value ? ' is-on' : ''}`}
            onClick={() => chooseFishMode(option.value)}
          >
            <b>{option.label}</b>
            <span className="small faint">{option.desc}</span>
          </button>
        ))}
      </div>
      <p className="pane__hint">
        它会在你空闲时自己动一动、说句话；喂白米饭、拖动换位、长按摸头这些互动一直可用。切换立刻生效。
      </p>

      <h3 className="pane__title pane__title--spaced">动效</h3>
      <button
        type="button"
        role="switch"
        aria-checked={appearance.motionEnabled}
        className={`switchrow${appearance.motionEnabled ? ' is-on' : ''}`}
        onClick={() => patch({ motionEnabled: !appearance.motionEnabled })}
      >
        <span className="switchrow__text">
          <b>界面动效与角色动作</b>
          <span className="small faint">关闭后减少过渡与动画，适合长时间专注或低性能设备</span>
        </span>
        <span className="switchrow__track" aria-hidden="true">
          <span className="switchrow__thumb" />
        </span>
      </button>
    </div>
  )
}

// ————————————————— 高级 —————————————————

export function AdvancedPane({
  metrics,
  onWorkspaceSwitched,
  sessionId,
}: {
  metrics: Metrics | null
  onWorkspaceSwitched: () => void
  sessionId?: string | null
}) {
  return (
    <div className="pane">
      <WorkspaceSection onSwitched={onWorkspaceSwitched} />

      <h3 className="pane__title pane__title--spaced">运行统计</h3>
      {metrics ? (
        <div className="stats stats--pane" aria-label="本轮统计">
          <span className="stat-chip">
            <b>{metrics.steps}</b> 步
          </span>
          <span className="stat-chip">
            <b>{metrics.tool_calls}</b> 工具
          </span>
          <span className="stat-chip">
            <b>{metrics.usage.input_tokens + metrics.usage.output_tokens}</b> tokens
          </span>
        </div>
      ) : (
        <p className="pane__hint">还没有运行记录；发起一轮对话后，这里显示步数、工具调用与 token。</p>
      )}

      <h3 className="pane__title pane__title--spaced">工具与技能清单</h3>
      <ToolSection key={sessionId ?? 'none'} sessionId={sessionId} />
      <SkillSection />
    </div>
  )
}

function WorkspaceSection({ onSwitched }: { onSwitched: () => void }) {
  const [view, setView] = useState<WorkspacesView | null>(null)
  const [busy, setBusy] = useState<string | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [notice, setNotice] = useState('')

  const load = useCallback(() => {
    api
      .workspaces()
      .then(setView)
      .catch((exc: unknown) => setError(message(exc)))
  }, [])

  useEffect(load, [load])

  const choose = async (path: string, name: string) => {
    if (busy) return
    setBusy(path)
    setError(null)
    setNotice('')
    try {
      await api.switchWorkspace(path)
      setNotice(`已切换到「${name}」`)
      load()
      onSwitched()
    } catch (exc: unknown) {
      setError(message(exc))
    } finally {
      setBusy(null)
    }
  }

  return (
    <>
      <div className="pane__head">
        <h3 className="pane__title">工作区</h3>
        <span className="small faint mono">{view?.current ?? ''}</span>
      </div>
      {!view && !error ? <div className="small faint">读取中…</div> : null}
      <div className="ws-list">
        {view?.options.map((item) => (
          <div className={`ws-row${item.current ? ' is-current' : ''}`} key={item.path}>
            <div className="ws-row__text">
              <span className="ws-row__name">
                {item.name}
                {item.current && <span className="badge badge--ok">当前</span>}
                {!item.exists && <span className="badge badge--unknown">不可用</span>}
              </span>
              <span className="ws-row__path">{item.path}</span>
            </div>
            {!item.current && (
              <button
                type="button"
                className="btn btn--ghost btn--tiny"
                disabled={!item.exists || busy !== null}
                onClick={() => void choose(item.path, item.name)}
              >
                {busy === item.path ? '切换中…' : '切换'}
              </button>
            )}
          </div>
        ))}
        {view?.options.length === 0 && <div className="small faint">没有可用工作区</div>}
      </div>
      {notice ? <div className="small settings__notice">{notice}</div> : null}
      {error ? <div className="small cap__error">{error}</div> : null}
      <p className="pane__hint">在 .env 的 UA_WORKSPACES 里添加目录。切换后文件预览会关闭，下一次打开按新工作区读取。</p>
    </>
  )
}

function ToolSection({ sessionId }: { sessionId?: string | null }) {
  const [open, setOpen] = useState(false)
  const [tools, setTools] = useState<ToolInfo[] | null>(null)
  const [error, setError] = useState<string | null>(null)

  useEffect(() => {
    if (!open || tools !== null) return
    let alive = true
    api
      .tools(sessionId ?? undefined)
      .then((list) => {
        if (alive) setTools(list)
      })
      .catch((exc: unknown) => {
        if (alive) setError(message(exc))
      })
    return () => {
      alive = false
    }
  }, [open, tools, sessionId])

  return (
    <details className="adv__fold" onToggle={(event) => setOpen(event.currentTarget.open)}>
      <summary>
        工具清单
        <span className="faint small">{tools ? ` · 共 ${tools.length} 个` : ''}</span>
      </summary>
      <div className="adv__cards">
        {error ? <div className="small cap__error">{error}</div> : null}
        {!tools && !error ? <div className="small faint">展开后读取…</div> : null}
        {tools && (
          <p className="small faint">
            工具态六栏只读后端字段，缺字段显示 unknown（不按来源/风险推断）；未打开会话时 invoked=unknown。
          </p>
        )}
        {tools?.map((tool) => (
          <div className="card" key={tool.name}>
            <div className="card__title">
              <span className="mono">{tool.name}</span>
              <span className={`badge badge--${tool.danger}`}>{tool.danger}</span>
            </div>
            <div className="card__desc">{tool.description}</div>
            {tool.source && tool.source !== 'builtin' && (
              <div className="card__tags">
                <span className="tag">{tool.source}</span>
              </div>
            )}
            <div className="card__tags tool-state">
              {TOOL_STATE_KEYS.map((key) => (
                <span
                  className="tag"
                  key={key}
                  title={`${TOOL_STATE_LABELS[key]}：后端字段，缺失显示 unknown`}
                >
                  {TOOL_STATE_LABELS[key]}：{readToolState(tool, key)}
                </span>
              ))}
            </div>
          </div>
        ))}
      </div>
    </details>
  )
}

function SkillSection() {
  const [open, setOpen] = useState(false)
  const [skills, setSkills] = useState<SkillInfo[] | null>(null)
  const [skillErrors, setSkillErrors] = useState<SkillError[]>([])
  const [error, setError] = useState<string | null>(null)

  useEffect(() => {
    if (!open || skills !== null) return
    let alive = true
    Promise.all([api.skills(), api.skillErrors().catch(() => [] as SkillError[])])
      .then(([list, broken]) => {
        if (!alive) return
        setSkills(list)
        setSkillErrors(broken)
      })
      .catch((exc: unknown) => {
        if (alive) setError(message(exc))
      })
    return () => {
      alive = false
    }
  }, [open, skills])

  return (
    <details className="adv__fold" onToggle={(event) => setOpen(event.currentTarget.open)}>
      <summary>
        技能清单
        <span className="faint small">
          {skills ? ` · ${skills.length} 个` : ''}
          {skillErrors.length > 0 ? ` · ${skillErrors.length} 个加载失败` : ''}
        </span>
      </summary>
      <div className="adv__cards">
        {error ? <div className="small cap__error">{error}</div> : null}
        {!skills && !error ? <div className="small faint">展开后读取…</div> : null}
        {skillErrors.map((broken) => (
          <div className="card card--warn" key={`${broken.path}-${broken.message}`}>
            <div className="card__title">
              <Icon name="alert" size={14} />
              <span>技能加载失败（已跳过）</span>
            </div>
            <div className="card__desc">{broken.message}</div>
            <div className="card__tags">
              <span className="tag mono">{broken.path}</span>
            </div>
          </div>
        ))}
        {skills?.length === 0 ? (
          <div className="small faint">
            还没有技能。在 <span className="mono">.ua/skills/&lt;name&gt;/SKILL.md</span>{' '}
            放一份说明，它会按 <span className="mono">when</span> 关键词自动激活。
          </div>
        ) : null}
        {skills?.map((skill) => (
          <div className="card" key={skill.name}>
            <div className="card__title">
              <span className="status-dot status-dot--ok" />
              <span>{skill.name}</span>
            </div>
            <div className="card__desc">{skill.description}</div>
            <div className="card__tags">
              {skill.when.map((keyword) => (
                <span className="tag" key={keyword}>
                  {keyword}
                </span>
              ))}
              {skill.tools.map((tool) => (
                <span className="tag" key={tool} style={{ opacity: 0.7 }}>
                  🔧 {tool}
                </span>
              ))}
            </div>
          </div>
        ))}
      </div>
    </details>
  )
}

function shortTime(iso: string | null): string {
  if (!iso) return ''
  const date = new Date(iso)
  if (Number.isNaN(date.getTime())) return ''
  return `${date.getMonth() + 1}-${date.getDate()} ${String(date.getHours()).padStart(2, '0')}:${String(date.getMinutes()).padStart(2, '0')}`
}

function message(err: unknown): string {
  return err instanceof ApiError ? err.message : err instanceof Error ? err.message : String(err)
}
