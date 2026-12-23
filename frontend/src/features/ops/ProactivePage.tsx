import type { SessionMeta } from '../../core/contracts/types'
import { OpsPage } from './OpsCenter'

/** 主动服务：主动决策 / 心跳长期任务 / 统一调度与提醒（SchedulePanel 内分节展示）。 */
export function ProactivePage({
  sessions,
  currentId,
}: {
  sessions: SessionMeta[]
  currentId: string | null
}) {
  return (
    <OpsPage
      title="主动服务"
      subtitle="主动决策、心跳长期任务、统一调度与提醒。后端未装配的能力如实显示不可用，不模拟、不伪造。"
      tabs={['schedule']}
      sessions={sessions}
      currentId={currentId}
    />
  )
}
