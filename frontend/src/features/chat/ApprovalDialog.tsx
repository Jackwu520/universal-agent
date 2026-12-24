import { useEffect, useState } from 'react'

import type { ApprovalRequest, JsonValue } from '../../core/contracts/types'
import { Icon } from '../../shared/Icon'

interface ApprovalDialogProps {
  request: ApprovalRequest
  queued: number
  onDecide: (approved: boolean, applyToSession: boolean) => void
}

const DANGER_CLASS: Record<string, string> = {
  read: 'badge--read',
  write: 'badge--write',
  exec: 'badge--exec',
  // 复用既有 seal 配色（badge--exec），不新增 CSS 类。
  destructive: 'badge--exec',
}

/**
 * 审批弹窗。
 *
 * 三个按钮而不是两个：拒绝 / 允许 / 本会话全部允许。少了第三个，一次多步任务会弹出
 * 十几次同样的框，人就开始无脑点"允许"——那等于没有审批。
 *
 * 安全门控（FE-04 APPROVAL-META-01 / APPROVAL-PUSH-01）：
 * - `must_confirm=true`：必须逐次人工确认，后端不会记为“本会话已批准”。不显示
 *   「本会话全部允许」，并明确告知强制原因。
 * - 元信息未知（`must_confirm` / `rememberable` 缺失，例如旧后端）：保守处理——
 *   不自动批准、不扩大授权、只允许本次明确允许/拒绝，隐藏「本会话全部允许」。
 * - 只有后端明确 `rememberable=true` 且 `must_confirm=false` 才渲染「本会话全部允许」。
 * - `timeout_at` 到期后禁用按钮并提示等待后端重新同步（超时由后端裁决为拒绝/取消）。
 */
export function ApprovalDialog({ request, queued, onDecide }: ApprovalDialogProps) {
  const badge = DANGER_CLASS[request.danger] ?? 'badge--neutral'
  const isDelete = request.tool === 'delete_path'
  const deleteEntries = request.delete_entries ?? []
  const deleteImpact = request.delete_impact
  const deletePermanent =
    request.delete_permanent === true || (isDelete && request.arguments.permanent === true)
  // update_goal 携带 command_exit_zero 验收条件时，单独把待批准的命令列出来：
  // 批准意味着以后完成核验时会自动执行它，必须让人看清楚命令本身。
  const acceptanceCommands =
    request.tool === 'update_goal' ? commandAcceptance(request.arguments.acceptance) : []
  // P1-B：`submit_plan` 审批即代表「批准按此计划写/执行并退出规划模式」，
  // 把 summary 与步骤（id/title/depends_on）单独列出来，不用用户去读参数 JSON。
  const plan = request.tool === 'submit_plan' ? planProposal(request.arguments) : null
  const mustConfirm = request.must_confirm === true
  const metaKnown =
    typeof request.must_confirm === 'boolean' || request.rememberable_known === true
  const unknownMeta = !metaKnown
  // delete_path 无「记住」通道：即使后端元信息缺失也不给「本会话全部允许」。
  const rememberAllowed =
    !isDelete &&
    request.must_confirm === false &&
    request.rememberable === true &&
    request.rememberable_known !== false
  const timeoutAt = request.timeout_at ? new Date(request.timeout_at).getTime() : NaN
  const hasTimeout = Number.isFinite(timeoutAt)
  const [now, setNow] = useState(() => Date.now())

  useEffect(() => {
    if (!hasTimeout) return
    const timer = window.setInterval(() => setNow(Date.now()), 1000)
    return () => window.clearInterval(timer)
  }, [hasTimeout, timeoutAt])

  const expired = hasTimeout && now >= timeoutAt
  const remaining = hasTimeout ? Math.max(0, Math.ceil((timeoutAt - now) / 1000)) : null

  const decide = (approved: boolean, applyToSession: boolean) => {
    if (expired) return
    onDecide(approved, applyToSession)
  }

  return (
    <div className="backdrop">
      <div className="dialog" role="dialog" aria-modal="true">
        <div className="dialog__head">
          <div className="dialog__title">
            <Icon name={isDelete ? 'trash' : 'alert'} size={16} />
            <span>{isDelete ? '需要确认删除操作' : '需要确认工具调用'}</span>
          </div>
          <div className="small faint" style={{ marginTop: 4 }}>
            {request.tool}
            {queued > 1 ? ` · 还有 ${queued - 1} 个待处理` : ''}
          </div>
        </div>

        <div className="dialog__body">
          <div className="kv">
            <div className="kv__key">工具 / 危险级别</div>
            <div className="row">
              <span className="mono">{request.tool}</span>
              <span className={`badge ${badge}`}>{request.danger}</span>
            </div>
          </div>

          <div className="kv">
            <div className="kv__key">原因</div>
            <div>{request.reason || '策略要求人工确认'}</div>
          </div>

          {(request.approval_id || request.requested_at || hasTimeout) && (
            <div className="kv approval-meta">
              <div className="kv__key">审批信息</div>
              <div className="approval-meta__grid">
                {request.approval_id && (
                  <span>
                    审批 ID：<code>{request.approval_id}</code>
                  </span>
                )}
                {request.requested_at && (
                  <span>发起：{formatClock(request.requested_at)}</span>
                )}
                {hasTimeout && (
                  <span>
                    超时：{formatClock(request.timeout_at)}
                    {remaining !== null && !expired ? `（剩余 ${remaining}s）` : ''}
                  </span>
                )}
              </div>
            </div>
          )}

          {mustConfirm && (
            <div className="kv approval-must-confirm" role="note">
              <div className="kv__key">必须逐次确认</div>
              <div>
                这次调用受安全守卫保护（重放守卫 / 后台无人值守守卫 / 始终确认），
                必须由你本次明确允许或拒绝，不能使用“本会话全部允许”跳过。
              </div>
            </div>
          )}

          {!mustConfirm && unknownMeta && (
            <div className="kv approval-must-confirm" role="note">
              <div className="kv__key">审批元信息未知</div>
              <div>
                后端没有提供这次调用的授权范围（must_confirm / rememberable）。
                为避免扩大授权，只能本次明确允许或拒绝，不提供“本会话全部允许”，也不会被自动批准。
              </div>
            </div>
          )}

          {!mustConfirm && !unknownMeta && !rememberAllowed && (
            <div className="kv approval-must-confirm" role="note">
              <div className="kv__key">不支持记忆授权</div>
              <div>后端明确这次调用不能被记为“本会话已批准”，请本次明确允许或拒绝。</div>
            </div>
          )}

          {expired && (
            <div className="kv approval-must-confirm" role="note">
              <div className="kv__key">已超时</div>
              <div>
                这次审批已超过后端给出的等待时间，后端可能已按超时处理；按钮已禁用，
                等待界面与后端状态重新同步。
              </div>
            </div>
          )}

          {request.delete_hint && (
            <div className="kv approval-must-confirm" role="note">
              <div className="kv__key">删除命令引导</div>
              <div>{request.delete_hint}</div>
            </div>
          )}

          {isDelete && (
            <div
              className="kv approval-delete"
              role="region"
              aria-label="删除清单"
              data-testid="delete-approval"
            >
              <div className="kv__key">删除清单（{deleteEntries.length} 项）</div>
              <div>
                <p className={deletePermanent ? 'approval-delete__warn' : undefined}>
                  {request.delete_wording ??
                    (deletePermanent
                      ? '彻底删除：不进回收站，不可恢复，由你本次拍板。'
                      : '移入系统回收站：可在系统回收站还原。')}
                </p>
                {deleteEntries.length > 0 ? (
                  <ul className="approval-delete__list">
                    {deleteEntries.map((entry, index) => (
                      <li key={`${entry.relPath}-${index}`}>
                        <code>{entry.relPath}</code>
                        {' · '}
                        {entry.impact.isDir
                          ? `目录，${entry.impact.truncated ? '超过 ' : ''}${entry.impact.entries} 项${
                              entry.impact.truncated ? '（枚举截断）' : ''
                            }`
                          : `文件，${formatBytes(entry.impact.size)}`}
                        {entry.outOfWorkspace ? ' · 越界' : ''}
                        {entry.riskyPath ? ' · 风险路径' : ''}
                        {entry.dirty ? ' · 脏文件' : ''}
                      </li>
                    ))}
                  </ul>
                ) : (
                  <p>清单见下方参数（path / paths）。</p>
                )}
                {deleteImpact && (
                  <p>
                    影响面：清单 {deleteImpact.entriesCount} 条，展开 {deleteImpact.totalEntries} 项，
                    总大小 {formatBytes(deleteImpact.totalSize)}
                    {deleteImpact.anyTruncated ? '，目录树枚举已截断' : ''}
                    {deleteImpact.risky ? '，命中风险条件需人工拍板' : ''}。
                  </p>
                )}
                {request.delete_risky === true && (
                  <p className="approval-delete__warn">风险条件命中：请逐条核对后再决定。</p>
                )}
              </div>
            </div>
          )}

          {acceptanceCommands.length > 0 && (
            <div className="kv approval-command" role="region" aria-label="验收命令">
              <div className="kv__key">验收命令（批准后系统将自动执行，退出码为 0 视为达成）</div>
              <div>
                {acceptanceCommands.map((item, index) => (
                  <div key={`${index}-${item.command}`}>
                    <pre className="tool__code">{item.command}</pre>
                    <div className="small faint">
                      cwd {item.path} · 超时 {item.timeout_s ?? 120}s
                    </div>
                  </div>
                ))}
                <p className="small faint">
                  批准后核验器会在目标完成时自动执行上述命令，仍受超时与工作区约束。
                </p>
              </div>
            </div>
          )}

          {plan && (
            <div
              className="kv approval-plan"
              role="region"
              aria-label="执行计划"
              data-testid="plan-approval"
            >
              <div className="kv__key">执行计划（批准后退出规划模式并写入任务 DAG）</div>
              <div>
                {plan.summary && <p className="approval-plan__summary">{plan.summary}</p>}
                <ol className="approval-plan__steps">
                  {plan.steps.map((step, index) => (
                    <li key={`${step.id}-${index}`} className="approval-plan__step">
                      <code className="approval-plan__id">{step.id}</code>
                      <span className="approval-plan__title">{step.title}</span>
                      {step.dependsOn.length > 0 && (
                        <span className="small faint approval-plan__deps">
                          依赖：{step.dependsOn.join('、')}
                        </span>
                      )}
                    </li>
                  ))}
                </ol>
                <p className="small faint">
                  批准前写/执行类工具仍被规划模式闸门拒绝；拒绝则保持规划模式。
                </p>
              </div>
            </div>
          )}

          <div className="kv">
            <div className="kv__key">参数</div>
            <pre className="tool__code">{JSON.stringify(request.arguments, null, 2)}</pre>
          </div>
        </div>

        <div className="dialog__foot">
          <button
            className="btn"
            onClick={() => decide(false, false)}
            type="button"
            disabled={expired}
          >
            拒绝
          </button>
          {rememberAllowed && (
            <button
              className="btn"
              onClick={() => decide(true, true)}
              type="button"
              disabled={expired}
            >
              本会话全部允许
            </button>
          )}
          <button
            className="btn btn--primary"
            onClick={() => decide(true, false)}
            type="button"
            autoFocus
            disabled={expired}
          >
            允许
          </button>
        </div>
      </div>
    </div>
  )
}

interface CommandAcceptance {
  command: string
  path: string
  timeout_s?: number
}

/**
 * 从 update_goal 审批参数里提取待批准的命令型验收条件。
 *
 * 只读已知字段并逐一做运行时类型守卫：普通 update_goal 或旧后端没有 acceptance 时
 * 返回空数组，不渲染验收命令区域（原有参数区块逐字不变）。
 */
function commandAcceptance(raw: JsonValue | undefined): CommandAcceptance[] {
  if (!Array.isArray(raw)) return []
  const items: CommandAcceptance[] = []
  for (const entry of raw) {
    if (typeof entry !== 'object' || entry === null || Array.isArray(entry)) continue
    if (entry.kind !== 'command_exit_zero') continue
    const command = typeof entry.command === 'string' ? entry.command : ''
    if (!command.trim()) continue
    const path = typeof entry.path === 'string' && entry.path ? entry.path : '.'
    const timeout =
      typeof entry.timeout_s === 'number' && Number.isFinite(entry.timeout_s)
        ? entry.timeout_s
        : undefined
    items.push({ command, path, timeout_s: timeout })
  }
  return items
}

interface PlanStepView {
  id: string
  title: string
  dependsOn: string[]
}

interface PlanProposalView {
  summary: string
  steps: PlanStepView[]
}

/**
 * 从 `submit_plan` 审批参数里提取执行计划（summary + steps）。
 *
 * 只读已知字段并逐项做运行时类型守卫：非 submit_plan、steps 不是数组、或没有
 * 有效步骤时返回 null，不渲染「执行计划」区块（参数 JSON 区块逐字不变）。
 */
function planProposal(args: Record<string, JsonValue>): PlanProposalView | null {
  const rawSteps = args.steps
  if (!Array.isArray(rawSteps)) return null
  const steps: PlanStepView[] = []
  rawSteps.forEach((entry, index) => {
    if (typeof entry !== 'object' || entry === null || Array.isArray(entry)) return
    const title = typeof entry.title === 'string' ? entry.title : ''
    if (!title.trim()) return
    const id = typeof entry.id === 'string' && entry.id ? entry.id : `s${index + 1}`
    const dependsOn = Array.isArray(entry.depends_on)
      ? entry.depends_on.filter((dep): dep is string => typeof dep === 'string' && dep.length > 0)
      : []
    steps.push({ id, title, dependsOn })
  })
  if (steps.length === 0) return null
  const summary = typeof args.summary === 'string' ? args.summary : ''
  return { summary, steps }
}

function formatBytes(size: number): string {
  let value = Number.isFinite(size) ? Math.max(0, size) : 0
  const units = ['B', 'KB', 'MB', 'GB', 'TB']
  let unit = 0
  while (value >= 1024 && unit < units.length - 1) {
    value /= 1024
    unit += 1
  }
  return unit === 0 ? `${value.toFixed(0)} ${units[unit]}` : `${value.toFixed(1)} ${units[unit]}`
}

function formatClock(iso: string | null | undefined): string {
  if (!iso) return '—'
  const date = new Date(iso)
  if (Number.isNaN(date.getTime())) return iso
  const pad = (n: number) => String(n).padStart(2, '0')
  return `${pad(date.getHours())}:${pad(date.getMinutes())}:${pad(date.getSeconds())}`
}
