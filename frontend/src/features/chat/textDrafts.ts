/** One in-memory text source shared by the home and per-session composers. */
export interface TextSubmission {
  readonly revision: number
  readonly clearText: boolean
  readonly rejectedText?: string
}

export interface TextDraft {
  readonly text: string
  readonly revision: number
  readonly pending: TextSubmission | null
}

type DraftKey = string | null

export const EMPTY_TEXT_DRAFT: TextDraft = Object.freeze({ text: '', revision: 0, pending: null })

export class TextDrafts {
  private readonly entries = new Map<DraftKey, TextDraft>()
  private readonly listeners = new Set<() => void>()
  private revision = 0

  subscribe = (listener: () => void) => {
    this.listeners.add(listener)
    return () => { this.listeners.delete(listener) }
  }

  snapshot(key: DraftKey): TextDraft {
    return this.entries.get(key) ?? EMPTY_TEXT_DRAFT
  }

  get(key: DraftKey): string | undefined {
    return this.entries.get(key)?.text
  }

  has(key: DraftKey): boolean {
    return this.entries.has(key)
  }

  set(key: DraftKey, text: string): this {
    const current = this.snapshot(key)
    if (current.text === text) return this
    this.write(key, { ...current, text, revision: ++this.revision })
    return this
  }

  delete(key: DraftKey): boolean {
    const deleted = this.entries.delete(key)
    if (deleted) this.notify()
    return deleted
  }

  /** Keep the same submission/revision when home becomes a newly created session. */
  move(from: DraftKey, to: DraftKey): boolean {
    const draft = this.entries.get(from)
    if (!draft || from === to || this.entries.has(to)) return false
    this.entries.delete(from)
    this.entries.set(to, draft)
    this.notify()
    return true
  }

  beginSend(key: DraftKey, options: { clearText?: boolean; rejectedText?: string } = {}): TextSubmission | null {
    const draft = this.snapshot(key)
    if (draft.pending) return null
    const submission: TextSubmission = {
      revision: draft.revision,
      clearText: options.clearText ?? true,
      rejectedText: options.rejectedText,
    }
    this.write(key, { ...draft, pending: submission })
    return submission
  }

  /** Late receipts may follow a move, but must never clear a later edit or send. */
  finishSend(submission: TextSubmission, accepted: boolean): void {
    for (const [key, draft] of this.entries) {
      if (draft.pending !== submission) continue
      let text = draft.text
      if (accepted && submission.clearText && draft.revision === submission.revision) text = ''
      if (!accepted && submission.rejectedText) {
        text = text ? `${text}\n${submission.rejectedText}` : submission.rejectedText
      }
      this.write(key, {
        text,
        revision: text === draft.text ? draft.revision : ++this.revision,
        pending: null,
      })
      return
    }
  }

  private write(key: DraftKey, draft: TextDraft): void {
    if (!draft.text && !draft.pending) this.entries.delete(key)
    else this.entries.set(key, draft)
    this.notify()
  }

  private notify(): void {
    this.listeners.forEach(listener => listener())
  }
}
