import { useEffect, useId, useMemo, useState } from 'react'

import { api } from '../../core/api/client'
import { MemberIcon } from './MemberIcon'
import type { ModelsView, AgentCard, GroupRouting, WorkspaceOption } from '../../core/contracts/types'
import { Icon } from '../../shared/Icon'
import { Modal } from '../../shared/Modal'
import { useEscape } from '../../shared/useDismiss'

import './teamCreate.css'

/** 比较两个本机路径是否指向同一目录（容忍 Windows 分隔符差异与结尾斜杠）。 */
function samePath(a: string, b: string): boolean {
  const norm = (value: string) => value.trim().replace(/\\/g, '/').replace(/\/+$/, '')
  return norm(a) === norm(b)
}

export interface NewSessionParticipantInput {
  model?: string
  agent_id: string
  name?: string | null
  role?: 'host' | 'member'
}

export interface NewSessionInput {
  modelId?: string | null
  title: string
  personal: boolean
  workspaceRoot?: string
  worktree?: boolean
  /** 会话类型：默认普通会话；group = 多智能体群聊（M2）。 */
  kind?: 'chat' | 'group'
  participants?: NewSessionParticipantInput[]
  routing?: GroupRouting
  turnBudget?: number
}

interface NewSessionDialogProps {
  editingTeam?: boolean
  onSaveTeam?: (input:NewSessionInput)=>void
  models?: ModelsView | null
  initialModelId?: string | null
  preset?: Pick<NewSessionInput,'title'|'participants'|'routing'|'turnBudget'|'modelId'>
  onRemember?: (team: NewSessionInput) => void
  initialKind?: 'chat' | 'group'
  onClose: () => void
  /** 创建成功后由调用方关闭弹层；失败时抛错，这里显示原因。 */
  onCreate: (input: NewSessionInput) => Promise<void>
  /** 已安装、已启用且已适配单聊的外部智能体（群聊可选参与者）。 */
  agents?: AgentCard[]
  /** 本机探测到的全部智能体（含未启用/未适配/未安装），用于解释哪些已安装但不能进群聊。 */
  allAgents?: AgentCard[]
  /** 重新探测本机智能体并刷新列表（可选）。 */
  onRefreshAgents?: () => Promise<void>
  /** 打开智能体面板：发现、启用或登记自定义智能体（可选）。 */
  onOpenAgents?: () => void
  /** 当前工作区（群聊会话必须建在 Git 工作区上使用）。 */
  workspacePath?: string | null
}

interface Option {
  agent_id: string
  name: string
  hint: string
}

const BUILTIN_OPTION: Option = { agent_id: 'builtin:amo', name: '阿墨', hint: '内置 · 只读' }

const ROUTINGS: Array<{ value: GroupRouting; label: string; hint: string }> = [
  { value: 'mention', label: '@点名', hint: '消息里 @某人 才派发（默认）' },
  { value: 'host', label: '主持人', hint: '只派发给所选主持人' },
  { value: 'parallel', label: '并行全体', hint: '每位参与者各答一次' },
]

/**
 * 新建会话弹层：默认只建空白个人会话；也可以直接建「多智能体群聊」。
 *
 * 群聊需要挂在当前 Git 工作区上（共享只读 + 写令牌 + 独立 worktree），
 * 创建时选择参与者、路由方式与轮次预算；默认只读，需要改文件在群聊里领取写任务。
 */
export function NewSessionDialog({
  editingTeam = false, onSaveTeam,
  initialKind = 'chat', preset, onRemember, models, initialModelId,
  onClose,
  onCreate,
  agents = [],
  allAgents = [],
  onRefreshAgents,
  onOpenAgents,
  workspacePath = null,
}: NewSessionDialogProps) {
  const teamId = useId()
  const [kind, setKind] = useState(initialKind)
  const [title, setTitle] = useState(preset?.title ?? '')
  const [amo, setAmo] = useState(preset?.modelId === undefined ? initialModelId ?? '' : preset.modelId ?? '')
  const [overrides, setOverrides] = useState<Record<string,string>>(() =>
    Object.fromEntries((preset?.participants ?? []).map(p=>[p.agent_id,typeof p.model === 'string' ? p.model : ''])))
  const [manual, setManual] = useState<Record<string,boolean>>({})
  const [remember, setRemember] = useState(false)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [selected, setSelected] = useState<Record<string, boolean>>({
    ...(preset?.participants ? Object.fromEntries(preset.participants.map(p=>[p.agent_id,true])) : {[BUILTIN_OPTION.agent_id]: true}),
  })
  const [hostId, setHostId] = useState(preset?.participants?.find(p=>p.role==='host')?.agent_id ?? '')
  const [routing, setRouting] = useState<GroupRouting>(preset?.routing ?? 'mention')
  const [budgetText, setBudgetText] = useState(String(preset?.turnBudget ?? 24))
  // —— 群聊工作区：创建时即可从已有工作区/本机任意文件夹里选 ——
  const [workspace, setWorkspace] = useState<string | null>(workspacePath)
  const [wsOptions, setWsOptions] = useState<WorkspaceOption[]>([])
  const [picking, setPicking] = useState(false)
  const [refreshing, setRefreshing] = useState(false)

  useEscape(!busy, onClose)

  // 当前工作区通常由父层异步加载；未手动改过时跟随它，改过之后以用户选择为准。
  useEffect(() => {
    setWorkspace((prev) => prev ?? workspacePath ?? null)
  }, [workspacePath])

  // 进入群聊模式时读取已登记的工作区列表；旧后端没有 /workspaces 时退回传入的当前工作区。
  useEffect(() => {
    if (kind !== 'group') return
    if (typeof api.workspaces !== 'function') return
    let cancelled = false
    Promise.resolve()
      .then(() => api.workspaces())
      .then((view) => {
        if (cancelled || !view) return
        setWsOptions((view.options ?? []).filter((item) => item.exists))
        setWorkspace((prev) => prev ?? (view.current || null))
      })
      .catch(() => {
        // 读取失败不影响用当前工作区创建群聊。
      })
    return () => {
      cancelled = true
    }
  }, [kind])

  const selectableWorkspaces = useMemo<WorkspaceOption[]>(() => {
    const list = [...wsOptions]
    if (workspace && !list.some((item) => samePath(item.path, workspace))) {
      const clean = workspace.replace(/\\/g, '/').replace(/\/+$/, '')
      list.unshift({
        path: workspace,
        name: clean.split('/').filter(Boolean).pop() || clean,
        current: false,
        exists: true,
      })
    }
    return list
  }, [wsOptions, workspace])

  const workspaceValue = useMemo(() => {
    if (!workspace) return ''
    const matched = selectableWorkspaces.find((item) => samePath(item.path, workspace))
    return matched ? matched.path : workspace
  }, [selectableWorkspaces, workspace])

  const pickFolder = async () => {
    if (busy || picking) return
    setPicking(true)
    setError(null)
    try {
      const picked = await api.pickWorkspaceFolder(workspace)
      if (!picked?.path) return
      const option = await api.addWorkspace(picked.path)
      setWsOptions((prev) => [...prev.filter((item) => !samePath(item.path, option.path)), option])
      setWorkspace(option.path)
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err))
    } finally {
      setPicking(false)
    }
  }

  const refreshAgents = async () => {
    if (!onRefreshAgents || refreshing) return
    setRefreshing(true)
    setError(null)
    try {
      await onRefreshAgents()
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err))
    } finally {
      setRefreshing(false)
    }
  }

  const otherInstalled = useMemo(() => {
    const listed = new Set(agents.map((agent) => agent.id))
    return allAgents
      .filter((agent) => agent.available && !listed.has(agent.id))
      .map((agent) => ({
        id: agent.id,
        name: agent.name,
        reason: agent.enabled ? '暂未适配群聊' : '已停用',
      }))
  }, [agents, allAgents])

  const options = useMemo<Option[]>(
    () => [
      BUILTIN_OPTION,
      ...agents.map((agent) => ({
        agent_id: `cli:${agent.id}`,
        name: agent.name,
        hint: `${agent.vendor} · 只读 / 可领取写任务`,
      })),
    ],
    [agents],
  )
  const chosen = options.filter((option) => selected[option.agent_id])

  const selectedHost = chosen.find(p=>p.agent_id === hostId) ?? chosen[0]
  const usingAmo = chosen.some(p=>p.agent_id === BUILTIN_OPTION.agent_id)
  const missingModel = amo && !models?.models.some(p=>p.id === amo)
  const toggle = (agentId: string) => {
    setSelected((prev) => ({ ...prev, [agentId]: !prev[agentId] }))
  }

  const submit = async () => {
    if (busy) return
    setError(null)
    if (kind === 'chat') {
      setBusy(true)
      try {
        await onCreate({ title: title.trim() || '个人会话', personal: true })
      } catch (err) {
        setError(err instanceof Error ? err.message : String(err))
        setBusy(false)
      }
      return
    }
    if (!editingTeam && !workspace) {
      setError('群聊需要先确认当前工作区：当前没有可用工作区（群聊会话建在当前 Git 仓库上）')
      return
    }
    if (chosen.length === 0) {
      setError('至少选择一位参与者')
      return
    }
    const blank = chosen.find(p=>manual[p.agent_id] && !overrides[p.agent_id]?.trim())
    if (blank) {
      setError(blank.name+' 的自定义模型 ID 不能为空，或请选择跟随本机配置')
      return
    }
    if (chosen.length > 8) {
      setError('最多选择 8 位参与者')
      return
    }
    if (usingAmo && missingModel) {
      setError('阿墨的模型档案不可用，请重新选择或跟随默认模型')
      return
    }
    for (const member of chosen) {
      if (member.agent_id === BUILTIN_OPTION.agent_id) continue
      const model = overrides[member.agent_id]?.trim()
      if (model && !/^[A-Za-z0-9][A-Za-z0-9._:/-]{0,95}$/.test(model)) {
        setError(member.name + ' 的模型 ID 需以字母或数字开头，最多 96 位，可包含 . _ : / -')
        return
      }
    }
    if (editingTeam && preset?.participants?.some(p=>!options.some(o=>o.agent_id===p.agent_id))) {
      setError('原团队有成员不可用，请先重新探测或启用，避免保存时丢失成员')
      return
    }
    if ((editingTeam || remember) && !title.trim()) {
      setError('保存为常用团队前，请填写会话名称')
      return
    }
    const budget = Number(budgetText)
    if (!Number.isInteger(budget) || budget < 1 || budget > 200) {
      setError('轮次预算需为 1–200 的整数')
      return
    }
    const host = selectedHost.agent_id
    setBusy(true)
    try {
      const input: NewSessionInput = {
        title: title.trim() || '群聊',
        personal: false,
        ...(!editingTeam && workspace ? {workspaceRoot:workspace} : {}),
        kind: 'group',
        ...(usingAmo && amo ? { modelId: amo } : {}),
        participants: chosen.map((option) => ({
          agent_id: option.agent_id,
          name: option.name,
          ...(option.agent_id !== BUILTIN_OPTION.agent_id && overrides[option.agent_id]?.trim()
            ? { model: overrides[option.agent_id].trim() } : {}),
          role: option.agent_id === host ? 'host' : 'member',
        })),
        routing,
        turnBudget: budget,
      }
      if (editingTeam) {
        if (!onSaveTeam) throw new Error('暂时无法保存团队')
        onSaveTeam(input)
        return
      }
      await onCreate(input)
      if (remember) onRemember?.(input)
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err))
      setBusy(false)
    }
  }

  const titleField = (
    <label className={kind === 'group' ? 'team-create__field' : 'newsession__titlefield'}>
      <span>{editingTeam ? '团队名称' : '会话名称（可选）'}</span>
      <input
        type="text"
        value={title}
        maxLength={200}
        disabled={busy}
        placeholder={editingTeam ? '请填写团队名称' : kind === 'group' ? '留空则命名为「群聊」' : '留空则命名为「个人会话」'}
        onChange={(event) => setTitle(event.target.value)}
        onKeyDown={(event) => {
          if (event.key === 'Enter') void submit()
        }}
      />
    </label>
  )
  const modeClass = kind === 'group' ? 'team-create__mode' : 'newsession__mode'

  return (
    <Modal
      onClose={onClose}
      label={editingTeam ? '编辑常用团队' : '新建会话'}
      className={kind === 'group' ? 'team-create' : 'newsession__box'}
      backdropClosable={!busy}
      escapeClosable={false}
    >
      <div className={kind === 'group' ? 'team-create__head' : 'newsession__head'}>
        {kind === 'group' ? (
          <>
            <span className="team-create__emblem" aria-hidden="true">
              <Icon name="users" size={23} />
            </span>
            <div className="team-create__heading">
              <h2 className="team-create__title">{editingTeam ? '编辑常用团队' : '组建协作团队'}</h2>
              <p className="team-create__intro">
                {editingTeam
                  ? '修改名称、成员或模型只影响以后创建的群聊。'
                  : '选好成员与协作方式，让不同的专长围绕同一个任务工作。'}
              </p>
            </div>
          </>
        ) : (
          <h2 className="newsession__title">新建会话</h2>
        )}
        <button
          type="button"
          className="icon-btn"
          onClick={onClose}
          aria-label="关闭新建会话"
          title="关闭（Esc）"
        >
          <Icon name="x" size={15} />
        </button>
      </div>

      {!editingTeam && (
      <div
        className={kind === 'group' ? 'team-create__modes' : 'newsession__modes'}
        role="group"
        aria-label="会话类型"
      >
        <button
          type="button"
          className={`${modeClass}${kind === 'chat' ? ' is-on' : ''}`}
          aria-pressed={kind === 'chat'}
          disabled={busy}
          onClick={() => setKind('chat')}
        >
          {kind === 'group' && <Icon name="message" size={14} />}
          普通会话
        </button>
        <button
          type="button"
          className={`${modeClass}${kind === 'group' ? ' is-on' : ''}`}
          aria-pressed={kind === 'group'}
          disabled={busy}
          onClick={() => setKind('group')}
        >
          {kind === 'group' && <Icon name="users" size={14} />}
          多智能体群聊
        </button>
      </div>
      )}

      {kind === 'chat' ? (
        <>
          <p className="newsession__hint">
            新会话默认不绑定项目。创建后可以随时在会话顶部选择电脑上的任意项目文件夹、切换工作区，或为这个会话创建独立 Git Worktree。
          </p>
          {titleField}
        </>
      ) : (
        <div className="team-create__body">
          <p className="team-create__notice">
            <Icon name="check" size={15} />
            <span>群聊共享只读目录。外部成员领取独立写任务后才能改文件，提交后由你审阅。</span>
          </p>

          <section className="team-create__section" aria-labelledby={`${teamId}-basics`}>
            <div className="team-create__sectionhead">
              <span className="team-create__step" aria-hidden="true">01</span>
              <div className="team-create__sectionheading">
                <h3 id={`${teamId}-basics`}>团队信息</h3>
                <p>给这次协作一个名字，并选择共享的项目目录。</p>
              </div>
            </div>
            <div className="team-create__basics">
              {titleField}
              {!editingTeam && (
                <div className="team-create__field">
                  <label htmlFor={`${teamId}-workspace`}>工作区</label>
                  <div className="team-create__workspace">
                    <select
                      id={`${teamId}-workspace`}
                      aria-label="群聊工作区"
                      aria-describedby={`${teamId}-workspace-hint`}
                      title={workspaceValue || undefined}
                      value={workspaceValue}
                      disabled={busy || picking}
                      onChange={(event) => setWorkspace(event.target.value || null)}
                    >
                      {!workspace && <option value="">当前没有工作区</option>}
                      {selectableWorkspaces.map((item) => (
                        <option key={item.path} value={item.path}>
                          {item.path}
                        </option>
                      ))}
                    </select>
                    <button
                      type="button"
                      className="btn btn--sm"
                      onClick={() => void pickFolder()}
                      disabled={busy || picking}
                      title="从电脑任意盘符选择项目文件夹"
                    >
                      <Icon name="folderOpen" size={14} />
                      {picking ? '等待选择…' : '选择文件夹…'}
                    </button>
                  </div>
                  <small id={`${teamId}-workspace-hint`} className="team-create__help">
                    领取写任务需要 Git 仓库根目录。
                  </small>
                </div>
              )}
            </div>
            {!editingTeam && onRemember && (
              <label className="team-create__remember">
                <input
                  type="checkbox"
                  checked={remember}
                  disabled={busy}
                  onChange={(event) => setRemember(event.target.checked)}
                />
                <span>保存为常用团队（同名覆盖，仅本机）</span>
              </label>
            )}
          </section>

          <section className="team-create__section" aria-labelledby={`${teamId}-members`}>
            <div className="team-create__sectionhead">
              <span className="team-create__step" aria-hidden="true">02</span>
              <div className="team-create__sectionheading">
                <h3 id={`${teamId}-members`}>参与者（{chosen.length}/8）</h3>
                <p>选择 1–8 位成员，选中后可分别指定模型和主持人。</p>
              </div>
              <div className="team-create__actions">
                {onRefreshAgents && (
                  <button
                    type="button"
                    className="team-create__link"
                    onClick={() => void refreshAgents()}
                    disabled={busy || refreshing}
                  >
                    <Icon name="refresh" size={13} />
                    {refreshing ? '探测中…' : '重新探测'}
                  </button>
                )}
                {onOpenAgents && (
                  <button
                    type="button"
                    className="team-create__link"
                    onClick={onOpenAgents}
                    disabled={busy}
                  >
                    智能体面板…
                    <Icon name="chevronRight" size={13} />
                  </button>
                )}
              </div>
            </div>
            <div className="team-create__members">
              {options.map(({ agent_id: id, name, hint }) => {
                const enabled = Boolean(selected[id])
                const builtin = id === BUILTIN_OPTION.agent_id
                const host = selectedHost?.agent_id === id
                const model = overrides[id] ?? ''
                const candidates = new Set((models?.models ?? [])
                  .filter(p => id === 'cli:codex' ? /openai|codex/i.test(p.provider) : /anthropic|claude/i.test(p.provider))
                  .map(p => p.model).filter(v => /^[A-Za-z0-9][A-Za-z0-9._:/-]{0,95}$/.test(v)))
                const saved = preset?.participants?.find(p => p.agent_id === id)?.model
                if (saved) candidates.add(saved)
                return (
                  <div
                    key={id}
                    className={`team-create__member${enabled ? ' is-selected' : ''}`}
                    role="group"
                    aria-label={`${name}成员设置`}
                  >
                    <div className="team-create__memberhead">
                      <label className="team-create__memberpick">
                        <input
                          type="checkbox"
                          checked={enabled}
                          aria-label={name}
                          disabled={busy || (!enabled && chosen.length >= 8)}
                          onChange={() => toggle(id)}
                        />
                        <MemberIcon id={id} />
                        <span className="team-create__identity">
                          <span className="team-create__membername">
                            <b>{name}</b>
                            {enabled && <span className="team-create__selected" aria-hidden="true">已加入</span>}
                          </span>
                          <small>{hint}</small>
                        </span>
                      </label>
                      {enabled && (
                        <button
                          type="button"
                          disabled={busy || host}
                          className="team-create__host"
                          aria-pressed={host}
                          onClick={() => setHostId(id)}
                        >
                          {host && <Icon name="check" size={12} />}
                          {host ? '主持人' : '设为主持'}
                        </button>
                      )}
                    </div>
                    {enabled && (
                      <div className="team-create__membermodel">
                        <span>模型</span>
                        {builtin ? (
                          <select aria-label="阿墨模型" value={amo} disabled={busy} onChange={e => setAmo(e.target.value)}>
                            <option value="">跟随默认 · {models?.models.find(p => p.id === models.default_id)?.model || '系统配置'}</option>
                            {missingModel && <option value={amo} disabled>原档案不可用，请重新选择</option>}
                            {models?.models.map(p => <option key={p.id} value={p.id}>{p.name} · {p.model}</option>)}
                          </select>
                        ) : (
                          <>
                            <select
                              aria-label={name + ' 模型'}
                              value={manual[id] ? '@custom' : model}
                              disabled={busy}
                              onChange={e => {
                                const value = e.target.value
                                setManual(prev => ({ ...prev, [id]: value === '@custom' }))
                                if (value !== '@custom') setOverrides(prev => ({ ...prev, [id]: value }))
                              }}
                            >
                              <option value="">跟随本机配置</option>
                              {[...candidates].map(v => <option value={v} key={v}>{v}</option>)}
                              <option value="@custom">输入模型 ID…</option>
                            </select>
                            {manual[id] && (
                              <input
                                type="text"
                                value={model}
                                disabled={busy}
                                maxLength={96}
                                placeholder="填写 CLI 支持的模型 ID"
                                aria-label={name + ' 模型 ID'}
                                onChange={e => setOverrides(prev => ({ ...prev, [id]: e.target.value }))}
                              />
                            )}
                          </>
                        )}
                      </div>
                    )}
                  </div>
                )
              })}
            </div>
            {chosen.length === 0 && (
              <p className="team-create__status" role="status">还没有选择成员。请至少勾选一位参与者。</p>
            )}
            {chosen.some(p => p.agent_id.startsWith('cli:')) && (
              <p className="team-create__help team-create__modeltip">
                外部模型建议来自本机同厂商档案和团队预设。仅传模型 ID，账号权限及密钥由各自的 CLI 管理。
              </p>
            )}
            {agents.length === 0 && (
              <div className="team-create__empty">
                <Icon name="users" size={20} />
                <div>
                  <strong>先从阿墨开始，也可以邀请更多成员</strong>
                  <p>没有探测到已启用的外部智能体（Claude Code / Codex）：可在「智能体」面板里发现并启用。</p>
                  {onRefreshAgents && <p>安装或启用后，点击上方「重新探测」更新成员列表。</p>}
                </div>
              </div>
            )}
            {otherInstalled.length > 0 && (
              <details className="team-create__other">
                <summary>其他已安装的智能体（{otherInstalled.length}）</summary>
                <p>
                  已安装但暂不能加入群聊：
                  {otherInstalled.map((item) => `${item.name}（${item.reason}）`).join('、')}。
                  群聊目前仅适配 Claude Code / Codex（需本机已安装并启用）。
                </p>
              </details>
            )}
            {preset?.participants?.some(p => !options.some(o => o.agent_id === p.agent_id)) && (
              <p className="team-create__status" role="status">部分预设成员不可用，仅会添加上方已勾选的成员。</p>
            )}
          </section>

          <section className="team-create__section" aria-labelledby={`${teamId}-rules`}>
            <div className="team-create__sectionhead">
              <span className="team-create__step" aria-hidden="true">03</span>
              <div className="team-create__sectionheading">
                <h3 id={`${teamId}-rules`}>协作方式</h3>
                <p>明确由谁回应，并为本次协作设置轮次上限。</p>
              </div>
            </div>
            <div className="team-create__settings">
              <label className="team-create__field">
                <span>主持人</span>
                <select
                  aria-label="群聊主持"
                  value={chosen.some((option) => option.agent_id === hostId) ? hostId : (chosen[0]?.agent_id ?? '')}
                  disabled={busy || chosen.length === 0}
                  onChange={(event) => setHostId(event.target.value)}
                >
                  {chosen.length === 0 && <option value="">请先选择成员</option>}
                  {chosen.map((option) => (
                    <option key={option.agent_id} value={option.agent_id}>
                      {option.name}
                    </option>
                  ))}
                </select>
              </label>
              <label className="team-create__field">
                <span>消息发给谁</span>
                <select
                  aria-label="默认路由"
                  value={routing}
                  disabled={busy}
                  onChange={(event) => setRouting(event.target.value as GroupRouting)}
                >
                  {ROUTINGS.map((item) => (
                    <option key={item.value} value={item.value} title={item.hint}>
                      {item.label}
                    </option>
                  ))}
                </select>
              </label>
              <label className="team-create__field">
                <span>最多轮次</span>
                <input
                  type="number"
                  min={1}
                  max={200}
                  aria-label="轮次预算"
                  aria-describedby={`${teamId}-budget-hint`}
                  value={budgetText}
                  disabled={busy}
                  onChange={(event) => setBudgetText(event.target.value)}
                />
              </label>
            </div>
            <p className="team-create__route" aria-live="polite">
              <Icon name="message" size={14} />
              <span>
                {routing === 'host' ? '只发给主持人 ' + (selectedHost?.name ?? '（未选择）') :
                  routing === 'parallel' ? '每条消息同时发给 ' + chosen.length + ' 位成员，每人回复一次。' :
                  '使用 @ 点名，只让指定的成员回复。'}
              </span>
            </p>
            <p id={`${teamId}-budget-hint`} className="team-create__help team-create__budgethint">轮次预算可设为 1–200 的整数。</p>
          </section>
        </div>
      )}

      {error && (
        <p className={kind === 'group' ? 'team-create__error' : 'newsession__error'} role="alert">
          {error}
        </p>
      )}

      <div className={kind === 'group' ? 'team-create__foot' : 'newsession__foot'}>
        {kind === 'group' && (
          <p className="team-create__summary" aria-live="polite">
            <Icon name="users" size={18} />
            <span>
              <strong>{chosen.length > 0 ? `已选 ${chosen.length} 位成员` : '尚未选择成员'}</strong>
              <small>{selectedHost ? `主持人 · ${selectedHost.name}` : '至少选择一位成员开始协作'}</small>
            </span>
          </p>
        )}
        <button type="button" className="btn" onClick={onClose} disabled={busy}>
          取消
        </button>
        <button
          type="button"
          className="btn btn--primary"
          onClick={() => void submit()}
          disabled={busy}
        >
          {kind === 'group' && <Icon name={busy ? 'loader' : 'plus'} size={16} />}
          {editingTeam ? '保存团队' : busy ? '创建中…' : kind === 'group' ? '创建群聊' : '创建会话'}
        </button>
      </div>
    </Modal>
  )
}
