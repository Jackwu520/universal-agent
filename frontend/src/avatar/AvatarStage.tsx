import type { ComponentType } from 'react'

import type { AvatarId } from '../core/state/theme'
import { Fish, type FishBaseMood } from './Fish'

/**
 * 角色渲染边界（TASK-10 / FE-04 接入点）。
 *
 * 中台只认 `AvatarRendererProps`，不认具体是谁画的：现在唯一渲染器是静态素材 +
 * CSS 动效的案头鲸「阿墨」（`Fish`）；以后接 Live2D / 口型 / 视觉跟随 / 桌面人物时，
 * 新增一个渲染器并登记到 `AVATAR_RENDERERS` 即可，Composer 与中台不需要改。
 * 本阶段**不**引入任何语音、摄像头或 Live2D 依赖，也不替换现有素材。
 */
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
  amo: { id: 'amo', label: '案头鲸 · 阿墨', Renderer: Fish },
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
