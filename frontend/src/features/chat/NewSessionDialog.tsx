import { useMemo, useState } from 'react'

import type { AgentCard, GroupRouting } from '../../core/contracts/types'
import { Icon } from '../../shared/Icon'
import { Modal } from '../../shared/Modal'
import { useEscape } from '../../shared/useDismiss'

export interface NewSessionParticipantInput {
  agent_id: string
  name?: string | null
  role?: 'host' | 'member'
}

export interface NewSessionInput {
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
  onClose: () => void
  /** 创建成功后由调用方关闭弹层；失败时抛错，这里显示原因。 */
  onCreate: (input: NewSessionInput) => Promise<void>
  /** 已安装、已启用且已适配单聊的外部智能体（群聊可选参与者）。 */
  agents?: AgentCard[]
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
  { value: 'host', label: '主持人', hint: '只派发给主持人（阿墨）汇总' },
  { value: 'parallel', label: '并行全体', hint: '每位参与者各答一次' },
]

/**
 * 新建会话弹层：默认只建空白个人会话；也可以直接建「多智能体群聊」。
 *
 * 群聊需要挂在当前 Git 工作区上（共享只读 + 写令牌 + 独立 worktree），
 * 创建时选择参与者、路由方式与轮次预算；默认只读，需要改文件在群聊里领取写任务。
 */
export function NewSessionDialog({
  onClose,
  onCreate,
  agents = [],
  workspacePath = null,
}: NewSessionDialogProps) {
  const [kind, setKind] = useState<'chat' | 'group'>('chat')
  const [title, setTitle] = useState('')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [selected, setSelected] = useState<Record<string, boolean>>({
    [BUILTIN_OPTION.agent_id]: true,
  })
  const [hostId, setHostId] = useState('')
  const [routing, setRouting] = useState<GroupRouting>('mention')
  const [budgetText, setBudgetText] = useState('24')

  useEscape(!busy, onClose)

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
    if (!workspacePath) {
      setError('群聊需要先确认当前工作区：当前没有可用工作区（群聊会话建在当前 Git 仓库上）')
      return
    }
    if (chosen.length === 0) {
      setError('至少选择一位参与者')
      return
    }
    const budget = Number(budgetText)
    if (!Number.isInteger(budget) || budget < 1 || budget > 200) {
      setError('轮次预算需为 1–200 的整数')
      return
    }
    const host =
      chosen.find((option) => option.agent_id === hostId)?.agent_id ?? chosen[0].agent_id
    setBusy(true)
    try {
      await onCreate({
        title: title.trim() || '群聊',
        personal: false,
        workspaceRoot: workspacePath,
        kind: 'group',
        participants: chosen.map((option) => ({
          agent_id: option.agent_id,
          name: option.name,
          role: option.agent_id === host ? 'host' : 'member',
        })),
        routing,
        turnBudget: budget,
      })
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err))
      setBusy(false)
    }
  }

  return (
    <Modal
      onClose={onClose}
      label="新建会话"
      className="newsession__box"
      backdropClosable={!busy}
      escapeClosable={false}
    >
      <div className="newsession__head">
        <h2 className="newsession__title">新建会话</h2>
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

      <div className="newsession__modes" role="group" aria-label="会话类型">
        <button
          type="button"
          className={`newsession__mode${kind === 'chat' ? ' is-on' : ''}`}
          aria-pressed={kind === 'chat'}
          disabled={busy}
          onClick={() => setKind('chat')}
        >
          普通会话
        </button>
        <button
          type="button"
          className={`newsession__mode${kind === 'group' ? ' is-on' : ''}`}
          aria-pressed={kind === 'group'}
          disabled={busy}
          onClick={() => setKind('group')}
        >
          多智能体群聊
        </button>
      </div>

      <p className="newsession__hint">
        {kind === 'chat'
          ? '新会话默认不绑定项目。创建后可以随时在会话顶部选择电脑上的任意项目文件夹、切换工作区，或为这个会话创建独立 Git Worktree。'
          : '群聊共享只读：消息按路由派发给参与的外部编码智能体（与内置阿墨），需要审批的操作进入统一审批卡；需要改文件时在群聊里领取写任务（独立 Git worktree），提交 diff 后由你审阅再合并。'}
      </p>

      <label className="newsession__titlefield">
        <span>会话名称（可选）</span>
        <input
          type="text"
          value={title}
          maxLength={200}
          disabled={busy}
          placeholder={kind === 'group' ? '留空则命名为「群聊」' : '留空则命名为「个人会话」'}
          onChange={(event) => setTitle(event.target.value)}
          onKeyDown={(event) => {
            if (event.key === 'Enter') void submit()
          }}
        />
      </label>

      {kind === 'group' && (
        <div className="newsession__group">
          <div className="newsession__field">
            <span>工作区</span>
            <div className="newsession__workspace">
              {workspacePath || '当前没有工作区'}
            </div>
          </div>

          <div className="newsession__field">
            <span>参与者（{chosen.length}/8）</span>
            <div className="newsession__participants">
              {options.map((option) => (
                <label key={option.agent_id} className="newsession__participant">
                  <input
                    type="checkbox"
                    checked={Boolean(selected[option.agent_id])}
                    disabled={busy}
                    onChange={() => toggle(option.agent_id)}
                  />
                  <span className="newsession__participant-name">{option.name}</span>
                  <span className="newsession__participant-hint">{option.hint}</span>
                </label>
              ))}
              {agents.length === 0 && (
                <p className="newsession__note">
                  没有探测到已启用的外部智能体（Claude Code / Codex）：可在左侧「智能体」面板里发现并启用。
                </p>
              )}
            </div>
          </div>

          <div className="newsession__field newsession__field--row">
            <label>
              <span>主持</span>
              <select
                aria-label="群聊主持"
                value={chosen.some((option) => option.agent_id === hostId) ? hostId : (chosen[0]?.agent_id ?? '')}
                disabled={busy || chosen.length === 0}
                onChange={(event) => setHostId(event.target.value)}
              >
                {chosen.map((option) => (
                  <option key={option.agent_id} value={option.agent_id}>
                    {option.name}
                  </option>
                ))}
              </select>
            </label>
            <label>
              <span>路由</span>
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
            <label>
              <span>轮次预算</span>
              <input
                type="number"
                min={1}
                max={200}
                aria-label="轮次预算"
                value={budgetText}
                disabled={busy}
                onChange={(event) => setBudgetText(event.target.value)}
              />
            </label>
          </div>
        </div>
      )}

      {error && (
        <p className="newsession__error" role="alert">
          {error}
        </p>
      )}

      <div className="newsession__foot">
        <button type="button" className="btn" onClick={onClose} disabled={busy}>
          取消
        </button>
        <button
          type="button"
          className="btn btn--primary"
          onClick={() => void submit()}
          disabled={busy}
        >
          {busy ? '创建中…' : kind === 'group' ? '创建群聊' : '创建会话'}
        </button>
      </div>
    </Modal>
  )
}
