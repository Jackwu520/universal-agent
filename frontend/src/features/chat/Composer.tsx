import { useCallback, useEffect, useRef, useState } from 'react'

import { AvatarStage, type AvatarMood } from '../../avatar/AvatarStage'
import { QuotaCard } from '../../avatar/QuotaCard'
import { api } from '../../core/api/client'
import type { AttachmentRef, AttachmentUploadResult, PermissionMode } from '../../core/contracts/types'
import type { AvatarId } from '../../core/state/theme'
import { Icon } from '../../shared/Icon'
import { PermissionPicker } from './PermissionPicker'

interface ComposerProps {
  streaming: boolean
  disabled: boolean
  permission: PermissionMode
  /** 角色此刻的姿势（由外层从运行状态派生）。 */
  fishMood: AvatarMood
  /** 当前角色 id 与开关：与主题皮肤解耦，可单独关闭。 */
  avatarId: AvatarId
  avatarEnabled: boolean
  /** 出错时点角色：顺手清掉错误条。 */
  onFishPoke?: () => void
  onPermissionChange: (mode: PermissionMode) => void
  onSend: (text: string, attachments: AttachmentRef[]) => void
  /** 运行中追加指令：走 `POST /sessions/{id}/steer`，下一个 step 边界进上下文。 */
  onSteer: (text: string) => void
  onStop: () => void
  /** 当前会话 id；有会话才能上传附件（字节落盘到该会话 name 下）。 */
  sessionId: string | null
}

/** 输入框里的一枚附件：上传中 / 已就绪 / 失败三态。 */
interface PendingAttachment {
  key: string
  name: string
  mime: string
  status: 'uploading' | 'ready' | 'error'
  ref?: AttachmentRef
  error?: string
}

// 前端先按扩展名做一次快速判断，给出即时提示；后端仍会独立白名单校验。
const TEXT_EXT = /\.(txt|md|markdown|csv|json|jsonl|log|py|js|jsx|ts|tsx|java|c|cpp|h|hpp|go|rs|rb|php|sh|sql|yaml|yml|toml|ini|xml|html|css)$/i
const DOC_EXT = /\.(pdf|docx|xlsx|xls)$/i
const IMAGE_EXT = /\.(png|jpe?g|webp|gif|bmp)$/i
const SUPPORTED = new RegExp(
  `(${TEXT_EXT.source.slice(1, -1)}|${DOC_EXT.source.slice(1, -1)}|${IMAGE_EXT.source.slice(1, -1)})$`,
  'i',
)

function fileBase64(file: File): Promise<string> {
  return new Promise((resolve, reject) => {
    const reader = new FileReader()
    reader.onload = () => {
      const result = reader.result as string
      resolve(result.slice(result.indexOf(',') + 1))
    }
    reader.onerror = () => reject(new Error('读取文件失败'))
    reader.readAsDataURL(file)
  })
}

let attachmentSeq = 0
function nextKey(): string {
  attachmentSeq += 1
  return `att-${Date.now()}-${attachmentSeq}`
}

/**
 * 输入台。空闲时 Enter 发送 / Shift+Enter 换行；运行中不锁输入框——
 * 输入的文字变成「插话」发给后端，在下一个 step 边界进入上下文（TASK-06）。
 *
 * 附件：按钮选择 / Ctrl+V 粘贴（含截图）/ 拖拽三种入口，上传后以 chip 展示、
 * 可单独移除；发送时把已就绪的引用随消息一起交给后端。
 */
export function Composer({
  streaming,
  disabled,
  permission,
  fishMood,
  avatarId,
  avatarEnabled,
  onFishPoke,
  onPermissionChange,
  onSend,
  onSteer,
  onStop,
  sessionId,
}: ComposerProps) {
  const [text, setText] = useState('')
  const [quotaOpen, setQuotaOpen] = useState(false)
  const [attachments, setAttachments] = useState<PendingAttachment[]>([])
  const [dragOver, setDragOver] = useState(false)
  const [notice, setNotice] = useState('')
  const ref = useRef<HTMLTextAreaElement>(null)
  const fileInput = useRef<HTMLInputElement>(null)
  const closeQuota = useCallback(() => setQuotaOpen(false), [])
  const toggleQuota = useCallback(() => setQuotaOpen((prev) => !prev), [])

  // 高度跟着内容长，但到上限就内部滚动，避免输入框把对话区顶没。
  useEffect(() => {
    const node = ref.current
    if (!node) return
    node.style.height = 'auto'
    node.style.height = `${Math.min(node.scrollHeight, 220)}px`
  }, [text])

  const addFiles = useCallback(
    (files: File[]) => {
      if (!files.length) return
      if (!sessionId) {
        setNotice('请先选择一个会话，再上传附件')
        return
      }
      const accepted: File[] = []
      const rejected: string[] = []
      for (const file of files) {
        if (SUPPORTED.test(file.name)) accepted.push(file)
        else rejected.push(file.name)
      }
      if (rejected.length) {
        setNotice(`不支持的格式：${rejected.join('、')}。支持：TXT/MD/PDF/Word/Excel/CSV/JSON/源码/图片`)
      } else {
        setNotice('')
      }
      const pending: PendingAttachment[] = accepted.map((file) => ({
        key: nextKey(),
        name: file.name,
        mime: file.type || 'application/octet-stream',
        status: 'uploading',
      }))
      setAttachments((prev) => [...prev, ...pending])
      accepted.forEach(async (file, i) => {
        const key = pending[i].key
        try {
          const dataBase64 = await fileBase64(file)
          const result: AttachmentUploadResult = await api.uploadAttachment(sessionId, {
            name: file.name,
            mime: file.type || 'application/octet-stream',
            dataBase64,
          })
          const ref_: AttachmentRef = {
            attachment_id: result.attachment_id,
            name: result.name,
            mime: result.mime,
            category: result.category,
            text_path: result.text_path,
            workspace_path: result.workspace_path,
          }
          setAttachments((prev) =>
            prev.map((a) => (a.key === key ? { ...a, status: 'ready', ref: ref_ } : a)),
          )
        } catch (err) {
          const message = err instanceof Error ? err.message : String(err)
          setAttachments((prev) =>
            prev.map((a) =>
              a.key === key ? { ...a, status: 'error', error: message } : a,
            ),
          )
        }
      })
    },
    [sessionId],
  )

  const removeAttachment = useCallback((key: string) => {
    setAttachments((prev) => prev.filter((a) => a.key !== key))
  }, [])

  const readyRefs = attachments
    .filter((a) => a.status === 'ready' && a.ref)
    .map((a) => a.ref as AttachmentRef)
  const uploading = attachments.some((a) => a.status === 'uploading')

  const submit = () => {
    const value = text.trim()
    if ((!value && !readyRefs.length) || disabled || uploading) return
    if (streaming) {
      onSteer(value || '（附件）')
      setText('')
      return
    }
    onSend(value || '请分析我上传的附件', readyRefs)
    setText('')
    setAttachments([])
    setNotice('')
  }

  return (
    <div className={`composer${permission === 'allow' ? ' composer--loose' : ''}`}>
      <div className="composer__inner">
        <AvatarStage
          avatarId={avatarId}
          enabled={avatarEnabled}
          mood={fishMood}
          typing={text.length > 0}
          onPoke={onFishPoke}
          paused={quotaOpen}
          onQuota={toggleQuota}
        />
        <QuotaCard open={quotaOpen} onClose={closeQuota} />
        <div
          className={`composer__box${dragOver ? ' composer__box--drop' : ''}`}
          onDragOver={(event) => {
            event.preventDefault()
            if (event.dataTransfer.types.includes('Files')) setDragOver(true)
          }}
          onDragLeave={(event) => {
            if (!event.currentTarget.contains(event.relatedTarget as Node)) setDragOver(false)
          }}
          onDrop={(event) => {
            event.preventDefault()
            setDragOver(false)
            addFiles(Array.from(event.dataTransfer.files))
          }}
        >
          {attachments.length > 0 && (
            <div className="composer__attachments">
              {attachments.map((a) => (
                <span
                  key={a.key}
                  className={`composer__chip composer__chip--${a.status}`}
                  title={a.error ?? a.name}
                >
                  <Icon name="paperclip" size={12} />
                  <span className="composer__chip-name">{a.name}</span>
                  {a.status === 'uploading' && <span className="composer__chip-state">上传中…</span>}
                  {a.status === 'error' && <span className="composer__chip-state">失败</span>}
                  <button
                    type="button"
                    className="composer__chip-remove"
                    onClick={() => removeAttachment(a.key)}
                    aria-label={`移除 ${a.name}`}
                    title="移除"
                  >
                    ×
                  </button>
                </span>
              ))}
            </div>
          )}
          <textarea
            ref={ref}
            className="composer__input"
            value={text}
            rows={1}
            aria-label="输入消息"
            placeholder={
              disabled
                ? '先选择一个会话'
                : streaming
                  ? '运行中：可以在这里追加指令，会在下一步生效（Enter 发送）'
                  : '输入消息，Enter 发送；可粘贴 / 拖入文件'
            }
            disabled={disabled}
            onChange={(event) => setText(event.target.value)}
            onPaste={(event) => {
              const files = Array.from(event.clipboardData.items)
                .filter((item) => item.kind === 'file')
                .map((item) => item.getAsFile())
                .filter((f): f is File => f !== null)
              if (files.length) {
                event.preventDefault()
                addFiles(files)
              }
            }}
            onKeyDown={(event) => {
              if (event.key === 'Enter' && !event.shiftKey && !event.nativeEvent.isComposing) {
                event.preventDefault()
                submit()
              }
            }}
          />
          <input
            ref={fileInput}
            type="file"
            multiple
            className="composer__file-input"
            onChange={(event) => {
              addFiles(Array.from(event.target.files ?? []))
              event.target.value = ''
            }}
          />
          {streaming ? (
            <div className="composer__running">
              {text.trim() ? (
                <button
                  className="composer__steer"
                  onClick={submit}
                  type="button"
                  aria-label="发送插话"
                  title="插话：下一个 step 边界进入上下文"
                >
                  <Icon name="arrowUp" size={14} />
                  插话
                </button>
              ) : null}
              <button className="composer__stop" onClick={onStop} type="button" aria-label="停止生成">
                <Icon name="stop" size={13} />
                停止
              </button>
            </div>
          ) : (
            <button
              className="composer__send"
              onClick={submit}
              disabled={(!text.trim() && !readyRefs.length) || disabled || uploading}
              type="button"
              aria-label="发送"
              title="发送（Enter）"
            >
              <Icon name="arrowUp" size={18} />
            </button>
          )}
        </div>
        {notice && <div className="composer__notice">{notice}</div>}
        <div className="composer__footer">
          <button
            type="button"
            className="composer__attach"
            onClick={() => fileInput.current?.click()}
            disabled={!sessionId}
            title="上传附件（TXT/MD/PDF/Word/Excel/CSV/JSON/源码/图片），也可 Ctrl+V 粘贴或拖入"
          >
            <Icon name="paperclip" size={13} />
            <span>附件</span>
          </button>
          <PermissionPicker value={permission} onChange={onPermissionChange} />
          <button
            type="button"
            className={`composer__quota${quotaOpen ? ' is-on' : ''}`}
            onClick={toggleQuota}
            aria-expanded={quotaOpen}
            title="阿墨的账本：看看当前模型的额度与用量（双击阿墨也行）"
          >
            <Icon name="sparkles" size={12} />
            <span className="composer__quota-text">阿墨账本</span>
          </button>
          <span className="composer__meta">
            <span className="composer__kbd">
              <kbd>Enter</kbd> {streaming ? '插话' : '发送'} · <kbd>Shift</kbd> + <kbd>Enter</kbd> 换行
            </span>
            {text.length > 0 && <span className="composer__count">{text.length} 字</span>}
          </span>
        </div>
      </div>
    </div>
  )
}
