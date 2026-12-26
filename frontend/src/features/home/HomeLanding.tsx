import { useEffect, useMemo, useRef, useState } from 'react'

import { api } from '../../core/api/client'
import type {
  AttachmentRef,
  PermissionMode,
  RuntimeInfo,
  WorldInfo,
} from '../../core/contracts/types'
import type { AppearanceConfig } from '../../core/state/theme'
import { Icon, type IconName } from '../../shared/Icon'
import { isSkillEnabled, loadSkillsBundle } from '../../shared/skills'
import { Composer } from '../chat/Composer'

/** 首页底部的三条起手式。 */
const PROMPTS = [
  '列一下 src 目录，统计 Python 文件数',
  '读 README.md，总结这个项目在做什么',
  '看看当前家用设备的在线状态',
]

interface CapabilityCard {
  id: string
  title: string
  desc: string
  icon: IconName
  /** 发出去的提示词；文档卡片不直接发送（需要用户先附文件）。 */
  prompt?: string
}

const CARDS: CapabilityCard[] = [
  {
    id: 'files',
    title: '管理电脑文件',
    desc: '浏览工作区、读写文件、执行命令',
    icon: 'folder',
    prompt: '列出当前工作区的目录结构，并说明每个文件的用途',
  },
  {
    id: 'research',
    title: '搜索与研究',
    desc: '联网检索资料并汇总结论与来源',
    icon: 'globe',
    prompt: '帮我搜索最新资料并整理成结论，附上来源',
  },
  {
    id: 'routine',
    title: '安排日常任务',
    desc: '设置提醒、定时任务与主动跟进',
    icon: 'bell',
    prompt: '每天上午 9 点提醒我整理当天的待办事项',
  },
  {
    id: 'docs',
    title: '处理文档资料',
    desc: '阅读、总结与整理上传的文档附件',
    icon: 'file',
  },
]

interface HomeLandingProps {
  permission: PermissionMode
  appearance: AppearanceConfig
  runtimeInfo: RuntimeInfo | null
  onPermissionChange: (mode: PermissionMode) => void
  /** 首页发送：总是新建会话并进入对话页。 */
  onSend: (text: string, attachments: AttachmentRef[]) => void
  onSteer: (text: string) => void
  onStop: () => void
  onHint: (text: string) => void
}

/**
 * 对话首页（首页落地页）：居中问候 + 四张能力卡片 + 大输入栏 + 起手式。
 * 卡片只显示当前后端真实启用的能力（工具组 / 功能开关 / 附件），未启用不显示、不造假。
 */
export function HomeLanding({
  permission,
  appearance,
  runtimeInfo,
  onPermissionChange,
  onSend,
  onSteer,
  onStop,
  onHint,
}: HomeLandingProps) {
  const [worlds, setWorlds] = useState<WorldInfo[] | null>(null)
  const [skillCount, setSkillCount] = useState(0)
  const innerRef = useRef<HTMLDivElement>(null)

  useEffect(() => {
    let alive = true
    const load = async () => {
      try {
        const list = await api.worlds()
        if (alive && Array.isArray(list)) setWorlds(list)
      } catch {
        if (alive) setWorlds([])
      }
      const bundle = await loadSkillsBundle()
      if (alive && !bundle.error) {
        setSkillCount(bundle.skills.filter((item) => isSkillEnabled(item)).length)
      }
      // 技能接口不可用：文档卡片仍以附件能力为准。
    }
    void load()
    return () => {
      alive = false
    }
  }, [])

  const cards = useMemo(() => {
    const features = runtimeInfo?.features
    const webReady = (worlds ?? []).some(
      (world) => world.name === 'web' && world.enabled && world.available,
    )
    const routineReady = Boolean(
      features &&
        (features.reminders || features.scheduler || features.event_rules || features.proactive),
    )
    const docsReady = Boolean(features?.attachments) || skillCount > 0
    const enabled: Record<string, boolean> = {
      files: true,
      research: webReady,
      routine: routineReady,
      docs: docsReady,
    }
    return CARDS.filter((card) => enabled[card.id])
  }, [worlds, runtimeInfo, skillCount])

  const activate = (card: CapabilityCard) => {
    if (card.prompt) {
      onSend(card.prompt, [])
      return
    }
    innerRef.current?.querySelector<HTMLTextAreaElement>('[aria-label="输入消息"]')?.focus()
    onHint('点输入框的附件按钮或直接拖入文档，再告诉我怎么处理')
  }

  return (
    <div className="landing">
      <div className="landing__inner" ref={innerRef}>
        <div className="landing__hero">
          <span className="landing__mark" aria-hidden="true" />
          <h1 className="landing__title">你好，我是 Universal Agent</h1>
          <p className="landing__sub">
            记住你的偏好，规划步骤、调用工具，把电脑、手机与设备上的事做完。
          </p>
        </div>

        {cards.length > 0 && (
          <div className="landing__cards" aria-label="能力">
            {cards.map((card) => (
              <button
                key={card.id}
                type="button"
                className="landing__card"
                onClick={() => activate(card)}
              >
                <span className="landing__cardicon">
                  <Icon name={card.icon} size={18} />
                </span>
                <span className="landing__cardtext">
                  <b>{card.title}</b>
                  <span>{card.desc}</span>
                </span>
              </button>
            ))}
          </div>
        )}

        <div className="landing__composer">
          <Composer
            streaming={false}
            disabled={false}
            sessionId={null}
            permission={permission}
            fishMood="idle"
            avatarId={appearance.avatarId}
            avatarEnabled={appearance.avatarEnabled}
            onPermissionChange={onPermissionChange}
            onSend={onSend}
            onSteer={onSteer}
            onStop={onStop}
          />
        </div>

        <div className="landing__chips">
          <span className="landing__chipslabel">试试</span>
          {PROMPTS.map((prompt) => (
            <button
              key={prompt}
              type="button"
              className="landing__chip"
              onClick={() => onSend(prompt, [])}
            >
              {prompt}
            </button>
          ))}
        </div>
      </div>
    </div>
  )
}
