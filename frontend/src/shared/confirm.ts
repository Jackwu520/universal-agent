export interface ConfirmRemoveOptions {
  /** 删除对象类别，如「记忆」「经验」「会话」，拼在「删除」之后。 */
  kind?: string
  /** 名称最多展示字数，默认 40。 */
  maxLabel?: number
}

/** 删除确认文案：统一 `删除<kind>「<label>」？` 开头，后接调用方提示语。 */
export function removeConfirmText(
  label: string,
  hint: string,
  { kind = '', maxLabel = 40 }: ConfirmRemoveOptions = {},
): string {
  const name = label.length > maxLabel ? label.slice(0, maxLabel) : label
  return `删除${kind}「${name}」？\n${hint}`
}

/** 保留 window.confirm；确认后执行 fn，返回是否确认。 */
export function confirmRemove(
  label: string,
  hint: string,
  fn: () => void,
  options?: ConfirmRemoveOptions,
): boolean {
  const ok = window.confirm(removeConfirmText(label, hint, options))
  if (ok) fn()
  return ok
}
