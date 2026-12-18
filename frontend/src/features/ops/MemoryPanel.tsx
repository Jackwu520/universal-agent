import { useCallback, useEffect, useState } from 'react'

import { ApiError, api, errorText } from '../../core/api/client'
import type { MemoryKind, MemoryRecordView } from '../../core/contracts/types'
import { Icon } from '../../shared/Icon'

const KINDS: Array<{ value: '' | MemoryKind; label: string }> = [
  { value: '', label: '全部类型' },
  { value: 'fact', label: '事实 fact' },
  { value: 'rule', label: '规则 rule' },
  { value: 'preference', label: '偏好 preference' },
]

const KIND_LABEL: Record<string, string> = {
  fact: '事实',
  rule: '规则',
  preference: '偏好',
  experience: '经验',
}

function formatTime(iso: string | undefined | null): string {
  if (!iso) return '—'
  const date = new Date(iso)
  if (Number.isNaN(date.getTime())) return iso
  const pad = (n: number) => String(n).padStart(2, '0')
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())} ${pad(date.getHours())}:${pad(date.getMinutes())}`
}

export function MemoryPanel() {
  const [items, setItems] = useState<MemoryRecordView[]>([])
  const [total, setTotal] = useState(0)
  const [scopes, setScopes] = useState<string[]>([])
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState<string | null>(null)
  const [notice, setNotice] = useState<string | null>(null)
  const [query, setQuery] = useState('')
  const [kind, setKind] = useState<'' | MemoryKind>('')
  const [scope, setScope] = useState('')
  const [cursor, setCursor] = useState<string | null>(null)
  const [nextCursor, setNextCursor] = useState<string | null>(null)
  const [selected, setSelected] = useState<MemoryRecordView | null>(null)
  const [editingId, setEditingId] = useState<string | null>(null)
  const [draftText, setDraftText] = useState('')
  const [draftTags, setDraftTags] = useState('')
  const [draftKind, setDraftKind] = useState<MemoryKind>('fact')
  const [newText, setNewText] = useState('')
  const [newTags, setNewTags] = useState('')
  const [newKind, setNewKind] = useState<MemoryKind>('fact')
  const [newScope, setNewScope] = useState('')
  const [busy, setBusy] = useState(false)

  const load = useCallback(
    async (offset: string | null = null) => {
      setLoading(true)
      try {
        const page = await api.memories({
          kind: kind || undefined,
          scope: scope || undefined,
          q: query.trim() || undefined,
          limit: 100,
          cursor: offset ?? undefined,
        })
        setItems((prev) => (offset ? [...prev, ...page.items] : page.items))
        setTotal(page.total)
        setScopes(page.scopes)
        setNextCursor(page.next_cursor)
        setCursor(offset)
        setError(null)
      } catch (err) {
        if (err instanceof ApiError && err.status === 403 && err.code === 'MEMORY_SCOPE_FORBIDDEN') {
          const detail = err.detail as { visible_scopes?: string[] } | null
          setError(
            `作用域不在当前可见范围（可见：${(detail?.visible_scopes ?? scopes).join(', ') || '未知'}）`,
          )
        } else {
          setError(errorText(err))
        }
      } finally {
        setLoading(false)
      }
    },
    [kind, query, scope, scopes],
  )

  useEffect(() => {
    void load(null)
    // 只在筛选变化时重载；query 通过「搜索」按钮/回车提交（见下方受控提交）。
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [kind, scope])

  const submitSearch = () => {
    void load(null)
  }

  const parseTags = (raw: string): string[] =>
    raw
      .split(/[,，]/)
      .map((item) => item.trim())
      .filter(Boolean)

  const create = async () => {
    const text = newText.trim()
    if (!text) return
    setBusy(true)
    setNotice(null)
    try {
      const res = await api.createMemory({
        text,
        tags: parseTags(newTags),
        kind: newKind,
        scope: newScope.trim() || undefined,
      })
      setNotice(`已写入记忆 ${res.memory.id}`)
      setNewText('')
      setNewTags('')
      await load(null)
    } catch (err) {
      setError(errorText(err))
    } finally {
      setBusy(false)
    }
  }

  const startEdit = (item: MemoryRecordView) => {
    setEditingId(item.id)
    setDraftText(item.text)
    setDraftTags((item.tags ?? []).join(', '))
    setDraftKind((item.kind as MemoryKind) ?? 'fact')
  }

  const saveEdit = async (item: MemoryRecordView) => {
    setBusy(true)
    setNotice(null)
    try {
      const res = await api.patchMemory(item.id, {
        text: draftText.trim() || undefined,
        tags: parseTags(draftTags),
        kind: draftKind,
      })
      setNotice(`已更新记忆 ${res.memory.id}`)
      setEditingId(null)
      await load(cursor)
    } catch (err) {
      setError(errorText(err))
    } finally {
      setBusy(false)
    }
  }

  const remove = async (item: MemoryRecordView) => {
    if (!window.confirm(`删除记忆「${item.text.slice(0, 40)}」？\n后端会保留墓碑并使其退役（可审计）。`)) {
      return
    }
    setBusy(true)
    setNotice(null)
    try {
      await api.deleteMemory(item.id)
      setNotice(`已删除（退役）记忆 ${item.id}`)
      if (selected?.id === item.id) setSelected(null)
      await load(null)
    } catch (err) {
      setError(errorText(err))
    } finally {
      setBusy(false)
    }
  }

  const inspect = async (item: MemoryRecordView) => {
    try {
      const res = await api.memory(item.id)
      setSelected(res.memory)
    } catch (err) {
      setError(errorText(err))
    }
  }

  return (
    <div className="ops__pane">
      <div className="ops__toolbar">
        <input
          className="field__input ops__search"
          value={query}
          onChange={(event) => setQuery(event.target.value)}
          onKeyDown={(event) => {
            if (event.key === 'Enter') submitSearch()
          }}
          placeholder="搜索记忆正文 / 标签"
          aria-label="搜索记忆"
        />
        <button type="button" className="btn" onClick={submitSearch} disabled={loading}>
          <Icon name="search" size={14} />
          搜索
        </button>
        <select
          className="field__input ops__select"
          value={kind}
          onChange={(event) => setKind(event.target.value as '' | MemoryKind)}
          aria-label="记忆类型筛选"
        >
          {KINDS.map((item) => (
            <option key={item.value || 'all'} value={item.value}>
              {item.label}
            </option>
          ))}
        </select>
        <select
          className="field__input ops__select"
          value={scope}
          onChange={(event) => setScope(event.target.value)}
          aria-label="记忆作用域筛选"
        >
          <option value="">全部作用域</option>
          {scopes.map((item) => (
            <option key={item} value={item}>
              {item}
            </option>
          ))}
        </select>
        <button type="button" className="btn btn--ghost" onClick={() => void load(null)}>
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
        共 {total} 条活动记忆（不含已删除/被替代的墓碑）；可见作用域：{scopes.join('、') || '—'}。
        写入/修改/删除仅接受本机回环请求。
      </p>

      <div className="ops__create">
        <div className="ops__createRow">
          <textarea
            className="field__input ops__textarea"
            value={newText}
            onChange={(event) => setNewText(event.target.value)}
            placeholder="新记忆正文（1–4000 字）"
            aria-label="新记忆正文"
            rows={2}
          />
        </div>
        <div className="ops__createRow">
          <input
            className="field__input"
            value={newTags}
            onChange={(event) => setNewTags(event.target.value)}
            placeholder="标签（逗号分隔）"
            aria-label="新记忆标签"
          />
          <select
            className="field__input ops__select"
            value={newKind}
            onChange={(event) => setNewKind(event.target.value as MemoryKind)}
            aria-label="新记忆类型"
          >
            <option value="fact">事实 fact</option>
            <option value="rule">规则 rule</option>
            <option value="preference">偏好 preference</option>
          </select>
          <select
            className="field__input ops__select"
            value={newScope}
            onChange={(event) => setNewScope(event.target.value)}
            aria-label="新记忆作用域"
          >
            <option value="">默认作用域</option>
            {scopes.map((item) => (
              <option key={item} value={item}>
                {item}
              </option>
            ))}
          </select>
          <button
            type="button"
            className="btn btn--primary"
            onClick={() => void create()}
            disabled={busy || !newText.trim()}
          >
            <Icon name="plus" size={14} />
            写入记忆
          </button>
        </div>
      </div>

      {loading && items.length === 0 && <p className="ops__empty">正在读取记忆…</p>}
      {!loading && items.length === 0 && !error && <p className="ops__empty">没有符合条件的记忆。</p>}

      <ul className="ops__list">
        {items.map((item) => (
          <li key={item.id} className="ops__card">
            <div className="ops__cardHead">
              <span className="tag">{KIND_LABEL[item.kind] ?? item.kind}</span>
              <span className="tag tag--soft">{item.scope}</span>
              <span className="ops__meta">来源 {item.source}</span>
              <span className="ops__meta">{formatTime(item.updated_at ?? item.created)}</span>
              <span className="ops__spacer" />
              <button type="button" className="btn btn--ghost btn--tiny" onClick={() => void inspect(item)}>
                详情
              </button>
              {item.kind !== 'experience' && (
                <>
                  <button
                    type="button"
                    className="btn btn--ghost btn--tiny"
                    onClick={() => startEdit(item)}
                  >
                    编辑
                  </button>
                  <button
                    type="button"
                    className="btn btn--ghost btn--tiny"
                    onClick={() => void remove(item)}
                    disabled={busy}
                  >
                    <Icon name="trash" size={12} />
                    删除
                  </button>
                </>
              )}
            </div>
            {editingId === item.id ? (
              <div className="ops__edit">
                <textarea
                  className="field__input ops__textarea"
                  value={draftText}
                  onChange={(event) => setDraftText(event.target.value)}
                  aria-label="编辑记忆正文"
                  rows={3}
                />
                <div className="ops__createRow">
                  <input
                    className="field__input"
                    value={draftTags}
                    onChange={(event) => setDraftTags(event.target.value)}
                    placeholder="标签（逗号分隔）"
                    aria-label="编辑记忆标签"
                  />
                  <select
                    className="field__input ops__select"
                    value={draftKind}
                    onChange={(event) => setDraftKind(event.target.value as MemoryKind)}
                    aria-label="编辑记忆类型"
                  >
                    <option value="fact">事实 fact</option>
                    <option value="rule">规则 rule</option>
                    <option value="preference">偏好 preference</option>
                  </select>
                  <button
                    type="button"
                    className="btn btn--primary btn--tiny"
                    onClick={() => void saveEdit(item)}
                    disabled={busy}
                  >
                    保存
                  </button>
                  <button
                    type="button"
                    className="btn btn--ghost btn--tiny"
                    onClick={() => setEditingId(null)}
                  >
                    取消
                  </button>
                </div>
              </div>
            ) : (
              <p className="ops__text">{item.text}</p>
            )}
            <div className="ops__cardFoot">
              <code className="ops__id">{item.id}</code>
              {(item.tags ?? []).map((tag) => (
                <span key={tag} className="tag tag--soft">
                  #{tag}
                </span>
              ))}
              {item.supersedes && <span className="ops__meta">替代 {item.supersedes}</span>}
            </div>
          </li>
        ))}
      </ul>

      {nextCursor && (
        <button
          type="button"
          className="btn btn--ghost"
          onClick={() => void load(nextCursor)}
          disabled={loading}
        >
          加载更多
        </button>
      )}

      {selected && (
        <div className="backdrop" onClick={() => setSelected(null)}>
          <div
            className="dialog ops__dialog"
            role="dialog"
            aria-modal="true"
            aria-label="记忆详情"
            onClick={(event) => event.stopPropagation()}
          >
            <div className="dialog__head">
              <div className="dialog__title">
                <Icon name="sliders" size={16} />
                <span>记忆详情</span>
              </div>
            </div>
            <div className="dialog__body">
              <pre className="tool__code">{JSON.stringify(selected, null, 2)}</pre>
            </div>
            <div className="dialog__foot">
              <button type="button" className="btn" onClick={() => setSelected(null)}>
                关闭
              </button>
            </div>
          </div>
        </div>
      )}
    </div>
  )
}
