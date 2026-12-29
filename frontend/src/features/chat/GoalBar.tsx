/**
 * 目标条：把"它认为自己在干什么"固定贴在对话上方。
 *
 * 为什么必须看得见：目标平时**不进 prompt**（正是为了不让旧话题在换题之后
 * 还挂在上下文里）。这个取舍只有在用户能一眼看出"当前目标是什么"时才成立——
 * 否则模型判错了目标，用户要连着追问三轮才发现，而目标一直在那儿等它。
 *
 * 读与写分开：模型改目标走 `update_goal` 工具；用户建/改目标走两个后端用户入口
 * （`POST /sessions/{id}/goal`、`/goal/acceptance`），由 GoalEditor 提交真实
 * goal_id + revision（CAS）。前端不维护第二套目标状态，提交后只回填后端返回的 goal。
 *
 * `complete` 不画"已完成"就完事：只有通过核验才算完成，仅有声明时标签写「待核验」。
 */

import { useState } from 'react'

import {
  PHASE_LABEL,
  conditionText,
  goalPhaseLabel,
  verificationSourceLabel,
  verificationSummary,
} from '../../core/state/goal'
import type { Goal, TaskProjection } from '../../core/contracts/types'
import { Icon } from '../../shared/Icon'

interface GoalBarProps {
  goal: Goal | null
  /** 后端任务相位投影（`GET /sessions/{id}.task`）：与 GoalBar 共用同一核验结论。 */
  task?: TaskProjection | null
  /** 当前会话没有目标时提供「设定目标」入口；不传则保持旧的"无目标不占行"。 */
  onCreate?: () => void
  /** 用户侧修订入口（目标定义 / 权威验收条件）。 */
  onEdit?: (goal: Goal) => void
  /** 会话正在运行一轮：后端会拒绝建/改目标（409），入口置灰并说明原因。 */
  busy?: boolean
}

export function GoalBar({ goal, task, onCreate, onEdit, busy = false }: GoalBarProps) {
  const [open, setOpen] = useState(false)

  if (!goal) {
    if (!onCreate) return null
    return (
      <section className="goal goal--empty" aria-label="当前目标">
        <div className="goal__box">
          <span className="goal__phase">未设目标</span>
          <span className="goal__text goal__text--faint">这个会话还没有登记目标</span>
          <button
            type="button"
            className="goal__action"
            aria-label="设定目标"
            onClick={onCreate}
            disabled={busy}
            title={busy ? '会话正在运行一轮，结束后才能设定目标' : '设定目标与权威验收条件'}
          >
            <Icon name="plus" size={13} />
            设定目标
          </button>
        </div>
      </section>
    )
  }

  const long = goal.objective.length > 40
  const acceptance = goal.acceptance ?? null
  const verification = verificationSummary(goal, task)
  const conditions = acceptance?.conditions ?? []
  // 有验收条件或核验结论时展开入口不只是"看全文"：这些是判断完成与否的依据。
  const expandable = long || conditions.length > 0 || verification !== null || Boolean(goal.blocker)

  return (
    <section className={`goal goal--${goal.phase}`} aria-label="当前目标">
      <div className="goal__box">
        <span className="goal__phase">{goalPhaseLabel(goal, task)}</span>
        <span className="goal__text" title={goal.objective}>
          {goal.objective}
        </span>
        {onEdit && (
          <button
            className="goal__action"
            type="button"
            onClick={() => onEdit(goal)}
            disabled={busy}
            title={busy ? '会话正在运行一轮，结束后才能修改目标' : '修改目标定义或权威验收条件'}
          >
            <Icon name="pencil" size={13} />
            修改
          </button>
        )}
        {expandable && (
          <button
            className="goal__more"
            type="button"
            onClick={() => setOpen((prev) => !prev)}
            aria-expanded={open}
            aria-label={open ? '收起目标详情' : '展开目标详情'}
            title={open ? '收起目标详情' : '展开目标详情'}
          >
            <Icon name={open ? 'chevronDown' : 'chevronRight'} size={13} />
          </button>
        )}
      </div>

      {open && (
        <div className="goal__full">
          <p className="goal__objective">{goal.objective}</p>
          {goal.blocker && <p className="goal__blocker">卡在：{goal.blocker}</p>}

          <div className="goal__section">
            <span className="goal__label">权威验收条件</span>
            {!acceptance ? (
              <span className="goal__meta">尚未设定验收条件（由用户入口或可信入口设定）</span>
            ) : conditions.length === 0 ? (
              <span className="goal__meta">
                没有可自动判断的条件（来源 {acceptance.source || '未记录'} · v{acceptance.version}）→ 只能人工确认
              </span>
            ) : (
              <>
                <ul className="goal__conditions">
                  {conditions.map((cond, index) => (
                    <li key={`${cond.kind}-${cond.path}-${index}`}>
                      <code>{cond.kind}</code> {conditionText(cond)}
                    </li>
                  ))}
                </ul>
                <span className="goal__meta">
                  来源 {acceptance.source || '未记录'} · v{acceptance.version}
                  {acceptance.note ? ` · ${acceptance.note}` : ''}
                </span>
              </>
            )}
          </div>

          <div className="goal__section">
            <span className="goal__label">核验结论</span>
            {verification ? (
              <>
                <span className="goal__meta">
                  <b>{verification.state}</b>（{verificationSourceLabel(verification.source)}） ·{' '}
                  {verification.label}
                  {verification.reason ? ` · ${verification.reason}` : ''}
                </span>
                {verification.evidence.length > 0 && (
                  <span className="goal__meta">证据：{verification.evidence.join('；')}</span>
                )}
                {verification.live && (
                  <span className="goal__meta">
                    结论来自后端对当前工作区的实时核验（与任务中心、检视面板一致）；核验事件尚未单独落盘。
                  </span>
                )}
              </>
            ) : (
              <span className="goal__meta">
                {goal.phase === 'complete'
                  ? '只有完成声明，尚无核验结论 → 待核验'
                  : '尚无核验结论（尚未声明完成）'}
              </span>
            )}
          </div>

          {/* 修订号和轮数是排障用的：目标"莫名其妙变了"时，这两个数是唯一能对上的东西。 */}
          <p className="goal__meta">
            修订 {goal.revision}
            {goal.rounds_started > 0 && ` · 已续跑 ${goal.rounds_started}/${goal.max_rounds} 轮`}
            {goal.created_by ? ` · 创建者 ${goal.created_by === 'user' ? '用户' : goal.created_by === 'model' ? '模型' : goal.created_by}` : ''}
          </p>
          {/* 命令没有自动补全，所以至少要在这儿留一次脚印——否则没人知道它能用。 */}
          <p className="goal__meta">
            输入 /goal 查看详情，/goal clear 清除（相位 {PHASE_LABEL[goal.phase]}）。
          </p>
        </div>
      )}
    </section>
  )
}
