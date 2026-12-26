import type { SkillInfo } from '../../core/contracts/types'
import { Icon } from '../../shared/Icon'
import { isSkillEnabled } from '../../shared/skills'

/** 命令面板里的一条：内置命令或已安装技能。 */
export interface PaletteItem {
  id: string
  /** 不含前导斜杠的显示名，如 goal / goal clear / docx */
  name: string
  description: string
  /** 选中后写回输入框的文本（带斜杠，末尾留空格以便补参数） */
  insert: string
  kind: 'command' | 'skill'
  /** 右侧的小标签：命令 / 技能，或技能用到的工具摘要 */
  hint?: string
}

/**
 * 内置斜杠命令：与后端 `session/commands.py` 的已知命令保持一致。
 * 这几条是用户自己的开关，不经过模型；/goal、/help 之外的文本照常发给模型。
 */
export const BUILTIN_COMMANDS: PaletteItem[] = [
  {
    id: 'cmd:goal',
    name: 'goal',
    description: '查看当前会话登记的目标',
    insert: '/goal ',
    kind: 'command',
    hint: '命令',
  },
  {
    id: 'cmd:goal-clear',
    name: 'goal clear',
    description: '清除当前目标（换了话题或不再做这件事）',
    insert: '/goal clear ',
    kind: 'command',
    hint: '命令',
  },
  {
    id: 'cmd:help',
    name: 'help',
    description: '显示可用命令的说明',
    insert: '/help ',
    kind: 'command',
    hint: '命令',
  },
]

/** 把 `GET /skills` 的技能转成面板条目；停用的技能不列出（选了也激活不了）。 */
export function skillItems(skills: SkillInfo[]): PaletteItem[] {
  return skills
    .filter((skill) => isSkillEnabled(skill))
    .filter((skill) => typeof skill.name === 'string' && skill.name.trim().length > 0)
    .map((skill) => {
      const desc = skill.description?.trim() || skill.when?.[0]?.trim() || '已安装技能'
      const tools = (skill.tools ?? []).slice(0, 3).join(' · ')
      return {
        id: `skill:${skill.name}`,
        name: skill.name,
        description: desc,
        insert: `/${skill.name} `,
        kind: 'skill' as const,
        hint: tools ? `技能 · ${tools}` : '技能',
      }
    })
}

/**
 * 输入框当前是否处于「打斜杠命令」的状态。
 * 只认整段文本以 `/` 开头且还没打空格：后面带空格就是在写普通句子或参数了，面板收起。
 * 返回值是过滤查询串；不在命令状态返回 null。
 */
export function slashQuery(text: string): string | null {
  if (!text.startsWith('/')) return null
  if (/\s/.test(text)) return null
  return text.slice(1).toLowerCase()
}

/** 按名字、描述、工具摘要过滤面板条目。 */
export function filterPalette(items: PaletteItem[], query: string): PaletteItem[] {
  const q = query.trim().toLowerCase()
  if (!q) return items
  return items.filter((item) => {
    const hay = `${item.name} ${item.description} ${item.hint ?? ''}`.toLowerCase()
    return hay.includes(q)
  })
}

interface SlashPaletteProps {
  items: PaletteItem[]
  active: number
  loading: boolean
  onPick: (item: PaletteItem) => void
  onHover: (index: number) => void
}

/**
 * 输入框上方的技能 / 命令面板：打 `/` 出现，↑↓ 选择，Enter 或 Tab 填入，Esc 收起。
 * 纯展示组件，键盘状态与选中逻辑都在 Composer 里。
 */
export function SlashPalette({ items, active, loading, onPick, onHover }: SlashPaletteProps) {
  return (
    <div className="palette" role="listbox" id="composer-palette" aria-label="技能与命令">
      <div className="palette__list">
        {items.length === 0 ? (
          <div className="palette__empty">
            {loading ? '正在读取已安装技能…' : '没有匹配的技能或命令'}
          </div>
        ) : (
          items.map((item, index) => (
            <button
              key={item.id}
              id={`composer-palette-opt-${index}`}
              type="button"
              role="option"
              aria-selected={index === active}
              className={`palette__item${index === active ? ' is-on' : ''}`}
              // 保持输入框焦点：按下鼠标不抢焦点，click 时再填回
              onMouseDown={(event) => event.preventDefault()}
              onMouseEnter={() => onHover(index)}
              onClick={() => onPick(item)}
            >
              <span className="palette__icon" aria-hidden="true">
                <Icon name={item.kind === 'command' ? 'zap' : 'sparkles'} size={14} />
              </span>
              <span className="palette__main">
                <span className="palette__name">/{item.name}</span>
                <span className="palette__desc">{item.description}</span>
              </span>
              {item.hint && <span className="palette__hint">{item.hint}</span>}
            </button>
          ))
        )}
      </div>
      <div className="palette__foot">
        <span>
          <kbd>↑</kbd>
          <kbd>↓</kbd> 选择
        </span>
        <span>
          <kbd>Enter</kbd> 填入
        </span>
        <span>
          <kbd>Esc</kbd> 收起
        </span>
        <span className="palette__count">{loading ? '读取中…' : `${items.length} 项`}</span>
      </div>
    </div>
  )
}
