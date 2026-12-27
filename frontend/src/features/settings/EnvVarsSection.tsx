import { useCallback, useEffect, useState } from 'react'

import { api, errorText, type EnvVarView } from '../../core/api/client'
import { confirmRemove } from '../../shared/confirm'

/** 受限环境变量面板：模型只能登记/查看名称与描述，值只由用户在此填写。 */
export function EnvVarsSection({ readOnly }: { readOnly: boolean }) {
  const [items, setItems] = useState<EnvVarView[] | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [notice, setNotice] = useState('')
  const [name, setName] = useState('')
  const [description, setDescription] = useState('')
  const [editing, setEditing] = useState<string | null>(null)
  const [secret, setSecret] = useState('')
  const [busy, setBusy] = useState(false)

  const load = useCallback(async () => {
    try {
      const res = await api.envList()
      setItems(res.variables)
      setError(null)
    } catch (exc: unknown) {
      setError(errorText(exc))
    }
  }, [])

  useEffect(() => {
    void load()
  }, [load])

  const create = async () => {
    if (!name.trim() || !description.trim()) return
    setBusy(true)
    setNotice('')
    try {
      await api.envCreate(name.trim(), description.trim())
      setName('')
      setDescription('')
      await load()
    } catch (exc: unknown) {
      setError(errorText(exc))
    } finally {
      setBusy(false)
    }
  }

  const saveValue = async (target: string) => {
    if (!secret) return
    setBusy(true)
    setNotice('')
    try {
      await api.envSetValue(target, secret)
      setSecret('')
      setEditing(null)
      await load()
      setNotice(`已更新 ${target}，新值已生效；模型仍看不到值。`)
    } catch (exc: unknown) {
      setError(errorText(exc))
    } finally {
      setBusy(false)
    }
  }

  const remove = (target: string) => {
    confirmRemove(target, '删除后已填写的值也会一并清除，模型请求将不再使用它。', () => {
      void (async () => {
        setBusy(true)
        setNotice('')
        try {
          await api.envDelete(target)
          await load()
          setNotice(`已删除 ${target}。`)
        } catch (exc: unknown) {
          setError(errorText(exc))
        } finally {
          setBusy(false)
        }
      })()
    })
  }

  return (
    <section className="cap-media" aria-label="受限环境变量">
      <div className="pane__head">
        <h4 className="pane__title">受限环境变量</h4>
        <div className="grow" />
        {!readOnly ? (
          <button type="button" className="btn btn--ghost btn--tiny" onClick={() => void load()}>
            刷新
          </button>
        ) : null}
      </div>
      <p className="pane__hint">
        模型只能看到名称、描述与是否已填值，永远读不到值；填入 <code>UA_LLM_API_KEY</code>
        （或 <code>OPENAI_API_KEY</code>）后会用于模型请求，且不进入对话上下文或日志。
      </p>

      {items === null ? <div className="small faint">读取中…</div> : null}
      {items?.map((item) => (
        <div className="cap" key={item.name}>
          <div className="cap__text">
            <div className="cap__label">
              <span className="mono">{item.name}</span>
              <span className="faint small">
                {' · '}
                {item.has_value ? '已填值' : '未填值'}
              </span>
            </div>
            <div className="small faint">{item.description}</div>
            {editing === item.name ? (
              <div className="row" style={{ gap: 8, marginTop: 8 }}>
                <input
                  type="password"
                  autoComplete="off"
                  className="field__input mono"
                  placeholder="填写新值（不会回显）"
                  value={secret}
                  onChange={(event) => setSecret(event.target.value)}
                />
                <button
                  type="button"
                  className="btn btn--primary btn--tiny"
                  disabled={busy || !secret}
                  onClick={() => void saveValue(item.name)}
                >
                  保存
                </button>
                <button
                  type="button"
                  className="btn btn--ghost btn--tiny"
                  onClick={() => {
                    setEditing(null)
                    setSecret('')
                  }}
                >
                  取消
                </button>
              </div>
            ) : null}
          </div>
          {!readOnly && editing !== item.name ? (
            <div className="row" style={{ gap: 6 }}>
              <button
                type="button"
                className="btn btn--ghost btn--tiny"
                disabled={busy}
                onClick={() => {
                  setEditing(item.name)
                  setSecret('')
                  setError(null)
                }}
              >
                {item.has_value ? '改值' : '填值'}
              </button>
              <button
                type="button"
                className="btn btn--danger btn--tiny"
                disabled={busy}
                onClick={() => remove(item.name)}
              >
                删除
              </button>
            </div>
          ) : null}
        </div>
      ))}
      {items?.length === 0 ? <div className="small faint">尚未登记任何环境变量。</div> : null}

      {!readOnly ? (
        <div className="row" style={{ gap: 8, marginTop: 10 }}>
          <input
            className="field__input mono"
            placeholder="变量名，如 UA_LLM_API_KEY"
            value={name}
            onChange={(event) => setName(event.target.value)}
          />
          <input
            className="field__input"
            placeholder="用途描述（不要写值）"
            value={description}
            onChange={(event) => setDescription(event.target.value)}
          />
          <button
            type="button"
            className="btn btn--primary btn--tiny"
            disabled={busy || !name.trim() || !description.trim()}
            onClick={() => void create()}
          >
            登记
          </button>
        </div>
      ) : null}

      {error !== null ? <div className="small cap__error">{error}</div> : null}
      {notice ? <div className="small settings__notice">{notice}</div> : null}
    </section>
  )
}
