import { useEffect, useRef, useState, type FormEvent } from 'react'
import { createPortal } from 'react-dom'

import { api, ApiError, errorText } from '../../core/api/client'
import type { ProjectTaskInput, SessionMeta, TaskOperationMode, TaskPolicy } from '../../core/contracts/types'
import { Icon } from '../../shared/Icon'
import { Modal } from '../../shared/Modal'
import { useLoader } from '../../shared/useLoader'
import { useOwner } from '../auth/ownerContext'
import {
  buildConditions, ConditionFields, emptyDraft, validateDraft, type ConditionDraft,
} from '../chat/GoalEditor'
import { checkSubmission, matchesSubmission } from './taskService'
import { TASK_OPERATION_LABEL, taskOperationMode, taskRounds } from './taskModel'

interface Props {
  sessions: SessionMeta[]
  currentId: string | null
  onRefresh: () => void
  onView: (id: string) => void
}

interface Draft {
  root: string
  sid: string
  name: string
  objective: string
  rounds: string
  operationMode: TaskOperationMode
  rows: ConditionDraft[]
}

interface Pending {
  id: string
  input?: ProjectTaskInput
  found?: { name: string; root: string; message: string }
}

const PERMISSION = { readonly: '只读', ask: '询问', allow: '允许', deny: '拒绝' }
const DRIVER = {
  disabled: '驱动已关闭，重新启用后才可能执行',
  'confirm-required': '后台命令及破坏性操作需确认',
  'unattended-allowed': '允许无人值守执行，仍受工具策略限制',
}

function policyAvailable(policy: TaskPolicy | null): policy is Required<TaskPolicy> {
  return !!policy?.available && policy.project_task_binding === true && policy.project_round_budget === true
    && policy.project_operation_modes === true
    && Object.hasOwn(PERMISSION, policy.effective_permission_mode ?? '')
    && Object.hasOwn(DRIVER, policy.background_execution_policy ?? '')
    && Number.isInteger(policy.background_max_steps) && (policy.background_max_steps ?? 0) > 0
    && typeof policy.full_auto_no_ask === 'boolean'
}

function eligible(meta: SessionMeta): meta is SessionMeta & { cwd: string } {
  return !!meta.cwd && !!meta.session_id && !meta.readonly && !meta.personal && !meta.parent_session
    && meta.kind === 'chat' && !meta.agent_id
}

function startDraft(sessions: SessionMeta[], currentId: string | null): Draft {
  const active = sessions.find(meta => meta.session_id === currentId && eligible(meta))
  return { root: active?.cwd ?? '', sid: active?.session_id ?? '', name: '', objective: '', rounds: '20', operationMode: 'read_only', rows: emptyDraft(true).rows }
}

function buildSubmission(draft: Draft): ProjectTaskInput {
  const name = draft.name.trim()
  if (!name || name.length > 240) throw new Error('请填写 1–240 字的任务名称。')
  const operationMode = taskOperationMode(draft.operationMode)
  if (!operationMode) throw new Error('请选择可核对的任务操作上限。')
  const limit = taskRounds(draft.rounds)
  if (!limit) throw new Error('任务总轮数须为 1–10000 的整数。')
  const rows = draft.rows.map(row => ({ ...row, path: row.path.trim().replaceAll('\\', '/') }))
  const invalid = validateDraft({ objective: draft.objective, rows, maxRounds: '', note: '' })
  if (invalid) throw new Error(invalid)
  if (!rows.length) throw new Error('至少添加一条文件完成条件。')
  for (const [index, row] of rows.entries()) {
    if (row.kind === 'command_exit_zero' || row.command || row.timeoutS) throw new Error('项目任务只支持文件条件。')
    if (!row.path || row.path === '.' || row.path.endsWith('/') || row.path.includes(':') || row.path.length > 500) {
      throw new Error(`第 ${index + 1} 条条件需要项目内的相对文件路径，最多 500 字。`)
    }
    if (row.value.length > 20000) throw new Error(`第 ${index + 1} 条比对文本不得超过 20000 字。`)
  }
  const conditions = buildConditions(rows)
  return {
    task_id: `project-${crypto.randomUUID()}`, session_id: draft.sid, workspace_root: draft.root,
    name, objective: draft.objective.trim(), conditions, round_limit: limit, operation_mode: operationMode,
    deliverables: [...new Set(conditions.map(condition => condition.path))],
  }
}

/** 标签页只保留不具备授权能力的随机编号，不存目标、路径、验收文本或设备凭据。 */
function remembered(key: string): Pending | undefined {
  try {
    const id = sessionStorage.getItem(key)
    if (id && /^project-[a-f0-9-]{36}$/.test(id)) return { id }
  } catch { /* 无法写入核对编号时，提交前会明确拒绝。 */ }
}

function rejection(error: unknown): string | null {
  if (!(error instanceof ApiError)) return null
  if (error.status === 403) {
    if (error.code === 'LOCAL_LOOPBACK_ONLY') return '当前入口只允许读取，请在本机工作台创建。'
    if (error.code === 'TASK_ROOT_FORBIDDEN') return '项目目录不可用，请检查挂载或重新选择会话。'
    if (error.code === 'TASK_PATH_FORBIDDEN') return '文件路径受保护，请修改完成条件。'
  }
  if (error.status === 422) return '服务端拒绝了任务字段，请检查目标、文件条件和长度。'
  if (error.status === 404) return '项目会话已失效或不可访问，请刷新会话。'
  if (error.status === 400 || (error.status === 409 && ['TASK_CONFLICT', 'SESSION_BUSY', 'WORKSPACE_MISMATCH'].includes(error.code ?? ''))) {
    return error.message
  }
  return null
}

export function TaskCreateDialog(props: Props) {
  const owner = useOwner()
  const storageKey = `ua.pending-project-task:${owner?.session.owner_id ?? 'local'}`
  return <OwnerTaskDialog key={storageKey} {...props} storageKey={storageKey} />
}

function OwnerTaskDialog({ storageKey, ...props }: Props & { storageKey: string }) {
  const [pending, setPending] = useState(() => remembered(storageKey))
  const [open, setOpen] = useState(false)
  const opener = useRef<HTMLButtonElement>(null)
  const close = () => {
    setOpen(false)
    opener.current?.focus()
  }
  return <>
    <button ref={opener} type="button" className="btn btn--primary" onClick={() => setOpen(true)}>
      <Icon name={pending ? 'refresh' : 'plus'} size={15} />
      {pending ? '核对新任务' : '新建任务'}
    </button>
    {open && createPortal(
      <TaskForm {...props} storageKey={storageKey} pending={pending} onPending={setPending} onClose={close} />,
      document.body,
    )}
  </>
}

function TaskForm({ sessions, currentId, onRefresh, onView, storageKey, pending, onPending, onClose }: Props & {
  storageKey: string
  pending?: Pending
  onPending: (next: Pending | undefined) => void
  onClose: () => void
}) {
  const [draft, setDraft] = useState(() => startDraft(sessions, currentId))
  const [busy, setBusy] = useState(false)
  const [problem, setProblem] = useState('')
  const [review, setReview] = useState(false)
  const [policyRevoked, setPolicyRevoked] = useState(false)
  const active = useRef(true)
  const writing = useRef(false)
  const heading = useRef<HTMLDivElement>(null)
  const rejected = useRef<HTMLDivElement>(null)
  const policyRead = useRef<Promise<TaskPolicy> | null>(null)
  const policy = useLoader(() => {
    policyRead.current ??= api.taskPolicy().finally(() => { policyRead.current = null })
    return policyRead.current
  })
  const canSubmit = !review && !policyRevoked && !policy.loading && !policy.error && policyAvailable(policy.data)
  const candidates = sessions.filter(eligible)
  const roots = [...new Set(candidates.map(meta => meta.cwd))]
  const choices = candidates.filter(meta => meta.cwd === draft.root)
  const selected = choices.find(meta => meta.session_id === draft.sid)
  const edit = (patch: Partial<Draft>) => { setDraft(prev => ({ ...prev, ...patch })); if (!review) setProblem('') }
  useEffect(() => {
    active.current = true
    return () => { active.current = false }
  }, [])
  useEffect(() => {
    if (review || policyRevoked) rejected.current?.focus()
    else heading.current?.focus()
  }, [pending?.id, review, policyRevoked])

  function clearPointer(id: string) {
    try {
      if (sessionStorage.getItem(storageKey) === id) sessionStorage.removeItem(storageKey)
    } catch { /* 多保留一个编号只会触发只读核对。 */ }
    onPending(undefined)
  }

  async function check(original: Pending) {
    try {
      const row = await checkSubmission(original.id, original.input)
      if (!active.current) return
      onPending({ ...original, found: {
        name: row.name!, root: row.cwd!,
        message: original.input ? '已查到与本次提交一致的任务。' : '已找到同号任务，请打开详情核对。',
      } })
      onRefresh()
    } catch (error) {
      if (active.current) setProblem(`暂时无法确认提交结果。${errorText(error)} 请按原编号核对，不要重复提交。`)
    }
  }

  function submit(event: FormEvent) {
    event.preventDefault()
    if (!pending && canSubmit) void run()
  }

  // 只读核对必须显式传入原编号；表单回车或连点不能把一次提交变成下一步操作。
  async function run(lookup?: Pending) {
    if (writing.current || lookup?.found) return
    writing.current = true
    setProblem('')
    setBusy(true)
    try {
      if (lookup) return await check(lookup)
      if (!selected) throw new Error('请重新确认项目会话和服务端策略。')
      const input = buildSubmission(draft)
      const original = { id: input.task_id, input }
      try {
        const previous = remembered(storageKey)
        if (previous) { onPending(previous); return }
        sessionStorage.setItem(storageKey, original.id)
      } catch { throw new Error('此标签页无法保留核对编号，未发送任务。请允许会话存储后重试。') }
      onPending(original)
      try {
        const response = await api.createTask(input)
        if (!active.current) return
        if (matchesSubmission(input, response?.task)) {
          onPending({ ...original, found: { name: input.name, root: input.workspace_root, message: '任务已登记，执行进度以任务详情为准。' } })
          onRefresh()
          return
        }
      } catch (error) {
        if (!active.current) return
        const message = rejection(error)
        if (message) {
          clearPointer(original.id)
          if (error instanceof ApiError && error.code === 'LOCAL_LOOPBACK_ONLY') setPolicyRevoked(true)
          else setReview(true)
          setProblem(message)
          onRefresh()
          return
        }
        if (error instanceof ApiError && (error.status === 401 || error.status === 403)) {
          setProblem('访问被拒绝，请核对登录、目录和文件权限。未重新提交任务。')
          return
        }
      }
      if (active.current) await check(original)
    } catch (error) {
      if (active.current) setProblem(errorText(error))
    } finally {
      writing.current = false
      if (active.current) setBusy(false)
    }
  }

  return <Modal label="新建项目任务" className="dialog--wide taskcreate" onClose={onClose}
    backdropClosable={false} escapeClosable={!busy}>
    <div className="dialog__head" tabIndex={-1} ref={heading}>
      <div className="dialog__title"><Icon name="zap" size={17} />{pending ? '任务回执' : '新建项目任务'}</div>
      <div className="small faint">{pending ? '核对只读取服务端记录，不会再次发起任务。' : '使用内置智能体，在所选会话已绑定的项目中执行。'}</div>
    </div>
    <form className="taskcreate__form" onSubmit={submit}>
      <div className="dialog__body">
        {pending ? <div className="taskcreate__summary" role="status">
          <strong>{busy ? '正在确认提交结果…' : pending.found?.message ?? '提交结果待核对'}</strong>
          <code>{pending.id}</code>
          <span>{pending.found?.name ?? pending.input?.name}</span>
          <span>{pending.found?.root ?? pending.input?.workspace_root}</span>
          {pending.found ? <button key="view" type="button" className="btn btn--primary" onClick={event => {
            if (event.detail > 1 || writing.current) return
            clearPointer(pending.id)
            onClose()
            onView(pending.id)
          }}>查看任务</button> : <button key="lookup" type="button" className="btn btn--primary" disabled={busy}
            onClick={event => { if (event.detail <= 1) void run(pending) }}>按原编号核对</button>}
        </div> : <>
          <div className="taskcreate__grid">
            <label className="field"><span className="field__label">项目目录</span>
              <select className="field__input" aria-label="项目目录" value={draft.root} onChange={e => edit({ root: e.target.value, sid: '' })}>
                <option value="">选择已绑定的项目</option>
                {draft.root && !roots.includes(draft.root) && <option disabled value={draft.root}>原项目已失效</option>}
                {roots.map(root => <option key={root} value={root}>{root}</option>)}
              </select>
            </label>
            <label className="field"><span className="field__label">所属会话</span>
              <select className="field__input" aria-label="所属会话" value={draft.sid} disabled={!choices.length} onChange={e => edit({ sid: e.target.value })}>
                <option value="">选择会话</option>
                {draft.sid && !selected && <option disabled value={draft.sid}>原会话已变化</option>}
                {choices.map(meta => <option key={meta.session_id} value={meta.session_id}>{meta.title || '未命名'} · {meta.session_id}</option>)}
              </select>
            </label>
          </div>
          <div className="taskcreate__binding">
            <span>{!roots.length ? '暂无可选项目。请在对话中为内置智能体挂载项目目录。' : draft.sid && !selected ? '项目或会话已变化，请重新选择。' : draft.root || '只列出已绑定项目的普通会话。'}</span>
            <button type="button" className="btn btn--tiny" onClick={onRefresh}>刷新会话</button>
          </div>
          <label className="field"><span className="field__label">任务名称</span>
            <input className="field__input" maxLength={240} value={draft.name} placeholder="例如：核对项目文档" onChange={e => edit({ name: e.target.value })} />
          </label>
          <label className="field"><span className="field__label">执行目标</span>
            <textarea className="field__input goalform__textarea" maxLength={2000} rows={3} value={draft.objective}
              placeholder="说明要做什么、交付什么文件" onChange={e => edit({ objective: e.target.value })} />
          </label>
          <label className="field"><span className="field__label">允许操作</span>
            <select className="field__input" aria-label="允许操作" value={draft.operationMode}
              onChange={e => edit({ operationMode: taskOperationMode(e.target.value) ?? 'read_only' })}>
              {Object.entries(TASK_OPERATION_LABEL).map(([value, label]) => <option key={value} value={value}>{label}</option>)}
            </select>
            <span className="taskdetail__faint">只读：不改文件、不运行命令。限定编辑：仅当前项目的文件写入、编辑和补丁提议。受控执行：额外允许命令入口，仍需通过系统权限、审批与隔离检查。</span>
          </label>
          <label className="field"><span className="field__label">任务总轮数</span>
            <input className="field__input" inputMode="numeric" value={draft.rounds}
              onChange={e => edit({ rounds: e.target.value })} />
          </label>
          <ConditionFields filesOnly rows={draft.rows} onChange={rows => edit({ rows })} />
          <div className="taskcreate__summary">
            {policy.loading ? '正在读取服务端策略…' : policyRevoked ? '本机创建资格已失效，请重新读取策略。' : policy.error || !policyAvailable(policy.data) ? <>
              <span>{policy.error ? errorText(policy.error) : policy.data?.project_task_binding === false ? '仅本机可创建项目任务。' : '未取得项目绑定与执行策略，不能提交。'}</span>
            </> : <>
              <span>任务操作上限：{TASK_OPERATION_LABEL[draft.operationMode]}。与系统权限取交集；创建后不因恢复、追加轮数或委派而扩大。</span>
              <strong>服务端权限：{PERMISSION[policy.data.effective_permission_mode]} · 后台配置每轮最多 {policy.data.background_max_steps} 步</strong>
              <span>{DRIVER[policy.data.background_execution_policy]}。{policy.data.full_auto_no_ask && '服务端已开启全自动配置。'}</span>
              <span>每次派发前计 1 轮，重启不清零。用完自动暂停，可手动追加。轮数不限制费用，也不授予额外权限。</span>
            </>}
            <button type="button" className="btn btn--tiny" disabled={policy.loading} onClick={() => {
              if (policyRevoked) { setPolicyRevoked(false); setProblem('') }
              void policy.reload()
            }}>重新读取策略</button>
          </div>
        </>}
        {problem && <div className="cap__error" role="alert" ref={rejected} tabIndex={-1}>{problem}</div>}
        {review && <button type="button" className="btn" onClick={event => {
          if (event.detail > 1) return
          setReview(false)
          setProblem('')
        }}>重新确认后允许提交</button>}
      </div>
      <div className="dialog__foot">
        <button type="button" className="btn taskcreate__close" disabled={busy} onClick={event => {
          if (event.detail > 1 || writing.current) return
          if (pending?.found) clearPointer(pending.id)
          onClose()
        }}>{pending ? '关闭' : '取消'}</button>
        {pending && !pending.found && !busy && <button type="button" className="btn btn--ghost" onClick={event => {
          if (event.detail > 1 || writing.current) return
          if (!window.confirm('只放弃本标签页的编号核对，不会停止已提交的任务。请先确认没有重复执行风险。')) return
          clearPointer(pending.id)
          onClose()
        }}>放弃核对</button>}
        {!pending && <button key="submit" type="submit" className="btn btn--primary" disabled={busy || !selected || !canSubmit}
          onClick={event => { if (event.detail > 1) event.preventDefault() }}>
          提交任务
        </button>}
      </div>
    </form>
  </Modal>
}
