import { useEffect, useRef, useState } from 'react'

import { ApiError, api, errorText } from '../../core/api/client'
import type { MemoryKind, MemoryRecordView } from '../../core/contracts/types'
import { removeConfirmText } from '../../shared/confirm'
import { formatDateTime as formatTime } from '../../shared/format'
import { Icon } from '../../shared/Icon'
import { Modal } from '../../shared/Modal'
import { splitList } from '../../shared/splitList'
import { useLoader } from '../../shared/useLoader'
import { OpsActionButton, OpsEmpty, OpsError, OpsNotice } from './OpsState'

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

export function MemoryPanel() {
  const [items, setItems] = useState<MemoryRecordView[]>([])
  const [total, setTotal] = useState(0)
  const [scopes, setScopes] = useState<string[]>([])
  const [notice, setNotice] = useState<string | null>(null)
  const [dismissed, setDismissed] = useState(false)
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

  /** 游标增量追加：以 ref 指定本次请求的 cursor，由 useLoader 承载 loading/error。 */
  const cursorRef = useRef<string | null>(null)
  const { data, loading, error, reload, run } = useLoader(async () => {
    const offset = cursorRef.current
    const page = await api.memories({
      kind: kind || undefined,
      scope: scope || undefined,
      q: query.trim() || undefined,
      limit: 100,
      cursor: offset ?? undefined,
    })
    return { page, offset }
  })

  useEffect(() => {
    if (!data) return
    setItems((prev) => (data.offset ? [...prev, ...data.page.items] : data.page.items))
    setTotal(data.page.total)
    setScopes(data.page.scopes)
    setNextCursor(data.page.next_cursor)
    setCursor(data.offset)
  }, [data])

  // 只在筛选变化时重载；query 通过「搜索」按钮/回车提交（见下方受控提交）。
  const loadedFilters = useRef(false)
  useEffect(() => {
    if (!loadedFilters.current) {
      loadedFilters.current = true
      return
    }
    cursorRef.current = null
    void reload()
  }, [kind, scope, reload])

  useEffect(() => setDismissed(false), [error])
  const shownError = (() => {
    if (dismissed || !error) return null
    if (error instanceof ApiError && error.status === 403 && error.code === 'MEMORY_SCOPE_FORBIDDEN') {
      const detail = error.detail as { visible_scopes?: string[] } | null
      return `作用域不在当前可见范围（可见：${(detail?.visible_scopes ?? scopes).join(', ') || '未知'}）`
    }
    return errorText(error)
  })()

  const submitSearch = () => {
    cursorRef.current = null
    void reload()
  }

  const create = async () => {
    const text = newText.trim()
    if (!text) return
    setBusy(true)
    setNotice(null)
    let ok = false
    await run(async () => {
      const res = await api.createMemory({
        text,
        tags: splitList(newTags),
        kind: newKind,
        scope: newScope.trim() || undefined,
      })
      setNotice(`已写入记忆 ${res.memory.id}`)
      setNewText('')
      setNewTags('')
      ok = true
    })
    if (ok) {
      cursorRef.current = null
      await reload()
    }
    setBusy(false)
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
    let ok = false
    await run(async () => {
      const res = await api.patchMemory(item.id, {
        text: draftText.trim() || undefined,
        tags: splitList(draftTags),
        kind: draftKind,
      })
      setNotice(`已更新记忆 ${res.memory.id}`)
      setEditingId(null)
      ok = true
    })
    if (ok) {
      cursorRef.current = cursor
      await reload()
    }
    setBusy(false)
  }

  const remove = async (item: MemoryRecordView) => {
    if (
      !window.confirm(
        removeConfirmText(item.text, '后端会保留墓碑并使其退役（可审计）。', { kind: '记忆' }),
      )
    ) {
      return
    }
    setBusy(true)
    setNotice(null)
    let ok = false
    await run(async () => {
      await api.deleteMemory(item.id)
      setNotice(`已删除（退役）记忆 ${item.id}`)
      if (selected?.id === item.id) setSelected(null)
      ok = true
    })
    if (ok) {
      cursorRef.current = null
      await reload()
    }
    setBusy(false)
  }

  const inspect = async (item: MemoryRecordView) => {
    await run(async () => {
      const res = await api.memory(item.id)
      setSelected(res.memory)
    })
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
        <button
          type="button"
          className="btn btn--ghost"
          onClick={() => {
            cursorRef.current = null
            void reload()
          }}
        >
          <Icon name="refresh" size={14} />
          刷新
        </button>
      </div>

      <OpsError error={shownError} onDismiss={() => setDismissed(true)} />
      <OpsNotice notice={notice} onDismiss={() => setNotice(null)} />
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

      {loading && items.length === 0 && <OpsEmpty>正在读取记忆…</OpsEmpty>}
      {!loading && items.length === 0 && !shownError && <OpsEmpty>没有符合条件的记忆。</OpsEmpty>}

      <ul className="ops__list">
        {items.map((item) => (
          <li key={item.id} className="ops__card">
            <div className="ops__cardHead">
              <span className="tag">{KIND_LABEL[item.kind] ?? item.kind}</span>
              <span className="tag tag--soft">{item.scope}</span>
              <span className="ops__meta">来源 {item.source}</span>
              <span className="ops__meta">{formatTime(item.updated_at ?? item.created)}</span>
              <span className="ops__spacer" />
              <OpsActionButton onClick={() => void inspect(item)}>详情</OpsActionButton>
              {item.kind !== 'experience' && (
                <>
                  <OpsActionButton onClick={() => startEdit(item)}>编辑</OpsActionButton>
                  <OpsActionButton icon="trash" onClick={() => void remove(item)} disabled={busy}>
                    删除
                  </OpsActionButton>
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
                  <OpsActionButton variant="primary" onClick={() => void saveEdit(item)} disabled={busy}>
                    保存
                  </OpsActionButton>
                  <OpsActionButton onClick={() => setEditingId(null)}>取消</OpsActionButton>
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
          onClick={() => {
            cursorRef.current = nextCursor
            void reload()
          }}
          disabled={loading}
        >
          加载更多
        </button>
      )}

      {selected && (
        <Modal onClose={() => setSelected(null)} label="记忆详情" className="ops__dialog" escapeClosable={false}>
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
        </Modal>
      )}
    </div>
  )
}
