import type { ApprovalRequest } from '../../core/contracts/types'
import { Icon } from '../../shared/Icon'

interface ApprovalDialogProps {
  request: ApprovalRequest
  queued: number
  onDecide: (approved: boolean, applyToSession: boolean) => void
}

const DANGER_CLASS: Record<string, string> = {
  read: 'badge--read',
  write: 'badge--write',
  exec: 'badge--exec',
}

/**
 * 审批弹窗。
 *
 * 三个按钮而不是两个：拒绝 / 允许 / 本会话全部允许。少了第三个，一次多步任务会弹出
 * 十几次同样的框，人就开始无脑点"允许"——那等于没有审批。
 */
export function ApprovalDialog({ request, queued, onDecide }: ApprovalDialogProps) {
  const badge = DANGER_CLASS[request.danger] ?? 'badge--neutral'

  return (
    <div className="backdrop">
      <div className="dialog" role="dialog" aria-modal="true">
        <div className="dialog__head">
          <div className="dialog__title">
            <Icon name="alert" size={16} />
            <span>需要确认工具调用</span>
          </div>
          <div className="small faint" style={{ marginTop: 4 }}>
            {request.tool}
            {queued > 1 ? ` · 还有 ${queued - 1} 个待处理` : ''}
          </div>
        </div>

        <div className="dialog__body">
          <div className="kv">
            <div className="kv__key">工具 / 危险级别</div>
            <div className="row">
              <span className="mono">{request.tool}</span>
              <span className={`badge ${badge}`}>{request.danger}</span>
            </div>
          </div>

          <div className="kv">
            <div className="kv__key">原因</div>
            <div>{request.reason || '策略要求人工确认'}</div>
          </div>

          <div className="kv">
            <div className="kv__key">参数</div>
            <pre className="tool__code">{JSON.stringify(request.arguments, null, 2)}</pre>
          </div>
        </div>

        <div className="dialog__foot">
          <button className="btn" onClick={() => onDecide(false, false)} type="button">
            拒绝
          </button>
          <button className="btn" onClick={() => onDecide(true, true)} type="button">
            本会话全部允许
          </button>
          <button
            className="btn btn--primary"
            onClick={() => onDecide(true, false)}
            type="button"
            autoFocus
          >
            允许
          </button>
        </div>
      </div>
    </div>
  )
}
