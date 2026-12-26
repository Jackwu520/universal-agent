/** 中英文逗号与换行拆分，去首尾空白、过滤空项。 */
export function splitList(raw: string): string[] {
  return raw
    .split(/[,，\n]/)
    .map((item) => item.trim())
    .filter(Boolean)
}
