/**
 * 目标条：把"它认为自己在干什么"固定贴在对话上方。
 *
 * 为什么必须看得见：目标平时**不进 prompt**（正是为了不让旧话题在换题之后
 * 还挂在上下文里）。这个取舍只有在用户能一眼看出"当前目标是什么"时才成立——
 * 否则模型判错了目标，用户要连着追问三轮才发现，而目标一直在那儿等它。
 *
 * 只读：改目标走 `update_goal` 工具。给徽章加个"改一下"按钮看着方便，实际会
 * 造出第二套写入口——模型手里的 revision 立刻过期，下一次改就撞 GOAL_STALE。
 *
 * `complete` 不画：目标完成时该消失的是"我在做 X"这条存在感的压迫，不是信息本身。
 * 保留一条灰掉的收尾条，刚好能回答"上次那件事搞完了没"。
 */

import { useState } from 'react'

import { PHASE_LABEL } from '../../core/state/goal'
import type { Goal } from '../../core/contracts/types'
import { Icon } from '../../shared/Icon'

export function GoalBar({ goal }: { goal: Goal | null }) {
  const [open, setOpen] = useState(false)
  if (!goal) return null

  const long = goal.objective.length > 40
  return (
    <section className={`goal goal--${goal.phase}`} aria-label="当前目标">
      <div className="goal__box">
        <span className="goal__phase">{PHASE_LABEL[goal.phase]}</span>
        <span className="goal__text" title={goal.objective}>
          {goal.objective}
        </span>
        {long && (
          <button
            className="goal__more"
            type="button"
            onClick={() => setOpen((prev) => !prev)}
            aria-expanded={open}
            title={open ? '收起目标全文' : '展开目标全文'}
          >
            <Icon name={open ? 'chevronDown' : 'chevronRight'} size={13} />
          </button>
        )}
      </div>

      {open && (
        <div className="goal__full">
          <p className="goal__objective">{goal.objective}</p>
          {goal.blocker && <p className="goal__blocker">卡在：{goal.blocker}</p>}
          {/* 修订号和轮数是排障用的：目标"莫名其妙变了"时，这两个数是唯一能对上的东西。 */}
          <p className="goal__meta">
            修订 {goal.revision}
            {goal.rounds_started > 0 && ` · 已续跑 ${goal.rounds_started}/${goal.max_rounds} 轮`}
          </p>
          {/* 命令没有自动补全，所以至少要在这儿留一次脚印——否则没人知道它能用。 */}
          <p className="goal__meta">输入 /goal 查看详情，/goal clear 清除。</p>
        </div>
      )}
    </section>
  )
}
