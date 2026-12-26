/**
 * 工具调用摘要（前端版）。
 *
 * 规则与后端 `product/summary.py` 一致：优先读结构化的 `ToolOutcome.value`，
 * 不解析 content 文本。两边各一份是因为时机不同——前端要在流式过程中立刻显示，
 * 不能等后端渲染；规则一旦分叉，最坏结果是同一件事在终端和网页上说法不一样，
 * 所以改动时两边必须一起动（`tests/test_export.py` 钉住了后端那一份）。
 */

import type { JsonValue } from '../core/contracts/types'
import { asNumber, asString } from './guards'

const ROOT_LABEL = '工作区根目录'

export function toolSummary(
  name: string,
  args: Record<string, JsonValue> = {},
  value: JsonValue = null,
  content = '',
): string {
  const bag = (value && typeof value === 'object' && !Array.isArray(value)
    ? value
    : {}) as Record<string, JsonValue>
  const path = asString(args.path) || ROOT_LABEL

  switch (name) {
    case 'read_file': {
      const lines = asNumber(bag.lines)
      return `读取 ${path}${lines === null ? '' : `（共 ${lines} 行）`}`
    }
    case 'write_file': {
      const size = asNumber(bag.bytes)
      return `写入 ${path}${size === null ? '' : `（${size} 字节）`}`
    }
    case 'edit_file': {
      const replaced = asNumber(bag.replacements)
      return `编辑 ${path}${replaced === null ? '' : `（替换 ${replaced} 处）`}`
    }
    case 'propose_patch': {
      const replaced = asNumber(bag.replacements)
      return `提议修改 ${path}${replaced === null ? '' : `（替换 ${replaced} 处）`}`
    }
    case 'apply_change': {
      const rel = asString(bag.path) || path
      return `应用变更 ${rel}`
    }
    case 'revert_change': {
      const rel = asString(bag.path) || path
      return `回滚 ${rel}`
    }
    case 'delete_path': {
      const list = Array.isArray(args.paths) ? args.paths : args.path ? [args.path] : []
      const label = list.length === 1 ? asString(list[0]) || path : `共 ${list.length} 个条目`
      const verb = args.permanent === true ? '彻底删除' : '删除（进回收站）'
      const done = asNumber(bag.deleted)
      return `${verb} ${label}${done === null ? '' : `（成功 ${done} 条）`}`
    }
    case 'code_outline': {
      if (args.action === 'maintain') {
        const inserted = asNumber(bag.inserted)
        return `维护大纲 ${path}${inserted === null ? '' : `（插入 ${inserted} 处分节注释）`}`
      }
      const sections = asNumber(bag.sections_count)
      const symbols = asNumber(bag.symbols_count)
      const stats =
        sections === null || symbols === null ? '' : `（分节 ${sections} 个，符号 ${symbols} 个）`
      return `查看大纲 ${path}${stats}`
    }
    case 'list_dir': {
      const count = asNumber(bag.count)
      if (count === null) return `列出 ${path}`
      return `列出 ${path}（${count === 0 ? '空目录' : `${count} 项`}）`
    }
    case 'glob': {
      const count = asNumber(bag.count)
      return `匹配 ${asString(args.pattern)}${count === null ? '' : `（${count} 个文件）`}`
    }
    case 'grep': {
      const count = asNumber(bag.count)
      const include = asString(args.include)
      return `搜索 ${asString(args.pattern)}${include ? ` in ${include}` : ''}${
        count === null ? '' : `（${count} 处命中）`
      }`
    }
    case 'shell': {
      const exit = asNumber(bag.exit_code)
      return `执行 ${clip(asString(args.command).replace(/\s+/g, ' '), 60)}${
        exit === null ? '' : `（exit=${exit}）`
      }`
    }
    case 'memory_write':
      return '写入一条长期记忆'
    case 'memory_search': {
      const count = asNumber(bag.count)
      return `检索长期记忆${count === null ? '' : `（${count} 条）`}`
    }
    case 'todo_write': {
      const items = bag.todos
      if (!Array.isArray(items)) return '更新计划'
      if (items.length === 0) return '清空计划'
      const done = items.filter(
        (item) =>
          item !== null &&
          typeof item === 'object' &&
          !Array.isArray(item) &&
          (item as Record<string, JsonValue>).status === 'completed',
      ).length
      return `更新计划（${done}/${items.length} 项完成）`
    }
    case 'task': {
      const title = asString(args.description)
      const label = title ? `子代理「${clip(title, 24)}」` : '子代理'
      const reason = asString(bag.reason)
      if (reason && reason !== 'completed') return `${label} 未完成（${reason}）`
      const steps = asNumber(bag.steps)
      return label + (steps === null ? '' : `（${steps} 步）`)
    }
    default: {
      // 与后端 `product/summary.py` 的兜底保持一致：用结果首行，而不是参数。
      // 参数只说明"调用了什么"，结果首行说明"发生了什么"——后者才是用户想看的。
      const first = firstLine(content)
      // 不带工具名：调用方左边已经写了名字。行尾冒号也去掉——首行常是
      // "共 6 个实体（revision=0）："，而摘要后面没有下文了。
      const head = first?.trim().replace(/[:：]\s*$/, '') ?? ''
      return head ? clip(head, 60) : name
    }
  }
}

export function failureReason(content: string): string {
  const line = firstLine(content)
  return line ? clip(line.trim(), 160) : '失败（工具未返回原因）'
}

function firstLine(content: string): string | undefined {
  return content.split('\n').find((line) => line.trim())
}

export function clip(text: string, limit: number): string {
  return text.length <= limit ? text : `${text.slice(0, limit - 1)}…`
}
