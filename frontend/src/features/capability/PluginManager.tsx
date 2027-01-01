import { useEffect, useRef, useState } from 'react'
import { api, errorText } from '../../core/api/client'
import type { LocalPlugin, LocalPluginPreview } from '../../core/contracts/types'
import { confirmRemove } from '../../shared/confirm'
import './pluginManager.css'

function PluginPanel({ plugin }: { plugin: LocalPlugin }) {
  const frame = useRef<HTMLIFrameElement>(null)
  const [token] = useState(() => crypto.randomUUID())
  const [navigated, setNavigated] = useState(false)
  const loads = useRef(0)
  const revoke = useRef(() => {})
  const toolsKey = JSON.stringify(plugin.panel_tools ?? [])
  useEffect(() => {
    const allowed: string[] = JSON.parse(toolsKey)
    const pending = new Set<string | number>()
    let alive = true
    let port: MessagePort | null = null
    const disconnect = () => {
      alive = false
      port?.close()
      port = null
      pending.clear()
      window.removeEventListener('message', connect)
    }
    const receive = (event: MessageEvent) => {
      if (!alive || !port) return
      const data = event.data
      if (!data || data.channel !== 'ua-plugin' || !['string', 'number'].includes(typeof data.id)) return
      if (pending.has(data.id) || pending.size >= 16) return
      const reply = (result?: unknown, error?: string) => {
        // Never post responses to contentWindow: navigation retains WindowProxy,
        // but the new document must not inherit the original document's port.
        if (alive) port?.postMessage({ channel: 'ua-plugin-result', id: data.id, result, error })
      }
      if (!allowed.includes(data.tool) || !data.arguments || typeof data.arguments !== 'object' || Array.isArray(data.arguments)) {
        reply(undefined, '插件界面操作未被授权')
        return
      }
      pending.add(data.id)
      void api.callPlugin(plugin.id, data.tool, data.arguments)
        .then(result => {
          if (result.is_error) throw new Error(result.text)
          try { reply(JSON.parse(result.text)) } catch { reply(result.text) }
        })
        .catch(err => reply(undefined, errorText(err)))
        .finally(() => pending.delete(data.id))
    }
    const connect = (event: MessageEvent) => {
      if (!alive || port || event.source !== frame.current?.contentWindow || event.origin !== 'null') return
      if (event.data?.channel !== 'ua-plugin-connect' || event.data.token !== token || event.ports.length !== 1) return
      port = event.ports[0]
      port.onmessage = receive
      port.start()
      window.removeEventListener('message', connect)
    }
    revoke.current = disconnect
    window.addEventListener('message', connect)
    return disconnect
  }, [plugin.id, toolsKey, token])
  if (navigated) return <p className="plugins__error" role="alert">插件界面发生了导航，连接已关闭。请关闭后重新打开。</p>
  return <iframe ref={frame} className="plugins__frame" title={`${plugin.name}管理界面`} src={`/plugins/${encodeURIComponent(plugin.id)}/panel?channel=${encodeURIComponent(token)}`} sandbox="allow-scripts" referrerPolicy="no-referrer" onLoad={() => {
    if (++loads.current > 1) { revoke.current(); setNavigated(true) }
  }} />
}

export function PluginManager() {
  const [plugins, setPlugins] = useState<LocalPlugin[] | null>(null)
  const [path, setPath] = useState('')
  const [preview, setPreview] = useState<LocalPluginPreview | null>(null)
  const [trusted, setTrusted] = useState(false)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [message, setMessage] = useState('')
  const [active, setActive] = useState<string | null>(null)
  const refresh = async () => setPlugins(await api.plugins())
  useEffect(() => {
    let alive = true
    if (typeof api.plugins !== 'function') { setError('当前后端尚未提供本地插件接口'); return }
    api.plugins().then(result => { if (alive) setPlugins(result) }).catch(err => { if (alive) setError(errorText(err)) })
    return () => { alive = false }
  }, [])
  const run = async (action: () => Promise<void>) => {
    setBusy(true); setError(null); setMessage('')
    try { await action() } catch (err) { setError(errorText(err)) } finally { setBusy(false) }
  }
  const opened = plugins?.find(plugin => plugin.id === active && plugin.runtime?.enabled)
  return (
    <section className="pagecard plugins" aria-label="本地插件">
      <div className="pagecard__head"><h3 className="pane__title">本地插件</h3><span className="plugins__badge">独立环境 · 按需安装</span></div>
      <p className="pane__hint">把知识库等可选模块装成独立插件，而不是主程序依赖。卸载默认保留插件数据与原始源码。</p>
      {error && <div className="plugins__error" role="alert">{error}</div>}
      {message && <div className="plugins__message" role="status">{message}</div>}
      <form className="plugins__install" onSubmit={event => { event.preventDefault(); void run(async () => { setPreview(await api.previewPlugin(path.trim())); setTrusted(false) }) }}>
        <label className="plugins__path"><span>本地插件目录</span><input value={path} onChange={event => { setPath(event.target.value); setPreview(null); setTrusted(false) }} placeholder="包含 plugin.json 的文件夹完整路径" disabled={busy} required /></label>
        <button className="btn btn--quiet" type="submit" disabled={busy || !path.trim()}>预览插件</button>
      </form>
      {preview && <div className="plugins__preview">
        <strong>{preview.name} <span className="small faint">v{preview.version}</span></strong><p>{preview.description}</p>
        <p className="plugins__warning">{preview.warning}</p>
        <label className="plugins__trust"><input type="checkbox" checked={trusted} onChange={event => setTrusted(event.target.checked)} disabled={busy} />我已审查并信任此插件，允许安装依赖和运行本地代码</label>
        <button className="btn btn--primary" disabled={busy || !trusted} onClick={() => void run(async () => {
          const installed = await api.installPlugin(preview.source, trusted)
          await refresh(); setPreview(null); setTrusted(false)
          setMessage(installed.runtime?.enabled ? '插件已安装并启用。' : `插件已安装，但尚未启用：${installed.runtime?.reason || installed.runtime?.last_error || '请检查外部工具总开关。'}`)
        })}>{busy ? '正在处理，请勿关闭…' : '安装到本机'}</button>
      </div>}
      <div className="plugins__listhead"><span className="small faint">{plugins ? `已安装 ${plugins.length} 个插件` : '正在读取插件…'}</span><button className="btn btn--quiet" disabled={busy} onClick={() => void run(refresh)}>刷新列表</button></div>
      {plugins?.length === 0 && <div className="plugins__empty">还没有安装插件。选择本地插件包，预览并确认信任后即可安装。</div>}
      <div className="plugins__cards">{plugins?.map(plugin => <article className="plugins__card" key={plugin.id}>
        <div className="plugins__identity"><strong>{plugin.name}</strong><span className="small faint">{plugin.version ? `v${plugin.version} · ` : ''}{plugin.runtime?.state_label || (plugin.runtime?.enabled ? '已启用' : '未启用')}</span></div>
        <p>{plugin.description}</p>{(plugin.error || plugin.runtime?.last_error) && <p className="plugins__error">{plugin.error || plugin.runtime?.last_error}</p>}
        {plugin.data_dir && <div className="plugins__data small faint">数据：{plugin.data_dir}</div>}
        <div className="plugins__actions">
          {plugin.panel && <button className="btn btn--quiet" disabled={busy || !plugin.runtime?.enabled} onClick={() => setActive(active === plugin.id ? null : plugin.id)}>{active === plugin.id ? '收起界面' : '打开插件'}</button>}
          <button className="btn btn--quiet" disabled={busy || !!plugin.error} onClick={() => void run(async () => { if (active === plugin.id) setActive(null); await api.setWorld(`mcp:${plugin.server_name}`, !plugin.runtime?.enabled); await refresh() })}>{plugin.runtime?.enabled ? '停用' : '启用'}</button>
          <button className="btn btn--quiet plugins__danger" disabled={busy || !!plugin.error} onClick={() => confirmRemove(plugin.name, `仅卸载插件环境和工具，不删除文档、索引与原始源码。\n数据保留在：${plugin.data_dir || '原插件数据目录'}`, () => { void run(async () => { if (active === plugin.id) setActive(null); const result = await api.uninstallPlugin(plugin.id); await refresh(); setMessage(result.warning || '插件已卸载，文档与索引已保留。') }) }, { kind: '插件' })}>卸载</button>
        </div>
      </article>)}</div>
      {opened && <div className="plugins__panel"><div className="plugins__panelhead"><strong>{opened.name}</strong><button className="btn btn--quiet" onClick={() => setActive(null)}>关闭界面</button></div><PluginPanel key={opened.id} plugin={opened} /></div>}
      <p className="pane__hint pane__hint--last">插件以当前用户权限运行，独立环境不是安全沙箱。安装需要下载包依赖；运行仍受“外部工具”管理开关约束。此处不会提交或推送任何模块到远程仓库。</p>
    </section>
  )
}
