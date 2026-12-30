import { useMemo, useState } from 'react'

import { api, errorText } from '../../core/api/client'
import type { GroupRouting, GroupState, GroupTask } from '../../core/contracts/types'
import { Icon } from '../../shared/Icon'

import { MemberIcon } from './MemberIcon'

interface GroupBarProps {
  amoModel?: string
  onMention?: (name: string) => void
  sessionId: string
  group: GroupState
  /** 群聊正在派发/执行：暂停、领取、合并等操作交给后端返回 409，这里只做按钮禁用提示。 */
  busy: boolean
  /** 下一次发送使用的路由（默认取会话 meta.routing）。 */
  routing: GroupRouting
  onRoutingChange: (routing: GroupRouting) => void
  /** 任何群聊状态变更（暂停/合并/领取/拒绝）后用返回的 group 刷新界面；附一句提示。 */
  onChanged: (group: GroupState, message?: string) => void
  onError: (message: string) => void
  /** 合并会改动工作区文件（变更台账），让外层刷新变更审阅等视图。 */
  onRefresh: () => void
}

const STATUS_LABEL: Record<string, string> = {
  claimed: '进行中（可写）',
  submitted: '待审阅',
  merged: '已合并',
  rejected: '已拒绝',
}

const ROUTING_LABEL: Record<GroupRouting, string> = {
  mention: '@点名',
  host: '主持人',
  parallel: '并行全体',
}

/** 参与者可被 @ 的名字：内置阿墨用名字，外部 CLI 用卡片 id（与后端 mention 解析一致）。 */
function mentionOf(agentId: string, name: string): string {
  return agentId.startsWith('cli:') ? agentId.slice(4) : name
}

export function GroupMentions({ group, onMention }: Required<Pick<GroupBarProps, 'group' | 'onMention'>>) {
  return (
    <div className="group-mentions" aria-label="点名成员">
      {group.participants.map(({ agent_id, name }) => {
        const handle = mentionOf(agent_id, name || agent_id)
        return (
          <button type="button" key={agent_id} onClick={() => onMention(handle)}>
            @{handle}
          </button>
        )
      })}
    </div>
  )
}

function taskTitle(task: GroupTask): string {
  return task.title || task.task_id
}

/**
 * 群聊参与者条 + 写任务面板（Agent Hub M2/M3）。
 *
 * 只展示与操作群聊专属状态：参与者、暂停/预算、路由选择、写任务的领取/提交/审阅/合并。
 * 消息正文仍在普通时间线里，审批仍走统一审批卡（聚合了各参与者输出子会话的请求）。
 */
export function GroupBar({
  amoModel,
  onMention,
  sessionId,
  group,
  busy,
  routing,
  onRoutingChange,
  onChanged,
  onError,
  onRefresh,
}: GroupBarProps) {
  const [pending, setPending] = useState<string | null>(null)
  const [notes, setNotes] = useState<Record<string, string>>({})
  const [taskId, setTaskId] = useState('')
  const [claimTitle, setClaimTitle] = useState('')
  const [claimWho, setClaimWho] = useState('')

  const cliParticipants = useMemo(
    () => group.participants.filter((item) => item.agent_id.startsWith('cli:')),
    [group.participants],
  )
  const claimTarget = useMemo(() => {
    if (claimWho && cliParticipants.some((item) => item.agent_id === claimWho)) return claimWho
    return cliParticipants[0]?.agent_id ?? ''
  }, [claimWho, cliParticipants])

  const run = async (key: string, action: () => Promise<void>) => {
    if (pending) return
    setPending(key)
    try {
      await action()
    } catch (err) {
      onError(errorText(err))
    } finally {
      setPending(null)
    }
  }

  const togglePause = () =>
    run('pause', async () => {
      const res = await api.groupPauseAll(sessionId, !group.paused)
      onChanged(
        res.group,
        res.paused
          ? res.interrupted.length > 0
            ? `已全体暂停（中断 ${res.interrupted.length} 位在途参与者）`
            : '已全体暂停：之后不再发起新调用'
          : '已恢复群聊',
      )
    })

  const interrupt = (participantId: string, name: string) =>
    run(`interrupt:${participantId}`, async () => {
      await api.groupInterrupt(sessionId, participantId)
      onChanged(group, `已中断 ${name} 的在途调用`)
    })

  const claim = () =>
    run('claim', async () => {
      const id = taskId.trim()
      if (!id) {
        onError('先填一个写任务标识（字母、数字、下划线、连字符）')
        return
      }
      const res = await api.groupClaimTask(sessionId, id, {
        participant: claimTarget,
        title: claimTitle.trim(),
      })
      setTaskId('')
      setClaimTitle('')
      onChanged(
        res.group,
        `已为 ${res.task.participant_name || res.task.participant} 领取写任务 ${res.task.task_id}`,
      )
    })

  const submit = (task: GroupTask) =>
    run(`submit:${task.task_id}`, async () => {
      const res = await api.groupSubmitTask(sessionId, task.task_id, {
        summary: (notes[task.task_id] ?? '').trim(),
      })
      onChanged(res.group, `写任务 ${task.task_id} 已提交：请审阅 diff 后合并或拒绝`)
    })

  const merge = (task: GroupTask) =>
    run(`merge:${task.task_id}`, async () => {
      const res = await api.groupMergeTask(sessionId, task.task_id, {
        note: (notes[task.task_id] ?? '').trim() || undefined,
      })
      onChanged(
        res.group,
        `已合并 ${task.task_id}（${res.changes?.length ?? 0} 个文件改动，可在变更审阅里逐条撤销）`,
      )
      onRefresh()
    })

  const reject = (task: GroupTask) =>
    run(`reject:${task.task_id}`, async () => {
      const res = await api.groupRejectTask(sessionId, task.task_id, {
        note: (notes[task.task_id] ?? '').trim() || undefined,
      })
      onChanged(res.group, `已拒绝 ${task.task_id}：未写入工作区，写令牌已回收`)
    })

  return (
    <section className="groupbar" aria-label="多智能体群聊">
      <div className="groupbar__row groupbar__row--top">
        <span className={`groupbar__badge${group.paused ? ' is-paused' : ''}`}>
          {group.paused ? '已暂停' : '群聊'}
        </span>
        <span className="groupbar__budget" title="轮次预算：已用 / 总预算">
          预算 {group.used}/{group.budget}
        </span>
        <label className="groupbar__routing">
          <span>路由</span>
          <select
            aria-label="群聊路由方式"
            value={routing}
            disabled={busy || pending !== null}
            onChange={(event) => onRoutingChange(event.target.value as GroupRouting)}
          >
            {(Object.keys(ROUTING_LABEL) as GroupRouting[]).map((key) => (
              <option key={key} value={key}>
                {ROUTING_LABEL[key]}
              </option>
            ))}
          </select>
        </label>
        <button
          type="button"
          className="btn btn--sm"
          disabled={busy || pending !== null}
          onClick={() => void togglePause()}
        >
          {group.paused ? '恢复群聊' : '全体暂停'}
        </button>
      </div>

      <div className="groupbar__participants" aria-label="群聊参与者">
        {group.participants.map((participant) => {
          const name = participant.name || participant.agent_id
          const isHost = participant.role === 'host'
          const isWrite = participant.mode === 'write'
          const active = Boolean(participant.active) || Boolean(group.active?.[participant.agent_id])
          return (
            <span
              key={participant.agent_id}
              className={`group-chip${active ? ' is-active' : ''}${isWrite ? ' is-write' : ''}`}
              title={`输入 @${mentionOf(participant.agent_id, name)} 点名${
                participant.worktree ? ` · worktree：${participant.worktree}` : ''
              }`}
            >
              <MemberIcon id={participant.agent_id}/>
              {active && <span className="session-spin" aria-label={`${name} 正在执行`} />}
              {onMention && routing === 'mention' ? (
                <button
                  type="button"
                  className="group-chip__name"
                  aria-label={`点名 ${name}`}
                  onClick={() => onMention(mentionOf(participant.agent_id, name))}
                >
                  {name}
                </button>
              ) : (
                <span className="group-chip__name">{name}</span>
              )}
              <small className="member-model-name">
                {participant.agent_id === 'builtin:amo' ? amoModel ?? '跟随默认' : participant.model || '本机默认'}
              </small>
              <span className="group-chip__role">{isHost ? '主持' : '成员'}</span>
              <span className={`group-chip__mode${isWrite ? ' is-write' : ''}`}>
                {isWrite ? '可写' : '只读'}
              </span>
              {active && (
                <button
                  type="button"
                  className="group-chip__interrupt"
                  title={`中断 ${name} 的在途调用`}
                  aria-label={`中断 ${name}`}
                  onClick={() => void interrupt(participant.agent_id, name)}
                >
                  <Icon name="x" size={12} />
                </button>
              )}
            </span>
          )
        })}
      </div>

      {group.tasks.length > 0 && (
        <div className="groupbar__tasks" aria-label="写任务">
          {group.tasks.map((task) => {
            const files = task.files ?? []
            const working = pending !== null
            return (
              <div key={task.task_id} className={`group-task is-${task.status}`}>
                <div className="group-task__head">
                  <span className="group-task__title">{taskTitle(task)}</span>
                  <span className="group-task__id">#{task.task_id}</span>
                  <span className="group-task__who">{task.participant_name || task.participant}</span>
                  <span className={`group-task__status is-${task.status}`}>
                    {STATUS_LABEL[task.status] ?? task.status}
                  </span>
                </div>
                {task.branch && (
                  <div className="group-task__meta" title={task.worktree}>
                    worktree 分支 {task.branch}
                    {files.length > 0 ? ` · ${files.length} 个文件改动` : ''}
                  </div>
                )}
                {(task.status === 'claimed' || task.status === 'submitted') && (
                  <div className="group-task__actions">
                    <input
                      type="text"
                      className="group-task__note"
                      placeholder={
                        task.status === 'claimed' ? '提交说明（可选）' : '审阅备注（合并/拒绝时记录）'
                      }
                      aria-label={`${task.task_id} 备注`}
                      value={notes[task.task_id] ?? ''}
                      disabled={working}
                      onChange={(event) =>
                        setNotes((prev) => ({ ...prev, [task.task_id]: event.target.value }))
                      }
                    />
                    {task.status === 'claimed' && (
                      <button
                        type="button"
                        className="btn btn--sm"
                        disabled={working}
                        onClick={() => void submit(task)}
                      >
                        提交待审
                      </button>
                    )}
                    {task.status === 'submitted' && (
                      <>
                        <button
                          type="button"
                          className="btn btn--sm btn--primary"
                          disabled={working}
                          onClick={() => void merge(task)}
                        >
                          合并到工作区
                        </button>
                        <button
                          type="button"
                          className="btn btn--sm"
                          disabled={working}
                          onClick={() => void reject(task)}
                        >
                          拒绝
                        </button>
                      </>
                    )}
                  </div>
                )}
                {task.status === 'submitted' && task.diff && (
                  <details className="group-task__diffbox">
                    <summary>
                      审阅 diff
                      {task.diff_truncated ? '（已截断）' : ''}
                    </summary>
                    {task.summary && <p className="group-task__summary">{task.summary}</p>}
                    {files.length > 0 && (
                      <p className="group-task__files">{files.join('、')}</p>
                    )}
                    <pre className="group-task__diff">{task.diff}</pre>
                  </details>
                )}
                {(task.status === 'merged' || task.status === 'rejected') && task.note && (
                  <div className="group-task__note-text">{task.note}</div>
                )}
              </div>
            )
          })}
        </div>
      )}

      {cliParticipants.length > 0 ? (
        <div className="groupbar__claim">
          <input
            type="text"
            className="groupbar__claim-id"
            placeholder="写任务标识，如 feat-a"
            aria-label="新写任务标识"
            value={taskId}
            disabled={busy || pending !== null}
            onChange={(event) => setTaskId(event.target.value)}
          />
          <input
            type="text"
            className="groupbar__claim-title"
            placeholder="任务标题（可选）"
            aria-label="新写任务标题"
            value={claimTitle}
            disabled={busy || pending !== null}
            onChange={(event) => setClaimTitle(event.target.value)}
          />
          <select
            className="groupbar__claim-who"
            aria-label="领取写任务的参与者"
            value={claimTarget}
            disabled={busy || pending !== null}
            onChange={(event) => setClaimWho(event.target.value)}
          >
            {cliParticipants.map((item) => (
              <option key={item.agent_id} value={item.agent_id}>
                {item.name || item.agent_id}
              </option>
            ))}
          </select>
          <button
            type="button"
            className="btn btn--sm"
            disabled={busy || pending !== null}
            onClick={() => void claim()}
          >
            领取写任务
          </button>
        </div>
      ) : (
        <div className="groupbar__hint">
          当前没有外部 CLI 参与者：内置阿墨只读；加入 Claude Code / Codex 后可领取写任务在独立
          worktree 修改。
        </div>
      )}
    </section>
  )
}
