/**
 * highlight.js 的语言模块只有 JS，没有逐个 .d.ts。
 * 这里补一条通配声明：所有 lib/languages/* 的默认导出都是 LanguageFn。
 */
declare module 'highlight.js/lib/languages/*' {
  import type { LanguageFn } from 'highlight.js'

  const language: LanguageFn
  export default language
}
