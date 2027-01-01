import { useCallback, useEffect, useLayoutEffect, useRef, useState } from 'react'

import { api, errorText } from '../../core/api/client'
import type {
  Metrics,
  ModelProfileInput,
  ModelProfileView,
  ModelsView,
  ModelTestResult,
  SettingsView,
  TokenGuardView,
  ToolInfo,
  UpdateStatusView,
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
import { formatClock } from '../../shared/format'
import { Icon } from '../../shared/Icon'
import { Modal } from '../../shared/Modal'
import { loadSkillsBundle, type SkillsBundle } from '../../shared/skills'
import { SwitchRow } from '../../shared/SwitchRow'
import { ToolStateTags } from '../../shared/ToolStateTags'
import { useEscape } from '../../shared/useDismiss'
import { useLazyFetch } from '../../shared/useLazyFetch'
import { useNarrow } from '../../shared/useNarrow'
import {
  FISH_MODE_OPTIONS,
  readFishMode,
  writeFishMode,
  type FishMode,
} from '../../avatar/fishBrain'
import { EnvVarsSection } from './EnvVarsSection'
import { SETTINGS_TABS, type SettingsTab } from './settingsTabs'

export type { SettingsTab } from './settingsTabs'

const DIALOG_TABS = SETTINGS_TABS.filter(
  (item) => item.key !== 'memory' && item.key !== 'device' && item.key !== 'diag',
)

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
  const tabs = narrow
    ? DIALOG_TABS.filter((item) => item.key === 'model' || item.key === 'look')
    : DIALOG_TABS
  const active = tabs.some((item) => item.key === tab) ? tab : 'model'

  useEscape(true, onClose)

  return (
    <Modal
      onClose={onClose}
      label="设置"
      className={`dialog--settings${narrow ? ' dialog--narrow' : ''}`}
      escapeClosable={false}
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
    </Modal>
  )
}

// ————————————————— 模型与额度 —————————————————

/** 新增 / 编辑弹层的表单草稿：数字按字符串收，提交前统一校验。 */
interface ModelDraft {
  name: string
  provider: string
  base_url: string
  model: string
  api_key: string
  session_header: string
  usage_schema: 'openai' | 'anthropic'
  timeout: string
  max_tokens: string
  images: boolean
  context_window: string
  max_output_tokens: string
  safety_margin_tokens: string
  reasoning_effort: string
  temperature: string
}

/** 常见 provider 标签（只是输入建议；后端把它当类型标签随档案保存）。 */
const MODEL_PROVIDERS = [
  'openai_compat',
  'anthropic_compat',
  'openai',
  'anthropic',
  'deepseek',
  'opencode-go',
  'ollama',
]

function modelDraft(profile: ModelProfileView | null): ModelDraft {
  return {
    name: profile?.name ?? '',
    provider: profile?.provider ?? 'openai_compat',
    base_url: profile?.base_url ?? '',
    model: profile?.model ?? '',
    api_key: '',
    session_header: profile?.session_header ?? '',
    usage_schema: profile?.usage_schema === 'anthropic' ? 'anthropic' : 'openai',
    timeout: String(profile?.timeout ?? 120),
    max_tokens: String(profile?.max_tokens ?? 2048),
    images: profile?.images ?? false,
    context_window: profile && profile.context_window > 0 ? String(profile.context_window) : '',
    max_output_tokens:
      profile && profile.max_output_tokens > 0 ? String(profile.max_output_tokens) : '',
    safety_margin_tokens:
      profile && profile.safety_margin_tokens > 0 ? String(profile.safety_margin_tokens) : '',
    reasoning_effort: profile?.reasoning_effort ?? '',
    temperature: profile?.temperature == null ? '' : String(profile.temperature),
  }
}

function nonNegIntText(raw: string): number | null {
  const text = raw.trim()
  if (text === '') return 0
  const value = Number(text)
  return Number.isInteger(value) && value >= 0 ? value : null
}

/** 把草稿校验成提交体；不合法时只回一句人能看懂的原因。 */
function buildModelPayload(
  draft: ModelDraft,
  editing: ModelProfileView | null,
): { payload: ModelProfileInput } | { error: string } {
  const name = draft.name.trim()
  const baseUrl = draft.base_url.trim()
  const model = draft.model.trim()
  if (!name || !baseUrl || !model) return { error: '显示名称、Base URL、模型名都不能为空' }
  const timeout = Number(draft.timeout.trim() || '120')
  if (!Number.isFinite(timeout) || timeout <= 0) {
    return { error: '超时必须是大于 0 的数字（秒）' }
  }
  const maxTokens = Number(draft.max_tokens.trim() || '2048')
  if (!Number.isInteger(maxTokens) || maxTokens < 1) {
    return { error: '最大输出 tokens 必须是不小于 1 的整数' }
  }
  const contextWindow = nonNegIntText(draft.context_window)
  if (contextWindow === null) return { error: '上下文窗口必须是非负整数（0 或留空 = 未声明）' }
  const maxOutput = nonNegIntText(draft.max_output_tokens)
  if (maxOutput === null) return { error: '输出预留必须是非负整数（0 或留空 = 沿用最大输出）' }
  const safetyMargin = nonNegIntText(draft.safety_margin_tokens)
  if (safetyMargin === null) return { error: '安全余量必须是非负整数（0 或留空 = 自动 5%）' }
  const payload: ModelProfileInput = {
    name,
    provider: draft.provider.trim() || 'openai_compat',
    base_url: baseUrl,
    model,
    session_header: draft.session_header.trim(),
    usage_schema: draft.usage_schema,
    timeout,
    max_tokens: maxTokens,
    images: draft.images,
    context_window: contextWindow,
    max_output_tokens: maxOutput,
    safety_margin_tokens: safetyMargin,
    reasoning_effort: draft.reasoning_effort.trim(),
  }
  const temp = draft.temperature.trim()
  if (temp !== '') {
    const value = Number(temp)
    if (!Number.isFinite(value) || value < 0 || value > 2) {
      return { error: '温度需在 0 到 2 之间（留空 = 用接口默认）' }
    }
    payload.temperature = value
  }
  const key = draft.api_key.trim()
  if (key !== '') payload.api_key = key
  // 编辑时密钥留空 = 不改（GET 只回掩码，把掩码写回去等于把密钥毁掉）；
  // 新增时留空 = 明确无鉴权（本地网关）。
  else if (editing === null) payload.api_key = ''
  return { payload }
}

interface TestOutcome {
  ok: boolean
  text: string
}

function describeTest(res: ModelTestResult): TestOutcome {
  if (res.ok) {
    return {
      ok: true,
      text: `连接正常 · ${res.latency_ms}ms${res.reply ? ` · 回复「${res.reply}」` : ''}`,
    }
  }
  return { ok: false, text: `连接失败：${res.error ?? '未知错误'}` }
}

/**
 * 模型与额度：多模型档案列表（增删改 + 测试连接）+ 默认 / 辅助任务模型选择 + 上下文保护 + 用量。
 *
 * 所有写操作走 `/models*`（先校验、热替换运行时、再原子落盘）；模型切换对下一轮生效，
 * 正在跑的这一轮不被打断。密钥只回显前缀，编辑时留空表示不改。
 */
export function ModelPane({ readOnly }: { readOnly: boolean }) {
  const [catalog, setCatalog] = useState<ModelsView | null>(null)
  const [settings, setSettings] = useState<SettingsView | null>(null)
  const [usage, setUsage] = useState<UsageView | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [notice, setNotice] = useState('')
  const [busy, setBusy] = useState<string | null>(null)
  const [testing, setTesting] = useState<string | null>(null)
  const [results, setResults] = useState<Record<string, TestOutcome>>({})
  const [editing, setEditing] = useState<{ profile: ModelProfileView | null; seq: number } | null>(
    null,
  )
  const [confirmDelete, setConfirmDelete] = useState<string | null>(null)

  useEffect(() => {
    let alive = true
    Promise.all([api.models(), api.usage(), api.settings()])
      .then(([nextCatalog, nextUsage, nextSettings]) => {
        if (!alive) return
        setCatalog(nextCatalog)
        setUsage(nextUsage)
        setSettings(nextSettings)
      })
      .catch((exc: unknown) => {
        if (alive) setError(errorText(exc))
      })
    return () => {
      alive = false
    }
  }, [])

  const refreshSettings = useCallback(async () => {
    try {
      setSettings(await api.settings())
    } catch {
      // 设置视图刷新失败不覆盖已成功的模型保存结果；下次进入设置页会重新读。
    }
  }, [])

  async function refreshUsage() {
    try {
      setUsage(await api.usage())
    } catch (exc: unknown) {
      setError(errorText(exc))
    }
  }

  async function setPreference(patch: { default_id?: string; aux_id?: string | null }) {
    if (busy) return
    setBusy('pref')
    setError(null)
    setNotice('')
    try {
      const next = await api.setModelPreferences(patch)
      setCatalog(next)
      void refreshSettings()
      setNotice(patch.default_id ? '已切换默认模型，下一轮对话生效' : '已更新辅助任务模型，下一轮生效')
    } catch (exc: unknown) {
      setError(errorText(exc))
    } finally {
      setBusy(null)
    }
  }

  async function runTest(id: string) {
    if (testing) return
    setTesting(id)
    setError(null)
    setResults((prev) => {
      const next = { ...prev }
      delete next[id]
      return next
    })
    try {
      const res = await api.testModel(id)
      setResults((prev) => ({ ...prev, [id]: describeTest(res) }))
    } catch (exc: unknown) {
      setResults((prev) => ({ ...prev, [id]: { ok: false, text: `测试失败：${errorText(exc)}` } }))
    } finally {
      setTesting(null)
    }
  }

  async function remove(id: string) {
    if (busy) return
    setBusy(id)
    setError(null)
    setNotice('')
    try {
      const next = await api.deleteModel(id)
      setCatalog(next)
      setConfirmDelete(null)
      void refreshSettings()
      setNotice('已删除模型')
    } catch (exc: unknown) {
      setError(errorText(exc))
    } finally {
      setBusy(null)
    }
  }

  function handleSaved(next: ModelsView, savedId: string, keepOpen: boolean) {
    setCatalog(next)
    void refreshSettings()
    setNotice('已保存，下一轮对话生效')
    if (!keepOpen) {
      setEditing(null)
      return
    }
    if (savedId) {
      // 新建后保持弹层打开：把编辑目标换成刚保存的档案，第二次保存走 PATCH 而不是再建一条。
      setEditing((prev) =>
        prev
          ? { ...prev, profile: next.models.find((item) => item.id === savedId) ?? prev.profile }
          : prev,
      )
    }
  }

  const remote = usage?.remote
  const models = catalog?.models ?? []

  if (readOnly) {
    return (
      <div className="pane">
        <h3 className="pane__title">
          模型 <span className="pane__tag">只读</span>
        </h3>
        {error ? (
          <div className="small cap__error">{error}</div>
        ) : !catalog ? (
          <div className="small faint">读取中…</div>
        ) : models.length === 0 ? (
          <div className="small faint">还没有配置模型。</div>
        ) : (
          <div className="modellist">
            {models.map((item) => (
              <div className="modelrow modelrow--static" key={item.id}>
                <div className="modelrow__glyph" aria-hidden="true">
                  {(item.name.trim()[0] ?? 'M').toUpperCase()}
                </div>
                <div className="modelrow__main">
                  <div className="modelrow__name">
                    <b>{item.name}</b>
                    {item.is_default && <span className="badge badge--ok">默认</span>}
                    {item.is_aux && <span className="badge badge--unknown">辅助</span>}
                  </div>
                  <div className="modelrow__meta">
                    <span className="tag">{item.provider}</span>
                    <span className="mono">{item.model}</span>
                  </div>
                </div>
              </div>
            ))}
          </div>
        )}
        <p className="pane__hint">
          手机上不提供修改模型，避免误触；要添加、编辑或切换模型请到桌面端。
        </p>
        <UsageBlocks usage={usage} remote={remote} />
      </div>
    )
  }

  return (
    <div className="pane">
      <div className="pane__head">
        <h3 className="pane__title">自定义模型</h3>
        {catalog?.path ? <span className="small faint mono">{catalog.path}</span> : null}
        <div className="grow" />
        <button type="button" className="btn btn--ghost btn--tiny" onClick={() => void refreshUsage()}>
          刷新用量
        </button>
        <button
          type="button"
          className="btn btn--primary btn--tiny"
          disabled={!catalog}
          onClick={() => setEditing({ profile: null, seq: Date.now() })}
        >
          <Icon name="plus" size={13} />
          添加模型
        </button>
      </div>

      {error ? <div className="small cap__error">{error}</div> : null}

      {!catalog && !error ? (
        <div className="small faint">读取中…</div>
      ) : models.length === 0 ? (
        <div className="small faint">还没有配置模型，点「添加模型」新建一条。</div>
      ) : (
        <div className="modellist" aria-label="自定义模型列表">
          {models.map((item) => {
            const result = results[item.id]
            return (
              <div
                className={`modelrow${item.is_default ? ' is-default' : ''}`}
                key={item.id}
                data-model-id={item.id}
              >
                <div className="modelrow__glyph" aria-hidden="true">
                  {(item.name.trim()[0] ?? 'M').toUpperCase()}
                </div>
                <div className="modelrow__main">
                  <div className="modelrow__name">
                    <b>{item.name}</b>
                    {item.is_default && <span className="badge badge--ok">默认</span>}
                    {item.is_aux && <span className="badge badge--unknown">辅助</span>}
                  </div>
                  <div className="modelrow__meta">
                    <span className="tag">{item.provider}</span>
                    <span className="mono">{item.model}</span>
                  </div>
                  <div className="modelrow__url mono" title={item.base_url}>
                    {item.base_url}
                  </div>
                  {result ? (
                    <div
                      className={`modelrow__test ${result.ok ? 'is-ok' : 'is-fail'}`}
                      role="status"
                    >
                      {result.ok ? <Icon name="check" size={12} /> : <Icon name="alert" size={12} />}
                      <span>{result.text}</span>
                    </div>
                  ) : null}
                  {confirmDelete === item.id ? (
                    <div className="modelrow__confirm" role="alert">
                      <span>确定删除「{item.name}」？</span>
                      <button
                        type="button"
                        className="btn btn--danger btn--tiny"
                        disabled={busy !== null}
                        onClick={() => void remove(item.id)}
                      >
                        {busy === item.id ? '删除中…' : '确认删除'}
                      </button>
                      <button
                        type="button"
                        className="btn btn--ghost btn--tiny"
                        disabled={busy !== null}
                        onClick={() => setConfirmDelete(null)}
                      >
                        取消
                      </button>
                    </div>
                  ) : null}
                </div>
                <div className="modelrow__actions">
                  <button
                    type="button"
                    className="icon-btn"
                    title="测试连接：发一次最小补全请求验证这条档案能连上"
                    aria-label={`测试连接 ${item.name}`}
                    disabled={testing !== null}
                    onClick={() => void runTest(item.id)}
                  >
                    {testing === item.id ? (
                      <Icon name="loader" size={15} />
                    ) : (
                      <Icon name="zap" size={15} />
                    )}
                  </button>
                  <button
                    type="button"
                    className="icon-btn"
                    title="编辑模型"
                    aria-label={`编辑 ${item.name}`}
                    onClick={() => setEditing({ profile: item, seq: Date.now() })}
                  >
                    <Icon name="pencil" size={15} />
                  </button>
                  <button
                    type="button"
                    className="icon-btn icon-btn--danger"
                    title={
                      item.is_default ? '默认模型不能删除，请先切换默认模型' : '删除模型'
                    }
                    aria-label={`删除 ${item.name}`}
                    disabled={item.is_default || busy !== null}
                    onClick={() => setConfirmDelete(item.id)}
                  >
                    <Icon name="trash" size={15} />
                  </button>
                </div>
              </div>
            )
          })}
        </div>
      )}

      {catalog && models.length > 0 ? (
        <>
          <div className="modelprefs">
            <label className="field">
              <span className="field__label">默认模型</span>
              <select
                className="field__input"
                aria-label="默认模型"
                value={catalog.default_id ?? ''}
                disabled={busy !== null}
                onChange={(event) => void setPreference({ default_id: event.target.value })}
              >
                {models.map((item) => (
                  <option key={item.id} value={item.id}>
                    {item.name}（{item.model}）
                  </option>
                ))}
              </select>
            </label>
            <label className="field">
              <span className="field__label">辅助任务模型（标题、摘要、记忆抽取等后台小任务）</span>
              <select
                className="field__input"
                aria-label="辅助任务模型"
                value={catalog.aux_id ?? ''}
                disabled={busy !== null}
                onChange={(event) =>
                  void setPreference({ aux_id: event.target.value ? event.target.value : null })
                }
              >
                <option value="">跟随默认模型</option>
                {models.map((item) => (
                  <option key={item.id} value={item.id}>
                    {item.name}（{item.model}）
                  </option>
                ))}
              </select>
            </label>
          </div>
          <p className="pane__hint">
            会话没有单独指定模型时使用默认模型；辅助任务模型留空则跟随默认模型。切换后下一轮对话生效，
            正在跑的这一轮不会被打断；每个会话也可以在输入框下方单独切换模型。
          </p>
        </>
      ) : null}

      {notice ? <div className="small settings__notice">{notice}</div> : null}

      {settings?.token_guard && <TokenGuardCard guard={settings.token_guard} />}

      <UsageBlocks usage={usage} remote={remote} />

      <EnvVarsSection readOnly={readOnly} />

      {editing ? (
        <ModelEditor
          key={editing.seq}
          profile={editing.profile}
          existingIds={models.map((item) => item.id)}
          onClose={() => setEditing(null)}
          onSaved={handleSaved}
        />
      ) : null}
    </div>
  )
}

/** 添加 / 编辑模型弹层：保存即生效；「保存并测试」会先保存再对刚保存的档案测一次连接。 */
function ModelEditor({
  profile,
  existingIds,
  onClose,
  onSaved,
}: {
  profile: ModelProfileView | null
  existingIds: string[]
  onClose: () => void
  onSaved: (next: ModelsView, savedId: string, keepOpen: boolean) => void
}) {
  const [draft, setDraft] = useState<ModelDraft>(() => modelDraft(profile))
  const [busy, setBusy] = useState(false)
  const [testing, setTesting] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [notice, setNotice] = useState('')
  const [result, setResult] = useState<TestOutcome | null>(null)

  const set = <K extends keyof ModelDraft>(key: K, value: ModelDraft[K]) => {
    setDraft((prev) => ({ ...prev, [key]: value }))
    setNotice('')
    setError(null)
  }

  async function save(alsoTest: boolean) {
    if (busy || testing) return
    const built = buildModelPayload(draft, profile)
    if ('error' in built) {
      setError(built.error)
      return
    }
    setBusy(true)
    setError(null)
    setNotice('')
    setResult(null)
    try {
      let next: ModelsView
      let savedId: string
      if (profile) {
        next = await api.patchModel(profile.id, built.payload)
        savedId = profile.id
      } else {
        next = await api.createModel(built.payload)
        const created = next.models.find((item) => !existingIds.includes(item.id))
        savedId = created?.id ?? ''
      }
      onSaved(next, savedId, alsoTest)
      if (!alsoTest) {
        if (!profile) onClose()
        return
      }
      if (!savedId) {
        setNotice('已保存；未定位到新模型，未能自动测试连接')
        return
      }
      setTesting(true)
      try {
        setResult(describeTest(await api.testModel(savedId)))
      } catch (exc: unknown) {
        setResult({ ok: false, text: `测试失败：${errorText(exc)}` })
      } finally {
        setTesting(false)
      }
    } catch (exc: unknown) {
      setError(errorText(exc))
    } finally {
      setBusy(false)
    }
  }

  const working = busy || testing

  return (
    <div
      className="backdrop"
      onClick={() => {
        if (!working) onClose()
      }}
    >
      <div
        className="dialog dialog--model"
        role="dialog"
        aria-modal="true"
        aria-label={profile ? `编辑模型 ${profile.name}` : '添加模型'}
        onClick={(event) => event.stopPropagation()}
      >
        <div className="dialog__head dialog__head--row">
          <div className="dialog__title">
            {profile ? '编辑模型' : '添加模型'}
            <span className="faint small">保存即生效 · 密钥只回显前缀</span>
          </div>
          <button
            type="button"
            className="icon-btn"
            onClick={onClose}
            disabled={working}
            aria-label="关闭"
            title="关闭（Esc）"
          >
            <Icon name="x" size={16} />
          </button>
        </div>

        <div className="dialog__body modeldlg__body">
          <div className="settings__grid">
            <label className="field">
              <span className="field__label">显示名称</span>
              <input
                className="field__input"
                value={draft.name}
                placeholder="例如 DeepSeek V3.2"
                onChange={(event) => set('name', event.target.value)}
                autoFocus
              />
            </label>
            <label className="field">
              <span className="field__label">模型名</span>
              <input
                className="field__input"
                value={draft.model}
                placeholder="例如 deepseek-chat"
                onChange={(event) => set('model', event.target.value)}
              />
            </label>
            <label className="field field--wide">
              <span className="field__label">Base URL</span>
              <input
                className="field__input mono"
                value={draft.base_url}
                placeholder="https://api.deepseek.com/v1"
                onChange={(event) => set('base_url', event.target.value)}
              />
            </label>
            <label className="field">
              <span className="field__label">类型（provider 标签）</span>
              <input
                className="field__input"
                value={draft.provider}
                list="ua-model-providers"
                placeholder="openai_compat"
                onChange={(event) => set('provider', event.target.value)}
              />
              <datalist id="ua-model-providers">
                {MODEL_PROVIDERS.map((name) => (
                  <option key={name} value={name} />
                ))}
              </datalist>
            </label>
            <label className="field">
              <span className="field__label">
                API Key
                {profile?.api_key_set
                  ? `（已设置 ${profile.api_key_masked}，留空不改）`
                  : '（留空 = 无鉴权）'}
              </span>
              <input
                className="field__input"
                type="password"
                autoComplete="off"
                value={draft.api_key}
                placeholder={profile?.api_key_set ? profile.api_key_masked : 'sk-…'}
                onChange={(event) => set('api_key', event.target.value)}
              />
            </label>
          </div>

          <details className="adv__fold modeldlg__adv">
            <summary>
              高级设置
              <span className="faint small">上下文窗口、超时、用量协议、推理强度</span>
            </summary>
            <div className="settings__grid modeldlg__advgrid">
              <label className="field">
                <span className="field__label">会话头</span>
                <input
                  className="field__input"
                  value={draft.session_header}
                  placeholder="无则留空"
                  onChange={(event) => set('session_header', event.target.value)}
                />
              </label>
              <label className="field">
                <span className="field__label">用量协议</span>
                <select
                  className="field__input"
                  value={draft.usage_schema}
                  onChange={(event) =>
                    set(
                      'usage_schema',
                      event.target.value === 'anthropic' ? 'anthropic' : 'openai',
                    )
                  }
                >
                  <option value="openai">openai（兼容接口）</option>
                  <option value="anthropic">anthropic</option>
                </select>
              </label>
              <label className="field">
                <span className="field__label">超时 / 秒</span>
                <input
                  className="field__input"
                  type="number"
                  min="1"
                  value={draft.timeout}
                  onChange={(event) => set('timeout', event.target.value)}
                />
              </label>
              <label className="field">
                <span className="field__label">最大输出 / tokens</span>
                <input
                  className="field__input"
                  type="number"
                  min="1"
                  value={draft.max_tokens}
                  onChange={(event) => set('max_tokens', event.target.value)}
                />
              </label>
              <label className="field">
                <span className="field__label">上下文窗口 / tokens（0 或留空 = 未声明）</span>
                <input
                  className="field__input"
                  type="number"
                  min="0"
                  value={draft.context_window}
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
                  value={draft.max_output_tokens}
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
                  value={draft.safety_margin_tokens}
                  placeholder="例如 4000"
                  onChange={(event) => set('safety_margin_tokens', event.target.value)}
                />
              </label>
              <label className="field">
                <span className="field__label">推理强度（留空 = 不传）</span>
                <input
                  className="field__input"
                  value={draft.reasoning_effort}
                  placeholder="low / medium / high"
                  onChange={(event) => set('reasoning_effort', event.target.value)}
                />
              </label>
              <label className="field">
                <span className="field__label">温度（0–2，留空 = 用接口默认）</span>
                <input
                  className="field__input"
                  type="number"
                  min="0"
                  max="2"
                  step="0.1"
                  value={draft.temperature}
                  placeholder="例如 0.7"
                  onChange={(event) => set('temperature', event.target.value)}
                />
              </label>
              <label className="field field--check">
                <span className="field__label">输入能力</span>
                <span className="modeldlg__check">
                  <input
                    type="checkbox"
                    checked={draft.images}
                    onChange={(event) => set('images', event.target.checked)}
                  />
                  <span>支持图片输入</span>
                </span>
              </label>
            </div>
          </details>

          {result ? (
            <div className={`modeldlg__result ${result.ok ? 'is-ok' : 'is-fail'}`} role="status">
              {result.ok ? <Icon name="check" size={13} /> : <Icon name="alert" size={13} />}
              <span>{result.text}</span>
            </div>
          ) : null}
          {notice ? <div className="small settings__notice">{notice}</div> : null}
          {error ? <div className="small cap__error">{error}</div> : null}
        </div>

        <div className="dialog__foot">
          <span className="small faint grow">
            {profile ? '名称、地址、模型与参数改动保存后下一轮生效。' : '新建后可在列表里点 ⚡ 随时测试连接。'}
          </span>
          <button type="button" className="btn btn--ghost" disabled={working} onClick={onClose}>
            取消
          </button>
          <button
            type="button"
            className="btn btn--ghost"
            disabled={working}
            onClick={() => void save(true)}
          >
            {testing ? '测试中…' : '保存并测试'}
          </button>
          <button
            type="button"
            className="btn btn--primary"
            disabled={working}
            onClick={() => void save(false)}
          >
            {busy ? '保存中…' : '保存'}
          </button>
        </div>
      </div>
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
                {window.resets_at
                  ? ` · ${formatClock(window.resets_at, { monthDay: true, withSeconds: false, empty: '' })} 重置`
                  : ''}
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
const MIB = 1024 * 1024

function mibText(bytes: number): string {
  const mib = bytes / MIB
  return Number.isInteger(mib) ? String(mib) : String(Number(mib.toFixed(2)))
}

/**
 * 设置 › 能力与工具组 › 媒体读取上限（read_image / read_video）。
 *
 * 两个视频键（UA_MEDIA_MAX_VIDEO_BYTES / UA_MEDIA_MAX_VIDEO_FRAMES）与图片上限
 * 一起编辑：保存走 PATCH /settings，后端写 .env 并立即重建两个工具定义，
 * 下一轮对话生效、不用重启。表单单位是 MiB，提交时换算成字节。
 */
export function MediaLimitsSection() {
  const [loading, setLoading] = useState(true)
  const [imageMiB, setImageMiB] = useState('5')
  const [videoMiB, setVideoMiB] = useState('100')
  const [frames, setFrames] = useState('6')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [notice, setNotice] = useState('')

  const apply = (view: SettingsView) => {
    setImageMiB(mibText(view.media_max_image_bytes))
    setVideoMiB(mibText(view.media_max_video_bytes))
    setFrames(String(view.media_max_video_frames))
  }

  useEffect(() => {
    let alive = true
    api
      .settings()
      .then((view) => {
        if (alive) apply(view)
      })
      .catch((exc: unknown) => {
        if (alive) setError(errorText(exc))
      })
      .finally(() => {
        if (alive) setLoading(false)
      })
    return () => {
      alive = false
    }
  }, [])

  async function save() {
    if (busy) return
    setError(null)
    setNotice('')
    const image = Number(imageMiB)
    const video = Number(videoMiB)
    const frameCount = Number(frames)
    if (!Number.isFinite(image) || image <= 0) {
      setError('图片上限必须是大于 0 的数字（MiB）')
      return
    }
    if (!Number.isFinite(video) || video <= 0) {
      setError('视频上限必须是大于 0 的数字（MiB）')
      return
    }
    if (!Number.isInteger(frameCount) || frameCount < 1 || frameCount > 12) {
      setError('默认抽帧数必须是 1–12 的整数')
      return
    }
    setBusy(true)
    try {
      const view = await api.patchSettings({
        media_max_image_bytes: Math.round(image * MIB),
        media_max_video_bytes: Math.round(video * MIB),
        media_max_video_frames: frameCount,
      })
      apply(view)
      setNotice('已保存，下一轮对话生效')
    } catch (exc: unknown) {
      setError(errorText(exc))
    } finally {
      setBusy(false)
    }
  }

  return (
    <section className="cap-media" aria-label="媒体读取上限">
      <div className="pane__head">
        <h3 className="pane__title">媒体读取上限</h3>
        <span className="small faint mono">read_image / read_video</span>
      </div>
      <p className="pane__hint">
        单张图片与单个视频的大小上限，以及 read_video 默认抽多少帧。保存后写入 .env，
        下一轮对话生效。视频抽帧需要本机安装 ffmpeg。
      </p>
      {loading ? (
        <div className="small faint">读取中…</div>
      ) : (
        <div className="cap-media__grid">
          <label className="field">
            <span className="field__label">图片单张上限（MiB）</span>
            <input
              className="field__input"
              type="number"
              min={0.1}
              step={0.5}
              value={imageMiB}
              onChange={(event) => setImageMiB(event.target.value)}
            />
          </label>
          <label className="field">
            <span className="field__label">视频单文件上限（MiB）</span>
            <input
              className="field__input"
              type="number"
              min={1}
              step={1}
              value={videoMiB}
              onChange={(event) => setVideoMiB(event.target.value)}
            />
          </label>
          <label className="field">
            <span className="field__label">默认抽帧数（1–12）</span>
            <input
              className="field__input"
              type="number"
              min={1}
              max={12}
              step={1}
              value={frames}
              onChange={(event) => setFrames(event.target.value)}
            />
          </label>
        </div>
      )}
      <div className="cap-media__actions">
        <button
          type="button"
          className="btn btn--primary btn--tiny"
          disabled={busy || loading}
          onClick={() => void save()}
        >
          {busy ? '保存中…' : '保存媒体上限'}
        </button>
        {notice ? <span className="small settings__notice">{notice}</span> : null}
      </div>
      {error !== null ? <div className="small cap__error">{error}</div> : null}
    </section>
  )
}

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
        if (alive) setError(errorText(exc))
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
      setError(errorText(exc))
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

      <MediaLimitsSection />

      <p className="pane__hint pane__hint--last">
        开关只决定模型能不能看到这组工具，不会断开后台连接。它也不等于禁用——
        <code>shell</code> 仍然可用，模型照样能敲 adb 命令碰到手机。
      </p>
    </div>
  )
}

// ————————————————— 外观 —————————————————

export function LookPane({
  section = 'all',
  appearance,
  onAppearance,
}: {
  section?: 'all' | 'general' | 'robot'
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
      {section !== 'robot' && (
        <>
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
            切换主题会保留会话、任务和权限。阿墨的动效可以单独设置。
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
        </>
      )}
      {section !== 'general' && (
        <>
          <h3 className="pane__title pane__title--spaced">角色 · 月光银阿墨</h3>
          <SwitchRow
            checked={appearance.avatarEnabled}
            title="显示角色"
            hint="开启后可在输入框旁和阿墨互动，关闭后保留首页和账本里的小机器人"
            onChange={() => patch({ avatarEnabled: !appearance.avatarEnabled })}
          />
          <div className="fishmode" role="radiogroup" aria-label="月光银互动频率">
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
          <SwitchRow
            checked={appearance.motionEnabled}
            title="界面动效与角色动作"
            hint="关闭后减少过渡与动画，适合长时间专注或低性能设备"
            onChange={() => patch({ motionEnabled: !appearance.motionEnabled })}
          />
        </>
      )}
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
      <RunInfo metrics={metrics} sessionId={sessionId} />
    </div>
  )
}

export function RunInfo({ metrics, sessionId }: { metrics: Metrics | null; sessionId?: string | null }) {
  return (
    <>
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
        <p className="pane__hint">发起一轮对话后，这里会显示运行步数、工具调用次数和 token 用量。</p>
      )}

      <UpdateSection />

      <h3 className="pane__title pane__title--spaced">工具与技能清单</h3>
      <ToolSection key={sessionId ?? 'none'} sessionId={sessionId} />
      <SkillSection />
    </>
  )
}

/** 自动更新：读取 GitHub Releases 的 latest.json，有新版一键原地升级，无需重装。 */
function UpdateSection() {
  const [status, setStatus] = useState<UpdateStatusView | null>(null)
  const [busy, setBusy] = useState<'check' | 'apply' | null>(null)
  const [message, setMessage] = useState('')
  const [error, setError] = useState<string | null>(null)

  const check = useCallback((force = false) => {
    setBusy('check')
    setError(null)
    const call = force ? api.updateCheck() : api.updateStatus()
    call
      .then((view) => {
        setStatus(view)
        if (view.error) setError(`暂时无法连接更新源：${view.error}`)
      })
      .catch((exc: unknown) => setError(errorText(exc)))
      .finally(() => setBusy(null))
  }, [])

  useEffect(() => {
    const id = window.setTimeout(() => check(false), 0)
    return () => window.clearTimeout(id)
  }, [check])

  async function apply() {
    setBusy('apply')
    setError(null)
    try {
      const res = await api.updateApply()
      setMessage(res.message)
    } catch (exc: unknown) {
      setError(errorText(exc))
    } finally {
      setBusy(null)
    }
  }

  return (
    <>
      <div className="pane__head">
        <h3 className="pane__title pane__title--spaced">检查更新</h3>
        <span className="small faint mono">v{status?.current ?? '—'}</span>
        <div className="grow" />
        <button
          type="button"
          className="btn btn--ghost btn--tiny"
          disabled={busy !== null}
          onClick={() => check(true)}
        >
          {busy === 'check' ? '检查中…' : '检查更新'}
        </button>
        {status?.available && (
          <button
            type="button"
            className="btn btn--primary btn--tiny"
            disabled={busy !== null}
            onClick={() => void apply()}
          >
            {busy === 'apply' ? '准备中…' : `更新到 v${status.latest}`}
          </button>
        )}
      </div>
      {status?.available ? (
        <p className="pane__hint">
          发现新版本 <b>v{status.latest}</b>
          {status.size ? `（${Math.round(status.size / 1024 / 1024)} MB）` : ''}
          {status.notes ? ` · ${status.notes}` : ''}
          。点击更新会自动下载、校验并覆盖安装，然后重启，会话与模型配置不受影响。
        </p>
      ) : !status && !error ? (
        <p className="pane__hint">读取中…</p>
      ) : !error && status ? (
        <p className="pane__hint">当前已是最新版本。</p>
      ) : null}
      {message ? <div className="small settings__notice">{message}</div> : null}
      {error ? <div className="small cap__error">{error}</div> : null}
    </>
  )
}

export function WorkspaceSection({ onSwitched }: { onSwitched: () => void }) {
  const mounted = useRef(false)
  useLayoutEffect(() => {
    mounted.current = true
    return () => { mounted.current = false }
  }, [])
  const [view, setView] = useState<WorkspacesView | null>(null)
  const [busy, setBusy] = useState<string | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [notice, setNotice] = useState('')

  const load = useCallback(() => {
    api
      .workspaces()
      .then(setView)
      .catch((exc: unknown) => setError(errorText(exc)))
  }, [])

  useEffect(load, [load])

  const choose = async (path: string, name: string) => {
    if (busy) return
    setBusy(path)
    setError(null)
    setNotice('')
    try {
      await api.switchWorkspace(path)
      if (mounted.current) {
        setNotice(`已切换到「${name}」`)
        load()
      }
      onSwitched()
    } catch (exc: unknown) {
      setError(errorText(exc))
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
      <p className="pane__hint">切换工作区会关闭当前文件预览。要添加目录，请点击输入框下方的文件夹图标。</p>
    </>
  )
}

function ToolSection({ sessionId }: { sessionId?: string | null }) {
  const [open, setOpen] = useState(false)
  const { data: tools, error } = useLazyFetch<ToolInfo[]>(open, () =>
    api.tools(sessionId ?? undefined),
  )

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
              <ToolStateTags tool={tool} />
            </div>
          </div>
        ))}
      </div>
    </details>
  )
}

function SkillSection() {
  const [open, setOpen] = useState(false)
  const { data: bundle, error: fetchError } = useLazyFetch<SkillsBundle>(open, loadSkillsBundle)
  const skills = bundle?.skills ?? null
  const skillErrors = bundle?.broken ?? []
  // loadSkillsBundle 把失败收进 bundle.error，展示口径仍留在调用点。
  const error = bundle?.error ?? fetchError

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
