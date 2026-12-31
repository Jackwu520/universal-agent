import { useCallback, useEffect, useRef, useState, type FormEvent, type ReactNode } from 'react'

import { api, ApiError, errorText } from '../../core/api/client'
import { AUTH_CHECK, requestAuthCheck } from '../../core/api/request'
import type { LoginDevice } from '../../core/contracts/types'
import { useCopy } from '../../shared/useCopy'
import { useLoader } from '../../shared/useLoader'
import { TextDrafts } from '../chat/textDrafts'
import { AuthContext, useOwner, type OwnerView } from './ownerContext'
import './auth.css'

/** 不缓存凭据。身份过期时卸载业务树，保留同一所有者在本标签页里的两份原有草稿。 */
export function AuthBoundary({ children }: { children: ReactNode }) {
  const [status, setStatus] = useState<'checking' | 'login' | 'online' | 'error'>('checking')
  const [owner, setOwner] = useState<OwnerView | null>(null)
  const [problem, setProblem] = useState('')
  const [busy, setBusy] = useState(false)
  const [name, setName] = useState('')
  const [code, setCode] = useState('')
  const sequence = useRef(0)
  const checking = useRef(false)
  const writing = useRef(false)

  const invalidate = useCallback(() => {
    ++sequence.current
    checking.current = false
  }, [])

  const logout = useCallback(async () => {
    await api.logout()
    invalidate()
    setOwner(null)
    setProblem('')
    setStatus('login')
  }, [invalidate])

  const check = useCallback(async (background = false, afterExchange = false) => {
    if (checking.current) return
    checking.current = true
    const current = ++sequence.current
    try {
      const session = await api.identity()
      if (current !== sequence.current) return
      if (!session?.device?.id || !session.owner_id) throw new Error('服务端未返回有效的设备身份')
      setOwner(previous => previous?.session.owner_id === session.owner_id
        ? { ...previous, session }
        : { session, logout, drafts: new TextDrafts(), editorDrafts: new Map(), navigation: new Map(), submittedApprovals: new Set() })
      setProblem('')
      setStatus('online')
    } catch (error) {
      if (current !== sequence.current) return
      if (error instanceof ApiError && (error.status === 401 || error.code === 'ADMIN_TOKEN_INVALID')) {
        setProblem(afterExchange ? '未能确认登录，请检查浏览器是否允许同源 Cookie，获取新配对码后再试。' : '')
        setStatus('login')
      } else if (!background) {
        setProblem(navigator.onLine === false ? '当前设备离线，请检查网络。' : errorText(error))
        setStatus('error')
      }
    } finally {
      if (current === sequence.current) checking.current = false
    }
  }, [logout])

  useEffect(() => {
    void check()
    return invalidate
  }, [check, invalidate])

  useEffect(() => {
    if (status !== 'online' && status !== 'error') return
    const recheck = (event?: Event) => {
      if (writing.current) return
      // Post-write reconciliation must supersede any pre-write identity read.
      if (event instanceof CustomEvent && event.detail === true) invalidate()
      void check(status === 'online')
    }
    const visible = () => { if (document.visibilityState === 'visible') recheck() }
    window.addEventListener(AUTH_CHECK, recheck)
    window.addEventListener('online', recheck)
    document.addEventListener('visibilitychange', visible)
    return () => {
      window.removeEventListener(AUTH_CHECK, recheck)
      window.removeEventListener('online', recheck)
      document.removeEventListener('visibilitychange', visible)
    }
  }, [status, check, invalidate])

  async function pair(event: FormEvent) {
    event.preventDefault()
    if (checking.current || writing.current || !name.trim() || !code.trim()) return
    writing.current = true
    setBusy(true)
    setProblem('')
    try {
      await api.pairDevice(code.trim(), name.trim())
      setStatus('checking')
      // 用浏览器实际保存的 HttpOnly Cookie 重新取事实，不根据换票响应直接开放业务树。
      await check(false, true)
    } catch (error) {
      setProblem(errorText(error))
      // 写入回执丢失时只查询，不重发一次性码。
      if (error instanceof ApiError && (error.status === 0 || error.status >= 500)) await check(false, true)
    } finally {
      setCode('')
      writing.current = false
      setBusy(false)
    }
  }

  if (status === 'online' && owner) {
    return <AuthContext.Provider key={owner.session.device.id} value={owner}>{children}</AuthContext.Provider>
  }
  return (
    <main className="ua-login">
      <section className="ua-login__card" aria-labelledby="ua-login-title">
        <span className="ua-login__brand">Universal Agent</span>
        <h1 id="ua-login-title">{status === 'checking' ? '正在确认设备身份…' : status === 'error'
          ? '工作台暂时无法连接' : owner ? '登录已失效，请重新配对' : '连接个人工作台'}</h1>
        {status === 'login' && <>
          <p>在本机已登录的设备上打开「设置 → 常规 → 登录设备」，生成一次性配对码。首次使用请从本机桌面入口启动。</p>
          {owner && <p>本页草稿暂存于内存中，重新配对后可继续编辑。不会自动重发消息或命令。</p>}
          <form onSubmit={pair}>
            <label>设备名称<input required maxLength={60} value={name} onChange={e => setName(e.target.value)} placeholder="例如：我的手机" /></label>
            <label>一次性配对码<input required maxLength={128} autoComplete="off" type="password" value={code} onChange={e => setCode(e.target.value)} /></label>
            <button className="ua-auth-primary" disabled={busy || !code.trim() || !name.trim()}>{busy ? '正在配对…' : '配对并进入'}</button>
          </form>
        </>}
        {problem && <p className="ua-auth-error" role="alert">{problem}</p>}
        {status !== 'checking' && <button type="button" disabled={busy} onClick={() => { setStatus('checking'); void check() }}>重新检查连接</button>}
      </section>
    </main>
  )
}

function DeviceList({ owner, manage }: { owner: OwnerView; manage: boolean }) {
  const { data, error, loading, reload } = useLoader(() => manage ? api.loginDevices() : Promise.resolve(null))
  const [ticket, setTicket] = useState<{ code: string; until: number } | null>(null)
  const [now, setNow] = useState(Date.now)
  const [pending, setPending] = useState<LoginDevice | null>(null)
  const [busy, setBusy] = useState(false)
  const [message, setMessage] = useState('')
  const writing = useRef(false)
  const active = useRef(true)
  const { copy, copied } = useCopy()
  useEffect(() => {
    active.current = true
    return () => { active.current = false }
  }, [])
  useEffect(() => {
    if (!ticket) return
    const timer = window.setInterval(() => {
      const current = Date.now()
      setNow(current)
      if (current >= ticket.until) setTicket(null)
    }, 500)
    return () => window.clearInterval(timer)
  }, [ticket])

  async function act(device?: LoginDevice) {
    if (!active.current || writing.current || (!manage && (!device || device.id !== owner.session.device.id))) return
    writing.current = true
    setBusy(true)
    setMessage('')
    try {
      if (!device) {
        const start = Date.now()
        const next = await api.pairCode()
        if (!active.current) return
        setNow(Date.now())
        setTicket({ code: next.code, until: start + next.expires_in * 1000 })
      } else if (device.id === owner.session.device.id) {
        await owner.logout()
      } else {
        await api.revokeDevice(device.id)
        if (!active.current) return
        await reload()
      }
    } catch (err) {
      // Self-logout belongs to AuthBoundary, not this collapsible management UI.
      // Reconcile its unknown receipt even after unmount, without replaying DELETE.
      const selfLogout = device?.id === owner.session.device.id
      if (!active.current) {
        if (selfLogout) requestAuthCheck(true)
        return
      }
      setMessage(`操作未确认：${errorText(err)}。请核对最新设备状态。`)
      if (manage) await reload()
      if (active.current || selfLogout) requestAuthCheck(selfLogout)
    } finally {
      writing.current = false
      if (active.current) {
        setPending(null)
        setBusy(false)
      }
    }
  }

  const self = pending?.id === owner.session.device.id
  return (
    <div className="ua-devices__body">
      {manage ? <div className="ua-devices__actions">
        <button type="button" className="ua-auth-primary" disabled={busy || !!ticket} onClick={() => void act()}>生成配对码</button>
        <button type="button" disabled={busy || loading} onClick={() => { setNow(Date.now()); void reload() }}>刷新设备</button>
      </div> : <p>当前为远端或受限入口，仅可查看本设备并退出登录。配对和设备管理请前往本机工作台。</p>}
      {manage && ticket && ticket.until > now && <div className="ua-devices__ticket">
        <span>仅限本人使用 · 单次有效 · 最多 {Math.ceil((ticket.until - now) / 1000)} 秒</span>
        <code>{ticket.code}</code>
        <button type="button" onClick={async () => { if (!await copy(ticket.code)) setMessage('未能访问剪贴板，请手动复制配对码。') }}>{copied ? '已复制' : '复制配对码'}</button>
      </div>}
      {loading && <p role="status">正在核对设备…</p>}
      {!!error && <p role="alert" className="ua-auth-error">设备列表未更新：{errorText(error)}</p>}
      {message && <p role="alert" className="ua-auth-error">{message}</p>}
      {(manage ? data?.devices : [owner.session.device])?.map(device => {
        const current = device.id === (manage ? data?.current_id : owner.session.device.id)
        const state = device.revoked_at ? '已撤销' : Date.parse(device.expires_at) <= now ? '已过期' : ''
        return <div className="ua-devices__row" key={device.id}>
          <div><strong>{device.name}</strong>{current && <span> · 当前设备</span>}
            <small>{state || `有效至 ${new Date(device.expires_at).toLocaleString()}`} · {device.id.slice(-6)}</small></div>
          {!state && <button type="button" disabled={busy || loading} onClick={() => setPending(device)}>{current ? '退出登录' : '撤销授权'}</button>}
        </div>
      })}
      {pending && <div className="ua-devices__confirm" role="group" aria-label="确认设备操作">
        <p>{self ? '退出将断开连接，清除本页未保存的草稿。' : `撤销「${pending.name}」后，该设备需重新配对。`}已提交的后台任务不会因此停止。</p>
        <button type="button" disabled={busy} onClick={() => setPending(null)}>取消</button>
        <button type="button" className="ua-auth-error" disabled={busy} onClick={() => void act(pending)}>{self ? '确认退出' : '确认撤销'}</button>
      </div>}
    </div>
  )
}

export function LoginDevices() {
  const owner = useOwner()
  const [open, setOpen] = useState(false)
  if (!owner) return null
  const manage = owner.session.capabilities?.device_management === true
  return <section className="ua-devices" aria-label="登录设备">
    <button type="button" aria-expanded={open} onClick={() => setOpen(value => !value)}>
      <strong>登录设备</strong><span>{owner.session.device.name} · {open ? '收起' : manage ? '管理' : '查看'}</span>
    </button>
    {open && <DeviceList key={manage ? 'local' : 'limited'} owner={owner} manage={manage} />}
  </section>
}
