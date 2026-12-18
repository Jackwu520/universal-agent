import { useCallback, useEffect, useState } from 'react'

import { api, errorText } from '../../core/api/client'
import type {
  ExperienceDetailView,
  ExperienceRecordView,
  ExperienceStatus,
  ExperienceType,
} from '../../core/contracts/types'
import { Icon } from '../../shared/Icon'

const STATUS_LABEL: Record<string, string> = {
  candidate: '候选',
  confirmed: '已确认',
  rejected: '已否决',
}

const TYPE_LABEL: Record<string, string> = {
  solution: '解决方案',
  procedure: '流程',
  pitfall: '踩坑',
}

function formatTime(iso: string | undefined | null): string {
  if (!iso) return '—'
  const date = new Date(iso)
  if (Number.isNaN(date.getTime())) return iso
  const pad = (n: number) => String(n).padStart(2, '0')
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())} ${pad(date.getHours())}:${pad(date.getMinutes())}`
}

export function ExperiencePanel() {
  const [items, setItems] = useState<ExperienceRecordView[]>([])
  const [total, setTotal] = useState(0)
  const [scopes, setScopes] = useState<string[]>([])
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState<string | null>(null)
  const [notice, setNotice] = useState<string | null>(null)
  const [status, setStatus] = useState<'' | ExperienceStatus>('')
  const [expType, setExpType] = useState<'' | ExperienceType>('')
  const [scope, setScope] = useState('')
  const [detail, setDetail] = useState<ExperienceDetailView | null>(null)
  const [newText, setNewText] = useState('')
  const [newType, setNewType] = useState<ExperienceType>('solution')
  const [newConditions, setNewConditions] = useState('')
  const [newObserved, setNewObserved] = useState('')
  const [newInference, setNewInference] = useState('')
  const [newTags, setNewTags] = useState('')
  const [busy, setBusy] = useState(false)

  const load = useCallback(async () => {
    setLoading(true)
    try {
      const page = await api.experiences({
        status: status || undefined,
        expType: expType || undefined,
        scope: scope || undefined,
        limit: 100,
      })
      setItems(page.items)
      setTotal(page.total)
      setScopes(page.scopes)
      setError(null)
    } catch (err) {
      setError(errorText(err))
    } finally {
      setLoading(false)
    }
  }, [expType, scope, status])

  useEffect(() => {
    void load()
  }, [load])

  const splitList = (raw: string): string[] =>
    raw
      .split(/[,，\n]/)
      .map((item) => item.trim())
      .filter(Boolean)

  const create = async () => {
    const text = newText.trim()
    if (!text) return
    setBusy(true)
    setNotice(null)
    try {
      const res = await api.createExperience({
        text,
        type: newType,
        conditions: splitList(newConditions),
        observed: newObserved,
        inference: newInference,
        tags: splitList(newTags),
      })
      setNotice(`已写入经验 ${res.experience.id}（初始状态 ${res.status}）`)
      setNewText('')
      setNewConditions('')
      setNewObserved('')
      setNewInference('')
      setNewTags('')
      await load()
    } catch (err) {
      setError(errorText(err))
    } finally {
      setBusy(false)
    }
  }

  const decide = async (item: ExperienceRecordView, confirm: boolean) => {
    setBusy(true)
    setNotice(null)
    try {
      const res = confirm
        ? await api.confirmExperience(item.id)
        : await api.rejectExperience(item.id)
      setNotice(`经验 ${item.id} 已${confirm ? '确认' : '否决'}（状态 ${res.status}）`)
      await load()
      if (detail?.id === item.id) await inspect(item.id)
    } catch (err) {
      setError(errorText(err))
    } finally {
      setBusy(false)
    }
  }

  const remove = async (item: ExperienceRecordView) => {
    if (!window.confirm(`删除经验「${item.text.slice(0, 40)}」？（后端保留墓碑，可审计）`)) return
    setBusy(true)
    setNotice(null)
    try {
      await api.deleteExperience(item.id)
      setNotice(`已删除（退役）经验 ${item.id}`)
      if (detail?.id === item.id) setDetail(null)
      await load()
    } catch (err) {
      setError(errorText(err))
    } finally {
      setBusy(false)
    }
  }

  const inspect = async (id: string) => {
    try {
      const res = await api.experience(id, true)
      setDetail(res.experience)
    } catch (err) {
      setError(errorText(err))
    }
  }

  return (
    <div className="ops__pane">
      <div className="ops__toolbar">
        <select
          className="field__input ops__select"
          value={status}
          onChange={(event) => setStatus(event.target.value as '' | ExperienceStatus)}
          aria-label="经验状态筛选"
        >
          <option value="">全部状态</option>
          <option value="candidate">候选</option>
          <option value="confirmed">已确认</option>
          <option value="rejected">已否决</option>
        </select>
        <select
          className="field__input ops__select"
          value={expType}
          onChange={(event) => setExpType(event.target.value as '' | ExperienceType)}
          aria-label="经验类型筛选"
        >
          <option value="">全部类型</option>
          <option value="solution">解决方案</option>
          <option value="procedure">流程</option>
          <option value="pitfall">踩坑</option>
        </select>
        <select
          className="field__input ops__select"
          value={scope}
          onChange={(event) => setScope(event.target.value)}
          aria-label="经验作用域筛选"
        >
          <option value="">全部作用域</option>
          {scopes.map((item) => (
            <option key={item} value={item}>
              {item}
            </option>
          ))}
        </select>
        <button type="button" className="btn btn--ghost" onClick={() => void load()}>
          <Icon name="refresh" size={14} />
          刷新
        </button>
      </div>

      {error && (
        <div className="err" role="alert" onClick={() => setError(null)}>
          {error}
        </div>
      )}
      {notice && (
        <div className="tasks__banner tasks__banner--ok" role="status" onClick={() => setNotice(null)}>
          {notice}
        </div>
      )}
      <p className="ops__hint">
        共 {total} 条经验；新写入一律为「候选」，确认/否决由状态机裁决（否决后不可复活）。
        观察（逐字摘录）与推断（未验证）分开展示；来源追溯只回事件序号与类型，不返回事件正文。
      </p>

      <div className="ops__create">
        <textarea
          className="field__input ops__textarea"
          value={newText}
          onChange={(event) => setNewText(event.target.value)}
          placeholder="经验正文（1–4000 字）"
          aria-label="新经验正文"
          rows={2}
        />
        <div className="ops__createRow">
          <select
            className="field__input ops__select"
            value={newType}
            onChange={(event) => setNewType(event.target.value as ExperienceType)}
            aria-label="新经验类型"
          >
            <option value="solution">解决方案</option>
            <option value="procedure">流程</option>
            <option value="pitfall">踩坑</option>
          </select>
          <input
            className="field__input"
            value={newConditions}
            onChange={(event) => setNewConditions(event.target.value)}
            placeholder="适用条件（逗号分隔）"
            aria-label="新经验适用条件"
          />
          <input
            className="field__input"
            value={newTags}
            onChange={(event) => setNewTags(event.target.value)}
            placeholder="标签（逗号分隔）"
            aria-label="新经验标签"
          />
        </div>
        <div className="ops__createRow">
          <input
            className="field__input"
            value={newObserved}
            onChange={(event) => setNewObserved(event.target.value)}
            placeholder="观察（逐字摘录）"
            aria-label="新经验观察"
          />
          <input
            className="field__input"
            value={newInference}
            onChange={(event) => setNewInference(event.target.value)}
            placeholder="推断（未验证）"
            aria-label="新经验推断"
          />
          <button
            type="button"
            className="btn btn--primary"
            onClick={() => void create()}
            disabled={busy || !newText.trim()}
          >
            <Icon name="plus" size={14} />
            写入经验
          </button>
        </div>
      </div>

      {loading && items.length === 0 && <p className="ops__empty">正在读取经验…</p>}
      {!loading && items.length === 0 && !error && <p className="ops__empty">没有符合条件的经验。</p>}

      <ul className="ops__list">
        {items.map((item) => {
          const meta = item.experience
          const state = meta?.status ?? 'candidate'
          return (
            <li key={item.id} className="ops__card">
              <div className="ops__cardHead">
                <span className={`taskpill taskpill--${state === 'confirmed' ? 'ok' : state === 'rejected' ? 'mute' : 'warn'}`}>
                  {STATUS_LABEL[state] ?? state}
                </span>
                <span className="tag">{TYPE_LABEL[meta?.type ?? ''] ?? meta?.type ?? '未分类'}</span>
                <span className="tag tag--soft">{item.scope}</span>
                <span className="ops__meta">{formatTime(item.updated_at ?? item.created)}</span>
                <span className="ops__spacer" />
                <button
                  type="button"
                  className="btn btn--ghost btn--tiny"
                  onClick={() => void inspect(item.id)}
                >
                  来源 / 证据
                </button>
                {state === 'candidate' && (
                  <>
                    <button
                      type="button"
                      className="btn btn--ghost btn--tiny"
                      onClick={() => void decide(item, true)}
                      disabled={busy}
                    >
                      确认
                    </button>
                    <button
                      type="button"
                      className="btn btn--ghost btn--tiny"
                      onClick={() => void decide(item, false)}
                      disabled={busy}
                    >
                      否决
                    </button>
                  </>
                )}
                <button
                  type="button"
                  className="btn btn--ghost btn--tiny"
                  onClick={() => void remove(item)}
                  disabled={busy}
                >
                  <Icon name="trash" size={12} />
                  删除
                </button>
              </div>
              <p className="ops__text">{item.text}</p>
              {meta && (meta.conditions?.length ?? 0) > 0 && (
                <p className="ops__meta">适用条件：{meta.conditions.join('；')}</p>
              )}
              <div className="ops__cardFoot">
                <code className="ops__id">{item.id}</code>
                {item.tags.map((tag) => (
                  <span key={tag} className="tag tag--soft">
                    #{tag}
                  </span>
                ))}
                <span className="ops__meta">
                  证据：成功 {meta?.evidence.successes ?? 0} / 失败 {meta?.evidence.failures ?? 0}
                </span>
              </div>
            </li>
          )
        })}
      </ul>

      {detail && (
        <div className="backdrop" onClick={() => setDetail(null)}>
          <div
            className="dialog ops__dialog"
            role="dialog"
            aria-modal="true"
            aria-label="经验来源与证据"
            onClick={(event) => event.stopPropagation()}
          >
            <div className="dialog__head">
              <div className="dialog__title">
                <Icon name="sparkles" size={16} />
                <span>经验来源与证据</span>
              </div>
              <div className="small faint" style={{ marginTop: 4 }}>
                <code>{detail.id}</code> · {STATUS_LABEL[detail.experience?.status ?? '']} ·{' '}
                {TYPE_LABEL[detail.experience?.type ?? ''] ?? '未分类'}
              </div>
            </div>
            <div className="dialog__body">
              <p className="ops__text">{detail.text}</p>
              {detail.experience?.observed && (
                <div className="kv">
                  <div className="kv__key">观察（逐字摘录）</div>
                  <div>{detail.experience.observed}</div>
                </div>
              )}
              {detail.experience?.inference && (
                <div className="kv">
                  <div className="kv__key">推断（未验证）</div>
                  <div>{detail.experience.inference}</div>
                </div>
              )}
              <div className="kv">
                <div className="kv__key">可用范围（applies_to）</div>
                <div className="ops__meta">
                  tools：{(detail.experience?.applies_to.tools ?? []).join(', ') || '不限'} · worlds：
                  {(detail.experience?.applies_to.worlds ?? []).join(', ') || '不限'} · os：
                  {(detail.experience?.applies_to.os ?? []).join(', ') || '不限'} · paths：
                  {(detail.experience?.applies_to.paths ?? []).join(', ') || '不限'}
                </div>
              </div>
              <div className="kv">
                <div className="kv__key">来源会话</div>
                <div>{(detail.origin_sessions ?? []).join('、') || '无来源记录'}</div>
              </div>
              <div className="kv">
                <div className="kv__key">事件引用（trace）</div>
                {(detail.trace ?? []).length === 0 ? (
                  <div className="ops__meta">没有引用到具体事件。</div>
                ) : (
                  <ul className="ops__trace">
                    {(detail.trace ?? []).map((entry, index) => (
                      <li key={`${entry.session_id}-${entry.seq}-${index}`}>
                        <code>{entry.session_id}</code> #{entry.seq} · {entry.type ?? '未知类型'} ·{' '}
                        {entry.exists ? formatTime(entry.ts) : '来源事件不存在（会话可能已删除）'}
                      </li>
                    ))}
                  </ul>
                )}
              </div>
            </div>
            <div className="dialog__foot">
              <button type="button" className="btn" onClick={() => setDetail(null)}>
                关闭
              </button>
            </div>
          </div>
        </div>
      )}
    </div>
  )
}
