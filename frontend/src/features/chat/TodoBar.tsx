/**
 * 计划条：模型用 `todo_write` 写下的清单，贴在对话上方。
 *
 * 为什么它必须显式存在：一个跑了 12 步的 turn，工具卡一张接一张往下滚，
 * 用户唯一能回答"它到底做到哪了"的方式是回去数卡片。计划条把这句回答
 * 固定在视野里，而且不随滚动消失。
 *
 * 默认展开：折叠起来只剩"1/3"，用户还得点一下才知道在做什么——那等于把
 * 信息藏起来当成了默认。
 */

import { useState } from 'react'

import { progress } from '../../core/state/todo'
import type { Todo, TodoStatus } from '../../core/contracts/types'
import { Icon } from '../../shared/Icon'

export function TodoBar({ todos }: { todos: Todo[] }) {
  const [open, setOpen] = useState(true)
  if (todos.length === 0) return null

  const { done, total } = progress(todos)
  const allDone = done === total
  const current = todos.find((item) => item.status === 'in_progress')

  return (
    <section className={`todo${allDone ? ' todo--done' : ''}`} aria-label="任务计划">
      <div className="todo__box">
        <button
          className="todo__head"
          type="button"
          onClick={() => setOpen((prev) => !prev)}
          aria-expanded={open}
        >
          <span className="todo__count">
            {done}/{total}
          </span>
          <span className="todo__now">
            {allDone ? '计划已完成' : current ? `正在做：${current.content}` : '尚未开始'}
          </span>
          <Icon
            name={open ? 'chevronDown' : 'chevronRight'}
            size={14}
            className="todo__chev"
          />
        </button>

        {/* 进度条用宽度表达"还剩多少"，比再写一句"还有 2 项"更快被读到。 */}
        <div className="todo__track">
          <div className="todo__fill" style={{ width: `${(done / total) * 100}%` }} />
        </div>

        {open && (
          <ol className="todo__list">
            {todos.map((item, index) => (
              <li
                key={`${index}-${item.content}`}
                className={`todo__item todo__item--${item.status}`}
              >
                <Mark status={item.status} />
                <span className="todo__text">{item.content}</span>
              </li>
            ))}
          </ol>
        )}
      </div>
    </section>
  )
}

function Mark({ status }: { status: TodoStatus }) {
  if (status === 'completed') {
    return (
      <span className="todo__mark">
        <Icon name="check" size={12} />
      </span>
    )
  }
  if (status === 'in_progress') {
    return (
      <span className="todo__mark">
        <span className="todo__pulse" />
      </span>
    )
  }
  return (
    <span className="todo__mark">
      <span className="todo__ring" />
    </span>
  )
}
