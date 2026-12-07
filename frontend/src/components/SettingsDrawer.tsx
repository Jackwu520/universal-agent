import { useEffect, useState } from 'react'
import { ApiError, api } from '../lib/api'
import type { SettingsView, UsageView } from '../lib/types'

interface SettingsDrawerProps {
  onClose: () => void
}

const WINDOW_LABEL: Record<string, string> = {
  rolling: '短窗口',
  weekly: '本周',
  monthly: '本月',
}

function shortTime(iso: string | null): string {
  if (!iso) return ''
  const date = new Date(iso)
  if (Number.isNaN(date.getTime())) return ''
  return `${date.getMonth() + 1}-${date.getDate()} ${String(date.getHours()).padStart(2, '0')}:${String(date.getMinutes()).padStart(2, '0')}`
}

/**
 * 连接设置与用量。
 *
 * 密钥输入框留空表示"不改"：GET 只回掩码，把掩码写回去等于把密钥毁掉。
 * 保存走 PATCH，服务端先试装一次再落盘，失败时旧配置仍然有效。
 */
export function SettingsDrawer({ onClose }: SettingsDrawerProps) {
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
        })
      })
      .catch((exc: unknown) => {
        if (alive) setError(exc instanceof ApiError ? exc.message : String(exc))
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
      const patch: Record<string, string> = {
        base_url: draft.base_url ?? '',
        model: draft.model ?? '',
        provider: draft.provider ?? '',
        session_header: draft.session_header ?? '',
        timeout: draft.timeout || '120',
        max_tokens: draft.max_tokens || '2048',
      }
      if (draft.api_key) patch.api_key = draft.api_key
      const next = await api.patchSettings(patch)
      setSettings(next)
      setDraft((prev) => ({ ...prev, api_key: '' }))
      setNotice('已保存，下一轮对话起生效')
      setUsage(await api.usage())
    } catch (exc: unknown) {
      setError(exc instanceof ApiError ? exc.message : String(exc))
    } finally {
      setBusy(false)
    }
  }

  async function refreshUsage() {
    try {
      setUsage(await api.usage())
    } catch (exc: unknown) {
      setError(exc instanceof ApiError ? exc.message : String(exc))
    }
  }

  const remote = usage?.remote

  return (
    <div className="backdrop" onClick={onClose}>
      <div
        className="dialog dialog--wide"
        role="dialog"
        aria-modal="true"
        aria-label="设置"
        onClick={(event) => event.stopPropagation()}
      >
        <div className="dialog__head">
          <div className="dialog__title">设置</div>
          <div className="small faint" style={{ marginTop: 4 }}>
            配置文件：{settings?.config_path || '读取中…'}
          </div>
        </div>

        <div className="dialog__body">
          <div className="settings__head">
            <span>模型连接</span>
            <button type="button" className="btn btn--ghost btn--tiny" onClick={() => void refreshUsage()}>
              刷新用量
            </button>
          </div>

          <div className="settings__grid">
            <label className="field">
              <span className="field__label">Base URL</span>
              <input className="field__input" value={draft.base_url ?? ''} onChange={(e) => set('base_url', e.target.value)} />
            </label>
            <label className="field">
              <span className="field__label">模型</span>
              <input className="field__input" value={draft.model ?? ''} onChange={(e) => set('model', e.target.value)} />
            </label>
            <label className="field">
              <span className="field__label">Provider 名</span>
              <input className="field__input" value={draft.provider ?? ''} onChange={(e) => set('provider', e.target.value)} />
            </label>
            <label className="field">
              <span className="field__label">API Key（留空不改）</span>
              <input
                className="field__input"
                type="password"
                placeholder={settings?.api_key_set ? settings.api_key_masked : '未设置'}
                value={draft.api_key ?? ''}
                onChange={(e) => set('api_key', e.target.value)}
                autoComplete="off"
              />
            </label>
            <label className="field">
              <span className="field__label">会话头</span>
              <input className="field__input" value={draft.session_header ?? ''} onChange={(e) => set('session_header', e.target.value)} placeholder="无则留空" />
            </label>
            <label className="field">
              <span className="field__label">超时 / 秒</span>
              <input className="field__input" type="number" min="1" value={draft.timeout ?? ''} onChange={(e) => set('timeout', e.target.value)} />
            </label>
          </div>

          <div className="settings__head settings__head--spaced">额度与用量</div>
          {remote?.available ? (
            <div className="quota">
              {remote.windows.map((window) => (
                <div className="quota__row" key={window.name}>
                  <span className="quota__name">{WINDOW_LABEL[window.name] ?? window.name}</span>
                  <div className="bar">
                    <div className="bar__fill" style={{ width: `${Math.min(100, Math.max(0, window.used_percent))}%` }} />
                  </div>
                  <span className="quota__value">
                    已用 {Math.round(window.used_percent)}%
                    {window.resets_at ? ` · ${shortTime(window.resets_at)} 重置` : ''}
                    {window.status !== 'ok' ? ` · ${window.status}` : ''}
                  </span>
                </div>
              ))}
              {remote.stale ? <div className="small faint">拉取失败，显示的是上次成功读数：{remote.error}</div> : null}
            </div>
          ) : (
            <div className="small faint">{remote?.reason ?? '读取中…'}</div>
          )}

          {usage ? (
            <div className="small faint settings__local">
              本地累计：{usage.local.total_tokens.toLocaleString()} tokens
              （输入 {usage.local.input_tokens.toLocaleString()} · 输出 {usage.local.output_tokens.toLocaleString()} ·
              缓存读 {usage.local.cache_read_tokens.toLocaleString()}）
              · {usage.local.turns} 轮 / {usage.local.sessions} 个会话
            </div>
          ) : null}

          {notice ? <div className="small settings__notice">{notice}</div> : null}
          {error ? <div className="small cap__error">{error}</div> : null}
        </div>

        <div className="dialog__foot">
          <div className="small faint grow">密钥只回显前缀；保存后立即重建 provider，无需重启。</div>
          <button type="button" className="btn btn--ghost" onClick={onClose}>关闭</button>
          <button type="button" className="btn btn--primary" disabled={busy || !settings} onClick={() => void save()}>
            {busy ? '保存中…' : '保存'}
          </button>
        </div>
      </div>
    </div>
  )
}
