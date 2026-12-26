import { useState } from 'react'

import type { PendingQuestion, PendingQuestionItem } from '../../core/contracts/types'
import { Icon } from '../../shared/Icon'
import { Modal } from '../../shared/Modal'

interface AskUserDialogProps {
  question: PendingQuestion
  onSubmit: (answers: string[]) => void
  onDismiss?: () => void
}

const MULTI_JOINER = '、'

/** 计算第 index 题的答案：有选项时取已选标签（多选用顿号连接），否则取自由文本。 */
function answerOf(item: PendingQuestionItem, selected: string[], text: string): string {
  if (item.options && item.options.length > 0) {
    return item.multi_select === true ? selected.join(MULTI_JOINER) : (selected[0] ?? '')
  }
  return text.trim()
}

/**
 * `ask_user` 结构化问答弹窗（P1-B）。
 *
 * 每题两种形态：
 * - 提供 options（2–4 个）：点选；`multi_select=true` 可多选（再点取消），单选点击即选中；
 * - 未提供 options：自由文本输入。
 *
 * 所有题都有答案才允许提交；提交时按问题顺序每题给一个字符串（多选以顿号连接）。
 * 弹窗状态由调用方以 `key={question_id}` 重置：轮询刷新同一问题时不会清掉已填内容。
 */
export function AskUserDialog({ question, onSubmit, onDismiss }: AskUserDialogProps) {
  const items = question.questions
  const [selections, setSelections] = useState<string[][]>(() => items.map(() => []))
  const [texts, setTexts] = useState<string[]>(() => items.map(() => ''))

  const choose = (index: number, label: string, multi: boolean) => {
    setSelections((prev) => {
      const next = prev.map((entry) => [...entry])
      const current = next[index] ?? []
      if (multi) {
        next[index] = current.includes(label)
          ? current.filter((value) => value !== label)
          : [...current, label]
      } else {
        next[index] = [label]
      }
      return next
    })
  }

  const typeText = (index: number, value: string) => {
    setTexts((prev) => prev.map((entry, i) => (i === index ? value : entry)))
  }

  const answers = items.map((item, index) =>
    answerOf(item, selections[index] ?? [], texts[index] ?? ''),
  )
  const ready = items.length > 0 && answers.every((answer) => answer.length > 0)

  const submit = () => {
    if (!ready) return
    onSubmit(answers)
  }

  return (
    <Modal
      onClose={onDismiss ?? (() => undefined)}
      label="需要你的回答"
      className="ask-dialog"
      backdropClosable={false}
      escapeClosable={false}
    >
        <div className="dialog__head">
          <div className="dialog__title">
            <Icon name="alert" size={16} />
            <span>需要你的回答</span>
          </div>
          <div className="small faint" style={{ marginTop: 4 }}>
            共 {items.length} 个问题
            {question.timeout_at ? ` · 请在 ${question.timeout_at} 前回答，超时将视为未答复` : ''}
          </div>
        </div>

        <div className="dialog__body">
          {items.map((item, index) => {
            const selected = selections[index] ?? []
            const hasOptions = Array.isArray(item.options) && item.options.length > 0
            const heading = item.header || `问题 ${index + 1}`
            return (
              <div
                className="kv ask-question"
                key={`${question.question_id}-${index}`}
                data-testid={`ask-question-${index}`}
              >
                <div className="kv__key">
                  {heading}
                  {item.multi_select === true && hasOptions ? '（可多选）' : ''}
                </div>
                <div className="ask-question__body">
                  <div className="ask-question__text">{item.question}</div>
                  {hasOptions ? (
                    <div
                      className="ask-options"
                      role="group"
                      aria-label={item.question}
                    >
                      {(item.options ?? []).map((option) => {
                        const active = selected.includes(option.label)
                        return (
                          <button
                            key={option.label}
                            type="button"
                            className={`btn ask-option${active ? ' ask-option--selected' : ''}`}
                            aria-pressed={active}
                            onClick={() =>
                              choose(index, option.label, item.multi_select === true)
                            }
                          >
                            <span className="ask-option__label">{option.label}</span>
                            {option.description ? (
                              <span className="small faint ask-option__desc">
                                {option.description}
                              </span>
                            ) : null}
                          </button>
                        )
                      })}
                    </div>
                  ) : (
                    <textarea
                      className="ask-input"
                      aria-label={item.question}
                      placeholder="输入你的回答…"
                      rows={2}
                      value={texts[index] ?? ''}
                      onChange={(event) => typeText(index, event.target.value)}
                    />
                  )}
                </div>
              </div>
            )
          })}
        </div>

        <div className="dialog__foot">
          {onDismiss && (
            <button className="btn" type="button" onClick={onDismiss}>
              稍后回答
            </button>
          )}
          <button
            className="btn btn--primary"
            type="button"
            disabled={!ready}
            onClick={submit}
          >
            提交
          </button>
        </div>
    </Modal>
  )
}
