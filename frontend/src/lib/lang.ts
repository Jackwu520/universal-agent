import hljs from 'highlight.js/lib/core'
import bash from 'highlight.js/lib/languages/bash'
import c from 'highlight.js/lib/languages/c'
import cpp from 'highlight.js/lib/languages/cpp'
import css from 'highlight.js/lib/languages/css'
import diff from 'highlight.js/lib/languages/diff'
import dos from 'highlight.js/lib/languages/dos'
import go from 'highlight.js/lib/languages/go'
import ini from 'highlight.js/lib/languages/ini'
import java from 'highlight.js/lib/languages/java'
import javascript from 'highlight.js/lib/languages/javascript'
import json from 'highlight.js/lib/languages/json'
import markdown from 'highlight.js/lib/languages/markdown'
import plaintext from 'highlight.js/lib/languages/plaintext'
import powershell from 'highlight.js/lib/languages/powershell'
import python from 'highlight.js/lib/languages/python'
import rust from 'highlight.js/lib/languages/rust'
import sql from 'highlight.js/lib/languages/sql'
import typescript from 'highlight.js/lib/languages/typescript'
import xml from 'highlight.js/lib/languages/xml'
import yaml from 'highlight.js/lib/languages/yaml'

/**
 * 代码查看器的语言映射。
 *
 * 只注册实际会打开的语言，不走 highlight.js 的自动检测：
 * 自动检测在长文件上又慢又会认错（一个 config 能被猜成 C），
 * 而扩展名本来就写着答案。这些语言模块与 rehype-highlight 共用同一份，
 * 不会让 bundle 多出一套。
 */
const LANGUAGES = {
  bash,
  c,
  cpp,
  css,
  diff,
  dos,
  go,
  ini,
  java,
  javascript,
  json,
  markdown,
  plaintext,
  powershell,
  python,
  rust,
  sql,
  typescript,
  xml,
  yaml,
}

for (const [name, definition] of Object.entries(LANGUAGES)) {
  hljs.registerLanguage(name, definition)
}

export interface LangInfo {
  /** highlight.js 的语言 id */
  id: string
  /** 界面上显示的短标签 */
  label: string
}

const BY_EXT: Record<string, LangInfo> = {
  py: { id: 'python', label: 'Python' },
  pyi: { id: 'python', label: 'Python' },
  ts: { id: 'typescript', label: 'TypeScript' },
  mts: { id: 'typescript', label: 'TypeScript' },
  tsx: { id: 'typescript', label: 'TSX' },
  js: { id: 'javascript', label: 'JavaScript' },
  mjs: { id: 'javascript', label: 'JavaScript' },
  cjs: { id: 'javascript', label: 'JavaScript' },
  jsx: { id: 'javascript', label: 'JSX' },
  json: { id: 'json', label: 'JSON' },
  jsonc: { id: 'json', label: 'JSON' },
  md: { id: 'markdown', label: 'Markdown' },
  markdown: { id: 'markdown', label: 'Markdown' },
  css: { id: 'css', label: 'CSS' },
  scss: { id: 'css', label: 'SCSS' },
  less: { id: 'css', label: 'Less' },
  html: { id: 'xml', label: 'HTML' },
  htm: { id: 'xml', label: 'HTML' },
  xml: { id: 'xml', label: 'XML' },
  svg: { id: 'xml', label: 'SVG' },
  vue: { id: 'xml', label: 'Vue' },
  sh: { id: 'bash', label: 'Shell' },
  bash: { id: 'bash', label: 'Bash' },
  zsh: { id: 'bash', label: 'Zsh' },
  bat: { id: 'dos', label: 'Batch' },
  cmd: { id: 'dos', label: 'Batch' },
  ps1: { id: 'powershell', label: 'PowerShell' },
  sql: { id: 'sql', label: 'SQL' },
  go: { id: 'go', label: 'Go' },
  rs: { id: 'rust', label: 'Rust' },
  java: { id: 'java', label: 'Java' },
  c: { id: 'c', label: 'C' },
  h: { id: 'c', label: 'C' },
  cc: { id: 'cpp', label: 'C++' },
  cpp: { id: 'cpp', label: 'C++' },
  cxx: { id: 'cpp', label: 'C++' },
  hpp: { id: 'cpp', label: 'C++' },
  toml: { id: 'ini', label: 'TOML' },
  ini: { id: 'ini', label: 'INI' },
  cfg: { id: 'ini', label: 'Config' },
  env: { id: 'ini', label: 'Env' },
  yaml: { id: 'yaml', label: 'YAML' },
  yml: { id: 'yaml', label: 'YAML' },
  diff: { id: 'diff', label: 'Diff' },
  patch: { id: 'diff', label: 'Patch' },
  log: { id: 'plaintext', label: 'Log' },
  txt: { id: 'plaintext', label: 'Text' },
  lock: { id: 'plaintext', label: 'Lock' },
}

/** 按扩展名给出语言；没有扩展名时退回纯文本，不猜。 */
export function langOf(path: string): LangInfo {
  const name = path.split('/').pop() ?? path
  const dot = name.lastIndexOf('.')
  if (dot < 0 || dot === name.length - 1) {
    return { id: 'plaintext', label: name === 'Dockerfile' ? 'Dockerfile' : 'Text' }
  }
  const ext = name.slice(dot + 1).toLowerCase()
  return BY_EXT[ext] ?? { id: 'plaintext', label: ext.toUpperCase().slice(0, 8) }
}

/** 超过这个体积就不高亮：200KB 的代码块高亮会把主线程卡住半秒以上。 */
const HIGHLIGHT_LIMIT = 150_000

export function highlightCode(code: string, language: string): string {
  if (code.length > HIGHLIGHT_LIMIT || !hljs.getLanguage(language)) {
    return escapeHtml(code)
  }
  try {
    return hljs.highlight(code, { language, ignoreIllegals: true }).value
  } catch {
    return escapeHtml(code)
  }
}

/** highlight.js 会给纯文本转义，但降级分支必须自己来——否则文件内容就是 HTML 注入面。 */
function escapeHtml(value: string): string {
  return value
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
}
