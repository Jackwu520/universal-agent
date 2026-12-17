/**
 * 文件类型徽标。
 *
 * 用"扩展名缩写 + 颜色"而不是每种语言一个图标：图标要做几十个还认不全，
 * 缩写配合颜色在 22px 的行高里已经足够扫读。配色由 .filebadge--* 决定，
 * 工作区和侧栏面板各有一套色值（见 styles.css）。
 */
export function FileBadge({ name }: { name: string }) {
  const ext = extensionOf(name)
  return (
    <span className={`filebadge filebadge--${badgeCategory(ext)}`} aria-hidden="true">
      {ext ? ext.slice(0, 3).toUpperCase() : '·'}
    </span>
  )
}

function extensionOf(name: string): string {
  const dot = name.lastIndexOf('.')
  if (dot < 0 || dot === name.length - 1) return ''
  return name.slice(dot + 1).toLowerCase()
}

function badgeCategory(ext: string): string {
  if (ext === 'py' || ext === 'pyi') return 'py'
  if (['ts', 'tsx', 'js', 'jsx', 'mjs', 'cjs'].includes(ext)) return 'ts'
  if (['json', 'yaml', 'yml', 'toml', 'ini', 'cfg', 'env', 'lock'].includes(ext)) return 'cfg'
  if (['md', 'markdown', 'txt', 'log'].includes(ext)) return 'doc'
  if (['html', 'htm', 'css', 'scss', 'less', 'vue', 'svg', 'xml'].includes(ext)) return 'web'
  return 'other'
}
