import type { SessionMeta } from '../../core/contracts/types'
import { OpsPage } from './OpsCenter'

/** 运行观测：运行与上下文 / 模型请求 / 后台作业。 */
export function ObservabilityPage({
  sessions,
  currentId,
}: {
  sessions: SessionMeta[]
  currentId: string | null
}) {
  return (
    <OpsPage
      title="运行观测"
      subtitle="运行与上下文、模型请求与后台作业。所有数据直接来自后端，缺失的能力如实降级展示。"
      tabs={['runtime', 'trace', 'jobs']}
      sessions={sessions}
      currentId={currentId}
    />
  )
}
