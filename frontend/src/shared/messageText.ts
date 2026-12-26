import { formatBytes } from './format'

/** 文本部件原样取出；图片/未知部件只给占位说明，不猜测内容。 */
export function partText(part: unknown): string {
  if (!part || typeof part !== 'object') return ''
  const row = part as Record<string, unknown>
  if (row.type === 'text') return typeof row.text === 'string' ? row.text : ''
  if (row.type === 'image_url') {
    const url = row.image_url
    const bytes =
      url && typeof url === 'object' && typeof (url as Record<string, unknown>).bytes === 'number'
        ? `，${formatBytes((url as Record<string, unknown>).bytes as number)}`
        : ''
    return `[图片${bytes}，二进制内容不在此展示]`
  }
  return `[${typeof row.type === 'string' ? row.type : '未知内容'}]`
}

/** 消息 content：字符串原样返回；数组按 part 取文本、过滤空串后以 `\n` 连接。 */
export function messageText(content: unknown): string {
  if (typeof content === 'string') return content
  if (Array.isArray(content)) {
    return content
      .map(partText)
      .filter((text) => text.length > 0)
      .join('\n')
  }
  return ''
}
