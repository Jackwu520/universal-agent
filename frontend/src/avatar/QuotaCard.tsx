import { useEffect, useState } from 'react'

import { api } from '../core/api/client'
import type { SettingsView, UsageView } from '../core/contracts/types'
import { Icon } from '../shared/Icon'

const WINDOW_LABEL: Record<string, string> = {
  rolling: '短窗口',
  weekly: '本周',
  monthly: '本月',
}

interface QuotaCardProps {
  open: boolean
  onClose: () => void
}

/**
 * 阿墨的账本：当前模型的账户额度 + 本机累计用量。
 *
 * 数据完全复用设置里已有的 `/settings` 与 `/usage`，不新增后端接口。
 * opencode-go 只公开三个百分比窗口（短窗口 / 本周 / 本月），没有余额数字——
 * 账本如实画百分比条；其他 provider 没有公开接口时直接显示原因，再补本机累计。
 *
 * 浮在输入台上方、挂到 Composer 里渲染：位置只跟输入台有关，不随鱼的体型 / 吸附点漂移。
 */
export function QuotaCard({ open, onClose }: QuotaCardProps) {
  const [settings, setSettings] = useState<SettingsView | null>(null)
  const [usage, setUsage] = useState<UsageView | null>(null)
  const [error, setError] = useState('')
  const [tick, setTick] = useState(0)

  useEffect(() => {
    if (!open) return
    let alive = true
    Promise.all([api.settings(), api.usage()])
      .then(([nextSettings, nextUsage]) => {
        if (!alive) return
        setSettings(nextSettings)
        setUsage(nextUsage)
        setError('')
      })
      .catch((exc: unknown) => {
        if (alive) setError(message(exc))
      })
    return () => {
      alive = false
    }
  }, [open, tick])

  // 点外头 / 按 Esc 收起。双击鱼与账本按钮是"开关"，交给它们自己处理，别抢先关掉。
  useEffect(() => {
    if (!open) return
    const onPointer = (event: PointerEvent) => {
      const target = event.target
      if (!(target instanceof Element)) return
      if (target.closest('.fishcard, .composer__quota, .fish__btn')) return
      onClose()
    }
    const onKey = (event: KeyboardEvent) => {
      if (event.key === 'Escape') onClose()
    }
    window.addEventListener('pointerdown', onPointer)
    window.addEventListener('keydown', onKey)
    return () => {
      window.removeEventListener('pointerdown', onPointer)
      window.removeEventListener('keydown', onKey)
    }
  }, [open, onClose])

  if (!open) return null

  const remote = usage?.remote
  const model = settings?.model || '模型未读取'
  const provider = settings?.provider || ''
  const firstLoad = !settings && !usage && !error

  return (
    <div
      className="fishcard"
      role="dialog"
      aria-label="阿墨的账本：模型账户额度与用量"
    >
      <div className="fishcard__head">
        <span className="fishcard__seal" aria-hidden="true">
          <Icon name="sparkles" size={13} />
        </span>
        <div className="fishcard__title">
          <b>阿墨的账本</b>
          <span className="fishcard__models" title={settings?.base_url ?? ''}>
            <span className="fishcard__model">{model}</span>
            {provider && <span className="fishcard__provider">{provider}</span>}
          </span>
        </div>
        <button
          type="button"
          className="icon-btn fishcard__act"
          onClick={() => setTick((value) => value + 1)}
          aria-label="刷新额度"
          title="重新读取额度"
        >
          <Icon name="refresh" size={14} />
        </button>
        <button
          type="button"
          className="icon-btn fishcard__act"
          onClick={onClose}
          aria-label="关闭账本"
          title="关闭（Esc）"
        >
          <Icon name="x" size={15} />
        </button>
      </div>

      {error && <div className="fishcard__error">{error}</div>}

      {firstLoad ? (
        <div className="fishcard__loading">翻开账本…</div>
      ) : (
        <>
          {remote?.available ? (
            <div className="fishcard__quota">
              {remote.windows.map((window) => {
                const percent = Math.min(100, Math.max(0, Math.round(window.used_percent)))
                return (
                  <div className="fishcard__row" key={window.name}>
                    <div className="fishcard__rowhead">
                      <span className="fishcard__name">
                        {WINDOW_LABEL[window.name] ?? window.name}
                      </span>
                      <span className="fishcard__pct">{percent}%</span>
                    </div>
                    <div className="bar">
                      <div className="bar__fill" style={{ width: `${percent}%` }} />
                    </div>
                    <div className="fishcard__reset">
                      {window.resets_at ? `${shortTime(window.resets_at)} 重置` : '重置时间未知'}
                      {window.status !== 'ok' ? ` · ${window.status}` : ''}
                    </div>
                  </div>
                )
              })}
              {remote.stale && (
                <div className="fishcard__note">
                  刚才是上次读到的数{remote.error ? `（${remote.error}）` : ''}
                </div>
              )}
            </div>
          ) : (
            <div className="fishcard__unavailable">{remote?.reason ?? '额度读取中…'}</div>
          )}

          {usage && (
            <div className="fishcard__local">
              <span>
                本机累计 <b>{compactTokens(usage.local.total_tokens)}</b> tokens
              </span>
              <span>
                {usage.local.turns} 轮 · {usage.local.sessions} 个会话
              </span>
            </div>
          )}

          <div className="fishcard__foot">额度来自模型服务商；本机累计只算这台机器上的会话。</div>
        </>
      )}
    </div>
  )
}

function compactTokens(count: number): string {
  if (!Number.isFinite(count)) return '0'
  if (count >= 1_000_000) return `${(count / 1_000_000).toFixed(2)}M`
  if (count >= 1_000) return `${(count / 1_000).toFixed(1)}k`
  return String(Math.round(count))
}

function shortTime(iso: string | null): string {
  if (!iso) return ''
  const date = new Date(iso)
  if (Number.isNaN(date.getTime())) return ''
  const month = date.getMonth() + 1
  const day = date.getDate()
  const hour = String(date.getHours()).padStart(2, '0')
  const minute = String(date.getMinutes()).padStart(2, '0')
  return `${month}-${day} ${hour}:${minute}`
}

function message(err: unknown): string {
  return err instanceof Error ? err.message : String(err)
}
