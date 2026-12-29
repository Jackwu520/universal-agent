import { useEffect, useState } from 'react'

import { api } from '../../core/api/client'
import type { AgentCard, AgentHubView } from '../../core/contracts/types'
import { Icon } from '../../shared/Icon'
import { Modal } from '../../shared/Modal'

interface AgentHubDialogProps {
  view: AgentHubView | null
  onClose: () => void
  onViewChange: (view: AgentHubView) => void
}

const CAP_LABEL: Record<string, string> = {
  headless: '无头运行',
  'stream-json': '流式输出',
  json: 'JSON 输出',
  mcp: 'MCP',
  pty: '终端交互',
  custom: '自定义',
}

const PROTOCOLS: Array<{ value: 'pty' | 'stream-json' | 'json'; label: string }> = [
  { value: 'pty', label: '终端交互（PTY）' },
  { value: 'stream-json', label: '流式 JSON（stream-json）' },
  { value: 'json', label: 'JSON 事件' },
]

function statusOf(agent: AgentCard): { text: string; tone: 'ok' | 'warn' | 'off' } {
  if (!agent.available) return { text: '未安装', tone: 'off' }
  if (!agent.configured) return { text: '已发现 · 未检测到配置', tone: 'warn' }
  return { text: '已就绪', tone: 'ok' }
}

function errorMessage(err: unknown): string {
  return err instanceof Error ? err.message : String(err)
}

/**
 * 智能体发现页（Agent Hub M0）：
 * 展示本机探测到的外部编码 CLI 与自定义智能体，支持重新探索、启用/停用、登记与移除。
 * 只做本地只读探测，不读取、不保存任何外部 CLI 的登录凭据。
 */
export function AgentHubDialog({ view, onClose, onViewChange }: AgentHubDialogProps) {
  const [busy, setBusy] = useState<string | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [adding, setAdding] = useState(false)
  const [name, setName] = useState('')
  const [command, setCommand] = useState('')
  const [description, setDescription] = useState('')
  const [protocol, setProtocol] = useState<'pty' | 'stream-json' | 'json'>('pty')
  const [editing, setEditing] = useState<string | null>(null)
  const [overrideDraft, setOverrideDraft] = useState('')
  const [loading, setLoading] = useState(view === null)

  useEffect(() => {
    if (view !== null) {
      setLoading(false)
      return
    }
    if (typeof api.agentHub !== 'function') {
      setLoading(false)
      return
    }
    let cancelled = false
    api
      .agentHub()
      .then((next) => {
        if (!cancelled) onViewChange(next)
      })
      .catch((err: unknown) => {
        if (!cancelled) setError(errorMessage(err))
      })
      .finally(() => {
        if (!cancelled) setLoading(false)
      })
    return () => {
      cancelled = true
    }
  }, [view, onViewChange])

  const run = async (key: string, action: () => Promise<AgentHubView>) => {
    if (busy) return
    setBusy(key)
    setError(null)
    try {
      onViewChange(await action())
    } catch (err) {
      setError(errorMessage(err))
    } finally {
      setBusy(null)
    }
  }

  const submitOverride = async (agentId: string) => {
    if (busy) return
    const clean = overrideDraft.trim()
    setBusy(`command:${agentId}`)
    setError(null)
    try {
      const next = await api.setAgentCommand(agentId, clean ? clean : null)
      onViewChange(next)
      setEditing(null)
    } catch (err) {
      setError(errorMessage(err))
    } finally {
      setBusy(null)
    }
  }

  const submitCustom = async () => {
    const cleanName = name.trim()
    const cleanCommand = command.trim()
    if (!cleanName) {
      setError('请填写智能体名称')
      return
    }
    if (!cleanCommand) {
      setError('请填写启动命令')
      return
    }
    if (busy) return
    setBusy('custom')
    setError(null)
    try {
      const next = await api.addCustomAgent({
        name: cleanName,
        command: cleanCommand,
        description: description.trim(),
        protocol,
      })
      onViewChange(next)
      setName('')
      setCommand('')
      setDescription('')
      setProtocol('pty')
      setAdding(false)
    } catch (err) {
      setError(errorMessage(err))
    } finally {
      setBusy(null)
    }
  }

  const items = view?.items ?? []
  const counts = view?.counts
  const scannedAt = view?.scanned_at

  return (
    <Modal
      onClose={onClose}
      label="智能体"
      className="agenthub__box"
      backdropClosable={!busy}
      escapeClosable={!busy}
    >
      <div className="agenthub__head">
        <div className="agenthub__heading">
          <h2 className="agenthub__title">智能体</h2>
          <p className="agenthub__hint">
            探索本机已安装的编码智能体；只读探测可执行文件与配置目录，不读取任何登录凭据。
          </p>
        </div>
        <div className="agenthub__headacts">
          <button
            type="button"
            className="btn"
            onClick={() => void run('scan', () => api.scanAgentHub())}
            disabled={busy !== null}
          >
            <Icon name="refresh" size={14} className={busy === 'scan' ? 'spin' : undefined} />
            {busy === 'scan' ? '探索中…' : '重新探索'}
          </button>
          <button
            type="button"
            className="icon-btn"
            onClick={onClose}
            aria-label="关闭智能体页"
            title="关闭（Esc）"
          >
            <Icon name="x" size={15} />
          </button>
        </div>
      </div>

      <div className="agenthub__meta">
        {loading
          ? '正在探索本机智能体…'
          : counts
            ? `共 ${counts.total} 个 · 已安装 ${counts.available} 个 · 已启用 ${counts.enabled} 个`
            : '尚未探索'}
        {scannedAt && !loading && <span className="agenthub__time">上次探索：{scannedAt}</span>}
      </div>

      {error && (
        <div className="agenthub__error" role="alert">
          <Icon name="alert" size={14} />
          <span>{error}</span>
        </div>
      )}

      <div className="agenthub__list" role="list" aria-label="发现的智能体">
        {!loading && items.length === 0 && (
          <p className="agenthub__empty">还没有发现任何智能体，可以点「重新探索」或登记一个自定义智能体。</p>
        )}
        {items.map((agent) => {
          const status = statusOf(agent)
          const toggling = busy === `toggle:${agent.id}`
          const removing = busy === `remove:${agent.id}`
          const savingCommand = busy === `command:${agent.id}`
          return (
            <div className="agentcard" role="listitem" key={agent.id}>
              <span className="agentcard__badge" aria-hidden="true">
                {(agent.name || '?').slice(0, 1).toUpperCase()}
              </span>
              <div className="agentcard__main">
                <div className="agentcard__titleline">
                  <strong className="agentcard__name">{agent.name}</strong>
                  <span className="agentcard__vendor">{agent.vendor}</span>
                  {agent.kind === 'custom' && <span className="agentcard__tag">自定义</span>}
                  {agent.kind === 'builtin' && agent.command && (
                    <span className="agentcard__tag">命令已覆盖</span>
                  )}
                  {agent.version && <span className="agentcard__version">{agent.version}</span>}
                </div>
                {agent.description && <p className="agentcard__desc">{agent.description}</p>}
                <div className="agentcard__statusline">
                  <span className={`agentcard__status is-${status.tone}`}>
                    <i aria-hidden="true" />
                    {status.text}
                  </span>
                  {agent.capabilities
                    .filter((cap) => cap !== 'custom' && cap !== agent.protocol)
                    .map((cap) => (
                      <span className="agentcard__cap" key={cap}>
                        {CAP_LABEL[cap] ?? cap}
                      </span>
                    ))}
                </div>
                {(agent.executable || agent.command) && (
                  <code className="agentcard__path" title={agent.executable ?? agent.command ?? ''}>
                    {agent.executable ?? agent.command}
                  </code>
                )}
                {editing === agent.id && (
                  <div className="agentcard__editor">
                    <input
                      type="text"
                      className="agentcard__input"
                      value={overrideDraft}
                      maxLength={300}
                      placeholder="留空恢复自动探测，例如 C:\Tools\codex.exe --profile work"
                      aria-label={`${agent.name} 启动命令`}
                      autoFocus
                      disabled={busy !== null}
                      onChange={(event) => setOverrideDraft(event.target.value)}
                      onKeyDown={(event) => {
                        if (event.key === 'Enter') void submitOverride(agent.id)
                        if (event.key === 'Escape') setEditing(null)
                      }}
                    />
                    <button
                      type="button"
                      className="btn btn--primary"
                      disabled={busy !== null}
                      onClick={() => void submitOverride(agent.id)}
                    >
                      {savingCommand ? '保存中…' : '保存'}
                    </button>
                    <button
                      type="button"
                      className="btn"
                      disabled={busy !== null}
                      onClick={() => setEditing(null)}
                    >
                      取消
                    </button>
                  </div>
                )}
              </div>
              <div className="agentcard__ops">
                <button
                  type="button"
                  className={`agentcard__toggle${agent.enabled ? ' is-on' : ''}`}
                  disabled={!agent.available || busy !== null}
                  aria-pressed={agent.enabled}
                  title={
                    agent.available
                      ? agent.enabled
                        ? '点击停用（不再显示在侧栏）'
                        : '点击启用（显示在侧栏）'
                      : '未安装，启用不可用'
                  }
                  onClick={() =>
                    void run(`toggle:${agent.id}`, () =>
                      api.setAgentEnabled(agent.id, !agent.enabled),
                    )
                  }
                >
                  {toggling ? '处理中…' : agent.enabled ? '已启用' : '启用'}
                </button>
                {agent.kind === 'builtin' && (
                  <button
                    type="button"
                    className="icon-btn"
                    title="覆盖启动命令（自动探测不到或想指定路径时使用）"
                    aria-label={`覆盖 ${agent.name} 的启动命令`}
                    disabled={busy !== null}
                    onClick={() => {
                      setEditing(agent.id)
                      setOverrideDraft(agent.command ?? '')
                      setError(null)
                    }}
                  >
                    <Icon name="pencil" size={13} />
                  </button>
                )}
                {agent.kind === 'custom' && (
                  <button
                    type="button"
                    className="icon-btn icon-btn--danger"
                    title="移除自定义智能体"
                    aria-label={`移除 ${agent.name}`}
                    aria-busy={removing}
                    disabled={busy !== null}
                    onClick={() =>
                      void run(`remove:${agent.id}`, () => api.removeCustomAgent(agent.id))
                    }
                  >
                    <Icon name="trash" size={13} />
                  </button>
                )}
              </div>
            </div>
          )
        })}
      </div>

      <div className="agenthub__foot">
        {adding ? (
          <div className="agenthub__form">
            <div className="agenthub__formhead">
              <strong>登记自定义智能体</strong>
              <button
                type="button"
                className="icon-btn"
                aria-label="收起自定义智能体表单"
                onClick={() => setAdding(false)}
                disabled={busy !== null}
              >
                <Icon name="x" size={13} />
              </button>
            </div>
            <label className="agenthub__field">
              名称
              <input
                type="text"
                value={name}
                maxLength={40}
                placeholder="例如：My Agent"
                autoFocus
                onChange={(event) => setName(event.target.value)}
              />
            </label>
            <label className="agenthub__field">
              启动命令
              <input
                type="text"
                value={command}
                maxLength={300}
                placeholder="例如：my-agent --headless"
                onChange={(event) => setCommand(event.target.value)}
              />
            </label>
            <div className="agenthub__row">
              <label className="agenthub__field">
                说明（可选）
                <input
                  type="text"
                  value={description}
                  maxLength={200}
                  placeholder="它擅长做什么"
                  onChange={(event) => setDescription(event.target.value)}
                />
              </label>
              <label className="agenthub__field agenthub__field--short">
                输出协议
                <select
                  value={protocol}
                  onChange={(event) =>
                    setProtocol(event.target.value as 'pty' | 'stream-json' | 'json')
                  }
                >
                  {PROTOCOLS.map((item) => (
                    <option key={item.value} value={item.value}>
                      {item.label}
                    </option>
                  ))}
                </select>
              </label>
            </div>
            <div className="agenthub__formfoot">
              <span className="agenthub__formhint">M0 只登记与显示，调用适配在后续阶段接入</span>
              <button
                type="button"
                className="btn btn--primary"
                onClick={() => void submitCustom()}
                disabled={busy !== null || !name.trim() || !command.trim()}
              >
                {busy === 'custom' ? '保存中…' : '保存'}
              </button>
            </div>
          </div>
        ) : (
          <button
            type="button"
            className="btn"
            onClick={() => {
              setAdding(true)
              setError(null)
            }}
            disabled={busy !== null}
          >
            <Icon name="plus" size={14} />
            登记自定义智能体
          </button>
        )}
      </div>
    </Modal>
  )
}
