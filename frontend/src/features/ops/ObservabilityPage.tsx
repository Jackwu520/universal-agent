import type { SessionMeta } from '../../core/contracts/types'
import { OpsPage } from './OpsCenter'

/** 运行观测：运行状态 / 当前会话上下文 / 模型请求 / 后台作业；排障明细在 系统设置 › 诊断。 */
export function ObservabilityPage({
  sessions,
  currentId,
  onOpenDiagnostics,
}: {
  sessions: SessionMeta[]
  currentId: string | null
  onOpenDiagnostics?: () => void
}) {
  return (
    <OpsPage
      title="运行观测"
      subtitle="运行状态、当前会话上下文、模型请求与后台作业。工具清单、原始预算与会话明细已移到 系统设置 › 诊断。"
      tabs={['runtime', 'trace', 'jobs']}
      sessions={sessions}
      currentId={currentId}
      onOpenDiagnostics={onOpenDiagnostics}
    />
  )
}
