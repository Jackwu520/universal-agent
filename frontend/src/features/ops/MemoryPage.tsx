import type { SessionMeta } from '../../core/contracts/types'
import { OpsPage } from './OpsCenter'

/** 记忆中心：长期记忆 + 经验（从旧操作台拆出的两个页签）。 */
export function MemoryPage({
  sessions,
  currentId,
}: {
  sessions: SessionMeta[]
  currentId: string | null
}) {
  return (
    <OpsPage
      title="记忆中心"
      subtitle="长期记忆与经验沉淀。所有数据直接来自后端持久化服务，缺失的能力如实降级展示。"
      tabs={['memory', 'experience']}
      sessions={sessions}
      currentId={currentId}
    />
  )
}
