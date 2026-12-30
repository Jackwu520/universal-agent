import type { ComponentType } from 'react'

import type { AvatarId } from '../core/state/theme'
import { Fish, type FishBaseMood } from './Fish'

/** 阿墨保留原有身份和行为，外观由月光银机器人绘制。 */
export type AvatarMood = FishBaseMood

export interface AvatarRendererProps {
  mood: AvatarMood
  /** 输入框里已经有字：角色歪头看你，也不自言自语。 */
  typing?: boolean
  /** 出错时点角色 = 把它扶正。 */
  onPoke?: () => void
  /** 账本翻开时收住角色声音与自主动作。 */
  paused?: boolean
  /** 双击角色：开关「阿墨的账本」。 */
  onQuota?: () => void
}

interface AvatarMeta {
  id: AvatarId
  label: string
  Renderer: ComponentType<AvatarRendererProps>
}

export const AVATARS: Record<AvatarId, AvatarMeta> = {
  amo: { id: 'amo', label: '月光银 · 阿墨', Renderer: Fish },
}

interface AvatarStageProps extends AvatarRendererProps {
  avatarId: AvatarId
  enabled: boolean
}

/** 角色开关关闭（`appearance.avatarEnabled=false`）时不挂载任何角色 DOM。 */
export function AvatarStage({ avatarId, enabled, ...props }: AvatarStageProps) {
  if (!enabled) return null
  const entry = AVATARS[avatarId] ?? AVATARS.amo
  const Renderer = entry.Renderer
  return <Renderer {...props} />
}

export type { FishBaseMood }
