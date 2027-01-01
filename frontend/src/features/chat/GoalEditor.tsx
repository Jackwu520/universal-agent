/**
 * 目标编辑器：用户侧创建/修订目标与**权威验收条件**（真实调用后端两个用户入口）。
 *
 * 为什么前端要有这个入口：`update_goal` 是模型工具，后端刻意禁止它写验收条件、
 * 改目标原文或清除用户目标；而"什么算完成"必须由用户说了算。后端已经提供了
 * `POST /sessions/{id}/goal` 与 `/goal/acceptance`（仅本机回环、CAS 修订），
 * 这里只做表单与错误解释，**不**在前端判定完成、不维护第二份目标状态——
 * 保存成功后只把后端返回的 goal 交回外层。
 */

import { useState } from 'react'

import { ApiError, api, errorText } from '../../core/api/client'
import type { AcceptanceCondition, Goal, GoalAmendInput } from '../../core/contracts/types'
import { Icon } from '../../shared/Icon'
import { Modal } from '../../shared/Modal'

export interface ConditionDraft {
  kind: AcceptanceCondition['kind']
  path: string
  value: string
  /** 仅 command_exit_zero：要执行的命令。 */
  command?: string
  /** 仅 command_exit_zero：超时秒数（字符串形式，空表示默认 120 秒）。 */
  timeoutS?: string
}

export interface GoalDraft {
  objective: string
  maxRounds: string
  rows: ConditionDraft[]
  note: string
}

const KINDS: Array<{
  value: AcceptanceCondition['kind']
  label: string
  needsValue: boolean
  /** 命令型条件：输入命令、工作目录与超时。 */
  needsCommand?: boolean
}> = [
  { value: 'file_exists', label: '文件存在', needsValue: false },
  { value: 'file_equals', label: '文件内容等于', needsValue: true },
  { value: 'file_contains', label: '文件内容包含', needsValue: true },
  { value: 'command_exit_zero', label: '命令退出码为 0', needsValue: false, needsCommand: true },
]

export const MAX_CONDITIONS = 20

function emptyRow(): ConditionDraft {
  return { kind: 'file_exists', path: '', value: '', command: '', timeoutS: '' }
}

export function emptyDraft(withFile = false): GoalDraft {
  return { objective: '', maxRounds: '', rows: withFile ? [emptyRow()] : [], note: '' }
}

export function draftFromGoal(goal: Goal): GoalDraft {
  return {
    objective: goal.objective,
    maxRounds: goal.max_rounds > 0 ? String(goal.max_rounds) : '',
    rows: (goal.acceptance?.conditions ?? []).map((cond) => ({
      kind: cond.kind,
      path: cond.path,
      value: cond.value ?? '',
      command: cond.command ?? '',
      timeoutS: cond.timeout_s != null ? String(cond.timeout_s) : '',
    })),
    note: '',
  }
}

/** 把表单行转成后端 `AcceptanceCondition[]`（空行忽略）。 */
export function buildConditions(rows: ConditionDraft[]): AcceptanceCondition[] {
  return rows
    .map((row): AcceptanceCondition => {
      if (row.kind === 'command_exit_zero') {
        const timeout = (row.timeoutS ?? '').trim()
        return {
          kind: row.kind,
          path: row.path.trim() || '.',
          command: (row.command ?? '').trim(),
          ...(timeout ? { timeout_s: Number(timeout) } : {}),
        }
      }
      return {
        kind: row.kind,
        path: row.path.trim(),
        ...(row.kind === 'file_exists' ? {} : { value: row.value }),
      }
    })
    .filter((cond) => cond.path.length > 0)
}

/** 提交前校验：返回中文错误文案，null 表示通过。 */
export function validateDraft(draft: GoalDraft): string | null {
  if (!draft.objective.trim()) return '目标内容不能为空'
  if (draft.objective.trim().length > 2000) return '目标内容不能超过 2000 字'
  if (draft.maxRounds.trim()) {
    const rounds = Number(draft.maxRounds)
    if (!Number.isInteger(rounds) || rounds < 1 || rounds > 1000) {
      return '轮次上限必须是 1–1000 的整数（留空表示使用后端默认值）'
    }
  }
  const active = draft.rows.filter(
    (row) => row.path.trim().length > 0 || row.value.length > 0 || (row.command ?? '').trim().length > 0,
  )
  if (active.length > MAX_CONDITIONS) return `验收条件最多 ${MAX_CONDITIONS} 条`
  for (const [index, row] of active.entries()) {
    const label = `第 ${index + 1} 条验收条件`
    if (row.kind === 'command_exit_zero') {
      if (!row.path.trim()) return `${label}缺少工作目录（可填 . 表示工作区根目录）`
      if (row.path.startsWith('/') || row.path.includes('..')) {
        return `${label}的路径必须是工作区内的相对路径，且不能包含 ".."`
      }
      if (!(row.command ?? '').trim()) return `${label}需要填写要执行的命令`
      const timeout = (row.timeoutS ?? '').trim()
      if (timeout) {
        const seconds = Number(timeout)
        if (!Number.isInteger(seconds) || seconds < 1 || seconds > 600) {
          return `${label}的超时秒数必须是 1–600 的整数（留空默认 120 秒）`
        }
      }
      continue
    }
    if (!row.path.trim()) return `${label}缺少文件路径`
    if (row.path.startsWith('/') || row.path.includes('..')) {
      return `${label}的路径必须是工作区内的相对路径，且不能包含 ".."`
    }
    if (row.kind !== 'file_exists' && row.value.length === 0) {
      return `${label}需要填写用于比对的文本`
    }
  }
  if (draft.note.length > 500) return '备注不能超过 500 字'
  return null
}

/**
 * 修订只提交**实际发生变化**的字段。
 *
 * 后端对目标原文/验收条件的任何变化都会让旧核验结论失效；无脑整包提交会让
 * "只改个轮次上限"也把已验证的结论作废。CAS 的 goal_id + revision 必须原样带上。
 */
export function buildAmendInput(goal: Goal, draft: GoalDraft): GoalAmendInput | null {
  const input: GoalAmendInput = { goal_id: goal.id, revision: goal.revision }
  const objective = draft.objective.trim()
  let changed = false
  if (objective !== goal.objective) {
    input.objective = objective
    changed = true
  }
  const rounds = draft.maxRounds.trim() ? Number(draft.maxRounds) : null
  if (rounds !== null && rounds !== goal.max_rounds) {
    input.max_rounds = rounds
    changed = true
  }
  const conditions = buildConditions(draft.rows)
  const previous = goal.acceptance?.conditions ?? []
  if (!conditionsEqual(conditions, previous)) {
    input.conditions = conditions
    changed = true
  }
  if (!changed) return null
  const note = draft.note.trim()
  if (note) input.note = note
  return input
}

export function conditionsEqual(a: AcceptanceCondition[], b: AcceptanceCondition[]): boolean {
  if (a.length !== b.length) return false
  return a.every(
    (cond, index) =>
      cond.kind === b[index].kind &&
      cond.path === b[index].path &&
      (cond.value ?? '') === (b[index].value ?? '') &&
      (cond.command ?? '') === (b[index].command ?? '') &&
      (cond.timeout_s ?? null) === (b[index].timeout_s ?? null),
  )
}

/** 解释后端对建/改目标的拒绝：回环限制、运行中、CAS 冲突各给一句人话。 */
export function goalMutationError(
  err: unknown,
  onStale?: () => void,
): { message: string; stale: boolean } {
  if (err instanceof ApiError) {
    if (err.status === 403 && err.code === 'LOCAL_LOOPBACK_ONLY') {
      return {
        message: '创建/修改目标只接受本机回环访问：请在本机浏览器或桌面端操作。',
        stale: false,
      }
    }
    if (err.status === 409) {
      if (err.code === 'GOAL_REVISION_MISMATCH' || err.code === 'GOAL_ID_MISMATCH') {
        onStale?.()
        return {
          message: '目标已被其他操作更新（修订号冲突）：已重新装入最新目标，请确认后重新修改。',
          stale: true,
        }
      }
      if (/running a turn/i.test(err.message)) {
        return { message: '会话正在运行一轮，请先等它结束或停止后再修改目标。', stale: false }
      }
      return { message: err.message, stale: false }
    }
  }
  return { message: errorText(err), stale: false }
}

/** 正式任务与旧 Goal 共用编辑行；命令型验收只对支持它的旧入口开放。 */
export function ConditionFields({ rows, onChange, filesOnly = false }: {
  rows: ConditionDraft[]
  onChange: (rows: ConditionDraft[]) => void
  filesOnly?: boolean
}) {
  const setRow = (index: number, patch: Partial<ConditionDraft>) =>
    onChange(rows.map((row, i) => i === index ? { ...row, ...patch } : row))
  const addRow = () => { if (rows.length < MAX_CONDITIONS) onChange([...rows, emptyRow()]) }
  const removeRow = (index: number) => onChange(rows.filter((_, i) => i !== index))
  return (
    <div className="field">
      <span className="field__label">
        {filesOnly ? '文件完成条件 · 全部满足才可通过程序核验' : `权威验收条件（可选，最多 ${MAX_CONDITIONS} 条；全部满足才算程序核验通过）`}
      </span>
      {!filesOnly && rows.length === 0 && (
        <span className="small faint">未设置条件：只能靠人工确认完成。</span>
      )}
      {filesOnly && rows.some(row => row.kind !== 'file_exists') && (
        <span className="small faint">比对文本保留首尾空格，换行按 LF 提交。</span>
      )}
      {rows.map((row, index) => {
        const meta = KINDS.find((item) => item.value === row.kind) ?? KINDS[0]
        return (
          <div className="goalform__row" key={index}>
            <select
              className="field__input goalform__kind"
              value={row.kind}
              aria-label={`验收条件 ${index + 1} 类型`}
              onChange={(event) => {
                const kind = event.target.value as ConditionDraft['kind']
                const next: Partial<ConditionDraft> = { kind }
                if (kind === 'command_exit_zero') {
                  // 命令型条件默认在工作区根目录执行。
                  if (!row.path.trim()) next.path = '.'
                  next.value = ''
                } else {
                  next.command = ''
                  next.timeoutS = ''
                }
                setRow(index, next)
              }}
            >
              {KINDS.filter(item => !filesOnly || !item.needsCommand).map((item) => (
                <option key={item.value} value={item.value}>
                  {item.label}
                </option>
              ))}
            </select>
            <input
              className="field__input"
              value={row.path}
              aria-label={`验收条件 ${index + 1} 路径`}
              placeholder={
                meta.needsCommand
                  ? '命令工作目录（相对工作区，默认 .）'
                  : '相对工作区的路径，例如 outputs/report.md'
              }
              onChange={(event) => setRow(index, { path: event.target.value })}
            />
            {meta.needsValue && (filesOnly ? (
              <textarea
                className="field__input goalform__textarea"
                rows={3}
                value={row.value}
                aria-label={`验收条件 ${index + 1} 期望文本`}
                placeholder="期望文本（可多行）"
                onChange={event => setRow(index, { value: event.target.value })}
              />
            ) : (
              <input
                className="field__input"
                value={row.value}
                aria-label={`验收条件 ${index + 1} 期望文本`}
                placeholder="期望文本"
                onChange={(event) => setRow(index, { value: event.target.value })}
              />
            ))}
            {meta.needsCommand && (
              <>
                <input
                  className="field__input"
                  value={row.command ?? ''}
                  aria-label={`验收条件 ${index + 1} 命令`}
                  placeholder="要执行的命令（退出码须为 0）"
                  onChange={(event) => setRow(index, { command: event.target.value })}
                />
                <input
                  className="field__input"
                  value={row.timeoutS ?? ''}
                  inputMode="numeric"
                  aria-label={`验收条件 ${index + 1} 超时秒数`}
                  placeholder="超时秒数（可选，默认 120）"
                  onChange={(event) => setRow(index, { timeoutS: event.target.value })}
                />
              </>
            )}
            <button
              type="button"
              className="icon-btn"
              onClick={() => removeRow(index)}
              aria-label={`删除验收条件 ${index + 1}`}
              title="删除这一条"
            >
              <Icon name="trash" size={14} />
            </button>
          </div>
        )
      })}
      <button
        type="button"
        className="btn btn--ghost btn--tiny"
        onClick={addRow}
        disabled={rows.length >= MAX_CONDITIONS}
      >
        <Icon name="plus" size={13} />
        添加验收条件
      </button>
    </div>
  )
}

interface GoalEditorProps {
  sessionId: string
  mode: 'create' | 'amend'
  goal?: Goal | null
  onSaved: (goal: Goal) => void
  onClose: () => void
  /** CAS 冲突时让外层重新拉一次会话详情（目标以落盘为准）。 */
  onStale?: () => void
}

export function GoalEditor({ sessionId, mode, goal, onSaved, onClose, onStale }: GoalEditorProps) {
  const [draft, setDraft] = useState<GoalDraft>(() =>
    mode === 'amend' && goal ? draftFromGoal(goal) : emptyDraft(),
  )
  const [error, setError] = useState<string | null>(null)
  const [notice, setNotice] = useState<string | null>(null)
  const [busy, setBusy] = useState(false)

  async function submit() {
    if (busy) return
    setError(null)
    setNotice(null)
    const invalid = validateDraft(draft)
    if (invalid) {
      setError(invalid)
      return
    }
    if (mode === 'amend') {
      if (!goal) return
      const input = buildAmendInput(goal, draft)
      if (!input) {
        setNotice('没有修改任何内容：目标、轮次与验收条件都与当前一致。')
        return
      }
      setBusy(true)
      try {
        const result = await api.amendGoal(sessionId, input)
        onSaved(result.goal)
        onClose()
      } catch (err: unknown) {
        const explained = goalMutationError(err, onStale)
        setError(explained.message)
      } finally {
        setBusy(false)
      }
      return
    }

    setBusy(true)
    try {
      const rounds = draft.maxRounds.trim() ? Number(draft.maxRounds) : null
      const result = await api.createGoal(sessionId, {
        objective: draft.objective.trim(),
        max_rounds: rounds,
        conditions: buildConditions(draft.rows),
        note: draft.note.trim() || null,
      })
      onSaved(result.goal)
      onClose()
    } catch (err: unknown) {
      setError(goalMutationError(err, onStale).message)
    } finally {
      setBusy(false)
    }
  }

  return (
    <Modal
      onClose={onClose}
      label="目标设置"
      className="dialog--wide"
      backdropClosable={false}
      escapeClosable={false}
    >
        <div className="dialog__head">
          <div className="dialog__title">
            <Icon name="zap" size={16} />
            <span>{mode === 'create' ? '设定目标' : '修改目标'}</span>
          </div>
          <div className="small faint" style={{ marginTop: 4 }}>
            由用户入口直接写入后端目标（权威验收条件只有这里能设）；模型工具不能改目标原文或验收条件。
          </div>
        </div>

        <div className="dialog__body goalform">
          <label className="field">
            <span className="field__label">目标内容</span>
            <textarea
              className="field__input goalform__textarea"
              value={draft.objective}
              rows={3}
              aria-label="目标内容"
              placeholder="要完成什么，以及怎样算完成"
              onChange={(event) => {
                setDraft((prev) => ({ ...prev, objective: event.target.value }))
                setNotice(null)
              }}
            />
          </label>

          <label className="field">
            <span className="field__label">轮次上限（可选，1–1000，留空用后端默认）</span>
            <input
              className="field__input"
              value={draft.maxRounds}
              inputMode="numeric"
              aria-label="轮次上限"
              onChange={(event) => {
                setDraft((prev) => ({ ...prev, maxRounds: event.target.value }))
                setNotice(null)
              }}
            />
          </label>

          <ConditionFields rows={draft.rows} onChange={rows => {
            setDraft(prev => ({ ...prev, rows }))
            setNotice(null)
          }} />

          <label className="field">
            <span className="field__label">备注（可选，写入目标/验收记录）</span>
            <input
              className="field__input"
              value={draft.note}
              aria-label="备注"
              maxLength={500}
              onChange={(event) => {
                setDraft((prev) => ({ ...prev, note: event.target.value }))
                setNotice(null)
              }}
            />
          </label>

          {mode === 'amend' && goal && (
            <p className="small faint">
              将按当前修订 r{goal.revision} 做 CAS 提交；修改目标原文或验收条件会让已有核验结论失效。
            </p>
          )}
          {error && (
            <div className="cap__error" role="alert">
              {error}
            </div>
          )}
          {notice && (
            <div className="small faint" role="status">
              {notice}
            </div>
          )}
        </div>

        <div className="dialog__foot">
          <button type="button" className="btn" onClick={onClose} disabled={busy}>
            取消
          </button>
          <button type="button" className="btn btn--primary" onClick={() => void submit()} disabled={busy}>
            <Icon name="check" size={14} />
            {mode === 'create' ? '创建目标' : '保存修改'}
          </button>
        </div>
    </Modal>
  )
}
