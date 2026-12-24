import { useCallback, useEffect, useState } from 'react'

import { api, errorText } from '../../core/api/client'
import type { ChangeStatus } from '../../core/contracts/types'
import type { ToolImage, ToolItem } from '../../core/state/chat'
import { notifyChangesChanged, onChangesChanged, requestOpenFile } from '../../shared/bus'
import { failureReason, toolSummary } from '../../shared/summary'
import { Icon, type IconName } from '../../shared/Icon'
import { WidgetView } from '../../shared/WidgetView'

const ICON: Record<ToolItem['status'], IconName> = {
  running: 'loader',
  ok: 'check',
  error: 'alert',
}

/** 只有"对一个文件动手"的工具才值得给"打开"入口；list_dir 的 path 是目录。 */
const FILE_TOOLS = new Set(['read_file', 'write_file', 'edit_file'])

/** 变更卡：从 unified diff 统计增删行数（`+++`/`---` 文件头不计）。 */
function diffStats(diff: string): { added: number; removed: number } {
  let added = 0
  let removed = 0
  for (const line of diff.split('\n')) {
    if (line.startsWith('+++') || line.startsWith('---')) continue
    if (line.startsWith('+')) added += 1
    else if (line.startsWith('-')) removed += 1
  }
  return { added, removed }
}

/** diff 行的语义分类：文件头 / hunk 头 / 新增 / 删除 / 上下文。 */
function diffLineKind(line: string): string {
  if (line.startsWith('+++') || line.startsWith('---')) return 'file'
  if (line.startsWith('@@')) return 'hunk'
  if (line.startsWith('+')) return 'add'
  if (line.startsWith('-')) return 'del'
  return 'ctx'
}

/**
 * 附图 data URL 缓存：同一张图在折叠/展开、切换会话时反复渲染，
 * 每次都回后端读一遍既浪费也会闪一下加载态。只缓内存，不写存储。
 */
const imageCache = new Map<string, string>()

function imageLabel(image: ToolImage): string {
  if (image.caption) return image.caption
  if (image.path.startsWith('data:')) return '附图'
  const name = image.path.split(/[\\/]/).pop() ?? ''
  return name || '附图'
}

/** 工具附图缩略图：先占位，按需向 `/media/file` 要 data URL；失败如实标注。 */
function ToolImageThumb({
  image,
  onZoom,
}: {
  image: ToolImage
  onZoom: (image: ToolImage, src: string) => void
}) {
  const [src, setSrc] = useState(() =>
    image.path.startsWith('data:') ? image.path : (imageCache.get(image.path) ?? ''),
  )
  const [failed, setFailed] = useState(false)
  const label = imageLabel(image)

  useEffect(() => {
    if (src || image.path.length === 0 || image.path.startsWith('data:')) return
    let alive = true
    api
      .mediaFile(image.path)
      .then((preview) => {
        if (!alive) return
        if (preview.kind === 'image') {
          imageCache.set(image.path, preview.dataUrl)
          setSrc(preview.dataUrl)
        } else {
          setFailed(true)
        }
      })
      .catch(() => {
        if (alive) setFailed(true)
      })
    return () => {
      alive = false
    }
  }, [image.path, src])

  if (!src) {
    return (
      <div
        className={`tool__thumb tool__thumb--placeholder${failed ? ' tool__thumb--failed' : ''}`}
        title={failed ? `${label}（无法预览）` : `正在读取 ${label}`}
      >
        <span className="tool__thumb-box">
          <Icon name={failed ? 'file' : 'loader'} size={16} />
        </span>
        <span className="tool__thumb-caption">
          {failed ? `${label}（无法预览）` : label}
        </span>
      </div>
    )
  }

  return (
    <button
      type="button"
      className="tool__thumb"
      title={label}
      aria-label={`查看附图：${label}`}
      onClick={() => onZoom(image, src)}
    >
      <span className="tool__thumb-box">
        <img src={src} alt={label} loading="lazy" />
      </span>
      {image.caption ? <span className="tool__thumb-caption">{image.caption}</span> : null}
    </button>
  )
}

/** 点击缩略图后的放大预览：点遮罩、关闭按钮或按 Esc 收起。 */
function ImageLightbox({
  image,
  src,
  onClose,
}: {
  image: ToolImage
  src: string
  onClose: () => void
}) {
  useEffect(() => {
    const onKey = (event: KeyboardEvent) => {
      if (event.key === 'Escape') onClose()
    }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [onClose])

  return (
    <div
      className="backdrop media-zoom"
      role="dialog"
      aria-modal="true"
      aria-label="查看工具附图"
      onClick={onClose}
    >
      <figure className="media-zoom__frame" onClick={(event) => event.stopPropagation()}>
        <img src={src} alt={imageLabel(image)} />
        <figcaption className="media-zoom__bar">
          <span className="media-zoom__caption">{imageLabel(image)}</span>
          <button type="button" className="btn btn--ghost btn--tiny" onClick={onClose}>
            关闭
          </button>
        </figcaption>
      </figure>
    </div>
  )
}

/** 变更状态的中文标签：非可操作状态在卡片上以纯文本呈现，避免误以为还能再点。 */
const CHANGE_STATUS_LABEL: Record<ChangeStatus, string> = {
  pending: '待应用',
  applied: '已应用',
  discarded: '已丢弃',
  reverted: '已撤销',
}

/** 结果 value 里没带 status 时的推断：提议恒为 pending，其余写入工具落盘即 applied。 */
function initialChangeStatus(raw: unknown, toolName: string): ChangeStatus {
  if (raw === 'pending' || raw === 'applied' || raw === 'discarded' || raw === 'reverted') {
    return raw
  }
  return toolName === 'propose_patch' ? 'pending' : 'applied'
}

/** 把应用/撤销失败的领域错误翻成中文；409 FS_STALE_VERSION 是最常见的可恢复冲突。 */
function changeErrorText(err: unknown): string {
  const code =
    err !== null && typeof err === 'object' && 'code' in err
      ? String((err as { code?: unknown }).code)
      : ''
  if (code === 'FS_STALE_VERSION') {
    return '文件在变更之后又被修改过，无法直接应用或撤销；请重新读取文件后再试。'
  }
  return errorText(err)
}

/**
 * 一次工具调用。默认折叠——对话里工具输出往往比回答长得多，
 * 全部展开会把正文挤到屏幕外。失败时自动展开，因为那时原因才是重点。
 *
 * `sessionId` 用于变更审阅：带 `change_id` 的结果（propose_patch / write_file / edit_file /
 * apply_change / revert_change）会按服务端 `GET /changes` 校准状态，并提供应用/丢弃/撤销。
 */
export function ToolCard({ item, sessionId }: { item: ToolItem; sessionId?: string | null }) {
  const [open, setOpen] = useState(item.status === 'error')
  const [zoom, setZoom] = useState<{ image: ToolImage; src: string } | null>(null)

  const valueBag =
    item.value !== null && typeof item.value === 'object' && !Array.isArray(item.value)
      ? (item.value as Record<string, unknown>)
      : {}
  const changeId = typeof valueBag.change_id === 'string' ? valueBag.change_id : ''
  const rawStatus = valueBag.status
  const [changeStatus, setChangeStatus] = useState<ChangeStatus>(() =>
    initialChangeStatus(rawStatus, item.name),
  )
  const [changeBusy, setChangeBusy] = useState<'' | 'apply' | 'revert'>('')
  const [changeError, setChangeError] = useState('')

  useEffect(() => {
    // 从"运行中"变成"失败"时自动展开；成功则保持用户当前的折叠选择。
    if (item.status === 'error') setOpen(true)
  }, [item.status])

  // 工具结果本身也带 status（例如 propose_patch 的 pending、revert_change 的 reverted），
  // 重放/重同步换了 item 时先同步回本地推断，再由服务端列表校准。
  useEffect(() => {
    setChangeStatus(initialChangeStatus(rawStatus, item.name))
    setChangeError('')
  }, [changeId, rawStatus, item.name])

  const refreshChangeStatus = useCallback(async () => {
    if (!changeId || !sessionId) return
    // 旧测试/旧后端的 api mock 可能没有该方法：有就查，查不到就保留本地推断，不让卡片崩。
    if (typeof api.listChanges !== 'function') return
    try {
      const result = await api.listChanges(sessionId)
      const record = result.changes.find((entry) => entry.id === changeId)
      if (record) setChangeStatus(record.status)
    } catch {
      // 列表拉不到不影响卡片展示本地已知状态；用户点按钮时仍会得到明确的失败原因。
    }
  }, [changeId, sessionId])

  useEffect(() => {
    // 页面刷新后以服务端台账为准：卡片挂载时核对一次真实的 change 状态。
    void refreshChangeStatus()
  }, [refreshChangeStatus])

  useEffect(() => {
    if (!sessionId) return
    return onChangesChanged((changed) => {
      if (!changed || changed === sessionId) void refreshChangeStatus()
    })
  }, [refreshChangeStatus, sessionId])

  const runChangeAction = async (action: 'apply' | 'revert') => {
    if (!sessionId || !changeId || changeBusy) return
    setChangeBusy(action)
    setChangeError('')
    try {
      if (action === 'apply') await api.applyChange(sessionId, changeId)
      else await api.revertChange(sessionId, changeId)
      // 先按动作落一个本地状态（防连点），随后以服务端列表为准校准。
      if (action === 'apply') setChangeStatus('applied')
      else setChangeStatus(item.name === 'propose_patch' && changeStatus === 'pending' ? 'discarded' : 'reverted')
      notifyChangesChanged(sessionId)
      await refreshChangeStatus()
    } catch (err) {
      setChangeError(changeErrorText(err))
    } finally {
      setChangeBusy('')
    }
  }

  const summary =
    item.status === 'error'
      ? failureReason(item.content)
      : toolSummary(item.name, item.args, item.value, item.content)
  // 兜底分支会返回"工具名 + 首行"，若首行恰好是工具名（或没有结果），
  // 右边就会重复左边一遍。宁可不显示，也别显示 "mock_observe mock_observe"。
  const showSummary = summary.length > 0 && summary !== item.name

  const hasArgs = Object.keys(item.args).length > 0
  const hasResult = item.content.trim().length > 0

  // 变更卡：write_file / edit_file 的结果 value 里带 unified diff（diff / diff_truncated）。
  // 折叠时也能在头部看到 +N/−M 的改动规模，展开后按行着色显示完整 diff。
  const diffText = typeof valueBag.diff === 'string' ? valueBag.diff : ''
  const diffTruncated = valueBag.diff_truncated === true
  const stats = diffText.length > 0 ? diffStats(diffText) : null

  // 参数里的路径：模型改了这个文件，用户十有八九想看一眼——原来只能自己记住路径，
  // 再去工作区里一层层点开。
  const targetPath = typeof item.args.path === 'string' ? item.args.path : ''
  const canOpen =
    targetPath.length > 0 &&
    !targetPath.startsWith('/') &&
    !targetPath.includes('..') &&
    FILE_TOOLS.has(item.name)

  return (
    <div className={`tool tool--${item.status}`}>
      <div className="tool__row">
        <button
          className="tool__head"
          onClick={() => setOpen((prev) => !prev)}
          type="button"
          aria-expanded={open}
        >
          <span className="tool__icon">
            <Icon name={ICON[item.status]} size={14} />
          </span>
          <span className="tool__name">{item.name}</span>
          {showSummary && <span className="tool__summary">{summary}</span>}
          {stats && stats.added + stats.removed > 0 && (
            <span className="tool__diff-stat" aria-label="变更行数">
              <span className="tool__diff-stat--add">+{stats.added}</span>
              <span className="tool__diff-stat--del">−{stats.removed}</span>
            </span>
          )}
          <span className="tool__meta">
            {item.status === 'running' ? '运行中' : `${item.durationMs} ms`}
          </span>
        </button>
        {canOpen && (
          <button
            className="tool__open"
            type="button"
            title={`在文件抽屉中打开 ${targetPath}`}
            aria-label={`在文件抽屉中打开 ${targetPath}`}
            onClick={() => requestOpenFile(targetPath)}
          >
            <Icon name="file" size={12} />
            <span className="tool__open-text">打开</span>
          </button>
        )}
        {/* 折叠箭头留在最右边：它是"这行能展开"的信号，被「打开」挡住就失效了。 */}
        <Icon
          name={open ? 'chevronDown' : 'chevronRight'}
          size={14}
          className="tool__chev"
        />
      </div>

      {changeId.length > 0 && (
        <div className="tool__change" role="group" aria-label="变更操作">
          {changeStatus === 'pending' && item.name === 'propose_patch' ? (
            <>
              <button
                type="button"
                className="btn btn--tiny tool__change-btn tool__change-btn--primary"
                disabled={changeBusy !== '' || !sessionId}
                onClick={() => void runChangeAction('apply')}
              >
                {changeBusy === 'apply' ? '应用中…' : '应用'}
              </button>
              <button
                type="button"
                className="btn btn--ghost btn--tiny tool__change-btn"
                disabled={changeBusy !== '' || !sessionId}
                onClick={() => void runChangeAction('revert')}
              >
                {changeBusy === 'revert' ? '丢弃中…' : '丢弃'}
              </button>
            </>
          ) : changeStatus === 'applied' ? (
            <button
              type="button"
              className="btn btn--ghost btn--tiny tool__change-btn"
              disabled={changeBusy !== '' || !sessionId}
              onClick={() => void runChangeAction('revert')}
            >
              {changeBusy === 'revert' ? '撤销中…' : '撤销'}
            </button>
          ) : (
            <span className="tool__change-state">{CHANGE_STATUS_LABEL[changeStatus]}</span>
          )}
          {changeError && (
            <span className="tool__change-err" role="alert">
              {changeError}
            </span>
          )}
        </div>
      )}

      {item.images.length > 0 && (
        <div
          className={`tool__images${item.images.length === 1 ? ' tool__images--single' : ''}`}
          aria-label="工具附图"
        >
          {item.images.map((image, index) => (
            <ToolImageThumb
              key={`${image.path}-${index}`}
              image={image}
              onZoom={(next, src) => setZoom({ image: next, src })}
            />
          ))}
        </div>
      )}

      {item.widgets.map((widget, index) => (
        <WidgetView key={index} widget={widget} />
      ))}

      {open && (
        <div className="tool__body">
          {hasArgs && (
            <div className="tool__section">
              <div className="tool__label">参数</div>
              <pre className="tool__code">{JSON.stringify(item.args, null, 2)}</pre>
            </div>
          )}
          {diffText.length > 0 && (
            <div className="tool__section">
              <div className="tool__label">变更{diffTruncated ? '（已截断）' : ''}</div>
              <pre className="tool__diff" aria-label="文件变更 diff">
                {diffText.split('\n').map((line, index) => (
                  <span
                    key={index}
                    className={`tool__diff-line tool__diff-line--${diffLineKind(line)}`}
                  >
                    {line || ' '}
                  </span>
                ))}
              </pre>
            </div>
          )}
          {hasResult && (
            <div className="tool__section">
              <div className="tool__label">{item.status === 'error' ? '错误' : '结果'}</div>
              <pre className={`tool__code${item.status === 'error' ? ' tool__code--error' : ''}`}>
                {item.content}
              </pre>
            </div>
          )}
          {item.decision && item.decision !== 'allow' && (
            <div className="tool__section">
              <div className="tool__label">审批</div>
              <div className="small muted">{item.decision}</div>
            </div>
          )}
        </div>
      )}

      {zoom && (
        <ImageLightbox image={zoom.image} src={zoom.src} onClose={() => setZoom(null)} />
      )}
    </div>
  )
}
