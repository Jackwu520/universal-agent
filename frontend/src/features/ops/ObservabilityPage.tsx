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
      embedded
      title="运行记录与模型请求"
      subtitle="查看当前会话用到的上下文，或按请求排查模型错误。"
      tabs={['runtime', 'trace', 'jobs']}
      sessions={sessions}
      currentId={currentId}
      onOpenDiagnostics={onOpenDiagnostics}
    />
  )
}
