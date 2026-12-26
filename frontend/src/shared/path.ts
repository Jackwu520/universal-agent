/**
 * 路径末段：统一把 `\` 当作分隔符、去掉末尾的一个或多个分隔符，再取最后一段。
 *
 * 只做字符串切分，不访问文件系统，也不解析 `.` / `..`：
 * - `a/b` → `b`；`C:\dir\file.ts` → `file.ts`；`a/b/` → `b`
 * - `C:` → `C:`（盘符没有尾部分隔符时原样保留）；`C:\` → `C:`
 * - `/`、`///`、`''` → `''`（清理后没有剩余字符；需要兜底的调用方自行 `|| 默认值`）
 */
export function baseName(path: string): string {
  const clean = path.replace(/[\\/]+$/, '')
  const cut = Math.max(clean.lastIndexOf('/'), clean.lastIndexOf('\\'))
  return clean.slice(cut + 1) || clean
}
