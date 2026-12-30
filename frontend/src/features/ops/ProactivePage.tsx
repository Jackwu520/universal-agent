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
      embedded
      title="定时任务与提醒"
      subtitle="查看下次执行时间、管理计划，或核对最近的触发记录。"
      tabs={['schedule']}
      sessions={sessions}
      currentId={currentId}
    />
  )
}
