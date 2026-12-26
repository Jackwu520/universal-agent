import { api, errorText } from '../core/api/client'
import type { ExtensionEntry, SkillError, SkillInfo } from '../core/contracts/types'

export interface SkillsBundle {
  skills: SkillInfo[]
  broken: SkillError[]
  error?: string
}

/** 技能启用判定：技能自身与扩展视图的 entry.enabled 任一为 false 即停用（缺省按启用）。 */
export function isSkillEnabled(skill: SkillInfo, entry?: ExtensionEntry | null): boolean {
  return skill.enabled !== false && entry?.enabled !== false
}

/** 一次性读取技能清单与加载失败清单；失败清单缺失不影响主列表。 */
export async function loadSkillsBundle(): Promise<SkillsBundle> {
  try {
    const [skills, broken] = await Promise.all([
      api.skills(),
      api.skillErrors().catch(() => [] as SkillError[]),
    ])
    return {
      skills: Array.isArray(skills) ? skills : [],
      broken: Array.isArray(broken) ? broken : [],
    }
  } catch (err: unknown) {
    return { skills: [], broken: [], error: errorText(err) }
  }
}
