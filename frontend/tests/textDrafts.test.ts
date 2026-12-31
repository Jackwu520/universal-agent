import { describe, expect, it, vi } from 'vitest'

import { EMPTY_TEXT_DRAFT, TextDrafts } from '../src/features/chat/textDrafts'

// Regression assertions authored for FE-DRAFT-002. Execution is NOT_RUN until budget approval.
describe('TextDrafts: one memory source and receipt-safe edits', () => {
  it('uses stable snapshots, notifies changes and unsubscribes', () => {
    const drafts = new TextDrafts()
    const listener = vi.fn()
    const unsubscribe = drafts.subscribe(listener)
    expect(drafts.snapshot('s1')).toBe(EMPTY_TEXT_DRAFT)
    drafts.set('s1', '草稿')
    const snapshot = drafts.snapshot('s1')
    drafts.set('s1', '草稿')
    expect(drafts.snapshot('s1')).toBe(snapshot)
    expect(listener).toHaveBeenCalledTimes(1)
    unsubscribe()
    drafts.delete('s1')
    expect(listener).toHaveBeenCalledTimes(1)
    expect(drafts.snapshot('s1')).toBe(EMPTY_TEXT_DRAFT)
  })

  it('retains rejected text, blocks duplicate submissions and ignores a stale receipt', () => {
    const drafts = new TextDrafts().set('s1', '原稿')
    const first = drafts.beginSend('s1')!
    expect(drafts.beginSend('s1')).toBeNull()
    drafts.finishSend(first, false)
    expect(drafts.get('s1')).toBe('原稿')
    const retry = drafts.beginSend('s1')!
    drafts.finishSend(first, true)
    expect(drafts.snapshot('s1').pending).toBe(retry)
    expect(drafts.get('s1')).toBe('原稿')
    drafts.finishSend(retry, true)
    expect(drafts.has('s1')).toBe(false)
  })

  it('acceptance clears only the unchanged submitted draft', () => {
    const drafts = new TextDrafts().set('s1', '原稿')
    const submission = drafts.beginSend('s1')!
    drafts.finishSend(submission, true)
    expect(drafts.snapshot('s1')).toBe(EMPTY_TEXT_DRAFT)
  })

  it.each(['新输入', '原稿'])('does not clear later edits, including edited-back text: %s', later => {
    const drafts = new TextDrafts().set('s1', '原稿')
    const submission = drafts.beginSend('s1')!
    drafts.set('s1', '中间修改').set('s1', later)
    drafts.finishSend(submission, true)
    expect(drafts.get('s1')).toBe(later)
    expect(drafts.snapshot('s1').pending).toBeNull()
  })

  it.each([true, false])('moves a pending home draft without losing receipt identity, accepted=%s', accepted => {
    const drafts = new TextDrafts().set(null, '首页草稿')
    const submission = drafts.beginSend(null)!
    expect(drafts.move(null, 'created')).toBe(true)
    expect(drafts.has(null)).toBe(false)
    expect(drafts.snapshot('created').pending).toBe(submission)
    expect(drafts.beginSend('created')).toBeNull()
    drafts.finishSend(submission, accepted)
    expect(drafts.get('created')).toBe(accepted ? undefined : '首页草稿')
    expect(drafts.snapshot('created').pending).toBeNull()
  })

  it('does not overwrite another session or resurrect a deleted/replaced draft', () => {
    const drafts = new TextDrafts().set('s1', '旧稿').set('s2', '其他会话')
    const submission = drafts.beginSend('s1')!
    expect(drafts.move('s1', 's2')).toBe(false)
    expect(drafts.get('s2')).toBe('其他会话')
    drafts.delete('s1')
    drafts.set('s1', '重新打开后的输入')
    drafts.finishSend(submission, true)
    expect(drafts.get('s1')).toBe('重新打开后的输入')
  })

  it('preserves edits made during home creation after moving the pending entry', () => {
    const drafts = new TextDrafts().set(null, '已提交')
    const submission = drafts.beginSend(null)!
    drafts.set(null, '创建期间新输入')
    drafts.move(null, 'created')
    drafts.finishSend(submission, true)
    expect(drafts.get('created')).toBe('创建期间新输入')
    expect(drafts.has(null)).toBe(false)
  })

  it.each([true, false])('voice receipt does not consume unrelated text; rejection appends transcript, accepted=%s', accepted => {
    const drafts = new TextDrafts().set('s1', '原有文字')
    const submission = drafts.beginSend('s1', { clearText: false, rejectedText: '语音转写' })!
    drafts.set('s1', '后来文字')
    drafts.finishSend(submission, accepted)
    expect(drafts.get('s1')).toBe(accepted ? '后来文字' : '后来文字\n语音转写')
  })
})
