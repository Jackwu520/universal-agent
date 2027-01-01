import { useCallback, useEffect, useImperativeHandle, useMemo, useRef, useState, useSyncExternalStore, type Ref } from 'react'

import { Robot } from '../../avatar/Robot'
import { AvatarStage, type AvatarMood } from '../../avatar/AvatarStage'
import { QuotaCard } from '../../avatar/QuotaCard'
import { api } from '../../core/api/client'
import type {
  AgentCard,
  AttachmentRef,
  GroupRouting,
  ModelsView,
  PermissionMode,
} from '../../core/contracts/types'
import type { AvatarId } from '../../core/state/theme'
import { stopAnnounce } from '../../core/voice/announcer'
import { createMicCapture, fetchVoiceStatus, VoiceStream } from '../../core/voice/voiceClient'
import { Icon } from '../../shared/Icon'
import { useClickOutside, useEscape } from '../../shared/useDismiss'
import { PermissionPicker } from './PermissionPicker'
import { useChatAttachments } from './useChatAttachments'
import { EMPTY_TEXT_DRAFT, TextDrafts } from './textDrafts'

const subscribeToNoDraft = () => () => undefined
import {
  BUILTIN_COMMANDS,
  filterPalette,
  skillItems,
  slashQuery,
  SlashPalette,
  type PaletteItem,
} from './SlashPalette'

interface ComposerProps {
  mentionRef?: Ref<(name: string) => void>
  groupSize?: number
  groupRouting?: GroupRouting
  workbench?: boolean
  home?: boolean
  promptRef?: Ref<(prompt: string) => void>
  project?: string | null
  onProject?: () => void
  models?: ModelsView | null
  drafts?: TextDrafts
  onConfigureModel?: () => void
  onBrowse?: () => void
  onCollaborate?: () => void
  onTerminal?: () => void
  terminalOpen?: boolean
  onToggleGroup?: () => void
  groupExpanded?: boolean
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
  /** Resolves on receipt, not generation completion; false means unconfirmed (never auto-retry). */
  onSend: (text: string, attachments: AttachmentRef[]) => void | boolean | Promise<void | boolean>
  /** 运行中追加指令：走 `POST /sessions/{id}/steer`，下一个 step 边界进上下文。 */
  onSteer: (text: string) => void | boolean | Promise<void | boolean>
  onStop: () => void
  /** 当前会话 id；有会话才能上传附件（字节落盘到该会话 name 下）。 */
  sessionId: string | null
  /** 当前会话绑定的模型档案 id（null/缺省 = 跟随默认模型）。 */
  modelId?: string | null
  /** 切换当前会话使用的模型（下一轮生效）；不传则不显示模型切换。 */
  onModelChange?: (modelId: string | null) => void | Promise<void>
  /** 可选的外部智能体（已安装、已启用且已适配单聊；空数组则只显示内置阿墨）。 */
  agents?: AgentCard[]
  /** 当前会话绑定的外部智能体 id；null/缺省 = 内置阿墨。 */
  agentId?: string | null
  /** 切换当前会话绑定的智能体（下一轮生效）；不传则不显示智能体选择器。 */
  onAgentChange?: (agentId: string | null) => void | Promise<void>
  /** 多智能体群聊（M2）：运行中不可插话（每次派发整批完成才返回），提示文案也不同。 */
  group?: boolean
}

/** 一次语音输入会话（录音采集 + 识别 WS）；`gen` 用于丢弃被取消后的迟到回调。 */
interface VoiceSession {
  gen: number
  capture: ReturnType<typeof createMicCapture>
  stream: VoiceStream | null
  ready: boolean
}

type VoicePhase = 'idle' | 'recording' | 'finishing'

/**
 * 输入台。空闲时 Enter 发送 / Shift+Enter 换行；运行中不锁输入框——
 * 输入的文字变成「插话」发给后端，在下一个 step 边界进入上下文（TASK-06）。
 *
 * 附件：按钮选择 / Ctrl+V 粘贴（含截图）/ 拖拽三种入口，上传后以 chip 展示、
 * 可单独移除；发送时把已就绪的引用随消息一起交给后端。
 */
export function Composer({
  mentionRef,
  groupRouting,
  groupSize,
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
  modelId,
  onModelChange,
  agents,
  agentId,
  onAgentChange,
  group = false,
  workbench = false,
  home = false,
  promptRef,
  project,
  onProject,
  models,
  drafts,
  onConfigureModel,
  onBrowse,
  onCollaborate,
  onTerminal,
  terminalOpen,
  onToggleGroup,
  groupExpanded,
}: ComposerProps) {
  const [localText, setLocalText] = useState('')
  const localEditVersion = useRef(0)
  const draft = useSyncExternalStore(
    drafts?.subscribe ?? subscribeToNoDraft,
    () => drafts?.snapshot(sessionId) ?? EMPTY_TEXT_DRAFT,
  )
  const text = drafts ? draft.text : localText
  const setText = useCallback((next: string | ((value: string) => string)) => {
    if (drafts) {
      const value = drafts.snapshot(sessionId).text
      drafts.set(sessionId, typeof next === 'function' ? next(value) : next)
    } else {
      localEditVersion.current += 1
      setLocalText(next)
    }
  }, [drafts, sessionId])
  const [localSending, setLocalSending] = useState(false)
  const sendingRef = useRef(false)
  const sendPending = drafts ? Boolean(draft.pending) : localSending
  const mounted = useRef(false)
  useEffect(() => {
    mounted.current = true
    return () => { mounted.current = false }
  }, [])
  const [quotaOpen, setQuotaOpen] = useState(false)
  const [localCatalog, setCatalog] = useState<ModelsView | null>(null)
  const catalog = models === undefined ? localCatalog : models
  const [modelOpen, setModelOpen] = useState(false)
  const [modelBusy, setModelBusy] = useState(false)
  const modelRef = useRef<HTMLDivElement>(null)
  const [agentOpen, setAgentOpen] = useState(false)
  const [agentBusy, setAgentBusy] = useState(false)
  const agentRef = useRef<HTMLDivElement>(null)
  const [dragOver, setDragOver] = useState(false)
  const [notice, setNotice] = useState('')
  const { attachments, addFiles, removeAttachment, clearSent, readyRefs, readyKeys, uploading } =
    useChatAttachments(sessionId, setNotice)
  const [voiceReady, setVoiceReady] = useState(false)
  const [voicePhase, setVoicePhase] = useState<VoicePhase>('idle')
  const [partial, setPartial] = useState('')
  const ref = useRef<HTMLTextAreaElement>(null)
  useImperativeHandle(mentionRef, () => (name: string) => {
    setText((draft) => `@${name} ${draft}`)
    requestAnimationFrame(() => {
      const input = ref.current
      if (!input) return
      input.focus()
      input.setSelectionRange(input.value.length, input.value.length)
    })
  }, [setText])
  useImperativeHandle(promptRef, () => (prompt: string) => {
    setText(draft => draft.trim() ? draft + '\n' + prompt : prompt)
    ref.current?.focus()
  }, [setText])
  const [moreOpen, setMoreOpen] = useState(false)
  const moreRef = useRef<HTMLDivElement>(null)
  const closeMore = useCallback(() => setMoreOpen(false), [])
  useClickOutside(moreRef, moreOpen, closeMore)
  useEscape(moreOpen, closeMore)
  const fileInput = useRef<HTMLInputElement>(null)
  const closeQuota = useCallback(() => setQuotaOpen(false), [])
  const toggleQuota = useCallback(() => setQuotaOpen((prev) => !prev), [])

  // 工作台在设置关闭后重新读取模型。独立使用输入框时才自行获取。
  useEffect(() => {
    if (models !== undefined) return
    let alive = true
    ;(async () => {
      try {
        const view = await api.models()
        if (alive) setCatalog(view)
      } catch {
        // 接口不可用：模型切换不出现，输入台其余功能不受影响。
      }
    })()
    return () => {
      alive = false
    }
  }, [models])

  // Text lives in the existing in-memory draft source. Attachments/recording remain
  // local to this mounted session; a send receipt must not clear later edits/uploads.
  const deliver = useCallback(async (
    value: string,
    refs: AttachmentRef[],
    attachmentKeys: string[] = [],
    voice = false,
    steer = false,
  ) => {
    if (sendingRef.current || drafts?.snapshot(sessionId).pending) {
      if (voice) setText(previous => previous ? `${previous}\n${value}` : value)
      return
    }
    const submission = drafts?.beginSend(sessionId, {
      clearText: !voice,
      rejectedText: voice ? value : undefined,
    })
    if (drafts && !submission) return
    const version = localEditVersion.current
    sendingRef.current = true
    setLocalSending(true)
    setNotice('')
    let accepted = false
    let failure = ''
    try {
      accepted = (await (steer ? onSteer(value) : onSend(value, refs))) !== false
    } catch (err) {
      failure = err instanceof Error ? err.message : String(err)
    } finally {
      // The store can follow a home->session move, even if this composer unmounted.
      if (drafts && submission) drafts.finishSend(submission, accepted)
      else if (mounted.current) {
        if (accepted && !voice && localEditVersion.current === version) setText('')
        if (!accepted && voice) setText(previous => previous ? `${previous}\n${value}` : value)
      }
      if (mounted.current) {
        if (accepted) clearSent(attachmentKeys)
        if (!accepted) {
          setNotice(`发送未确认${failure ? `：${failure}` : ''}。草稿与附件已保留，请先核对会话记录，勿重复发送。`)
        }
        setLocalSending(false)
      }
      sendingRef.current = false
    }
  }, [drafts, sessionId, onSend, onSteer, setText, clearSent])

  // 点菜单外面收起模型下拉 / 智能体下拉。
  const closeModel = useCallback(() => setModelOpen(false), [])
  useClickOutside(modelRef, modelOpen, closeModel, { event: 'mousedown' })
  const closeAgent = useCallback(() => setAgentOpen(false), [])
  useClickOutside(agentRef, agentOpen, closeAgent, { event: 'mousedown' })
  const voiceRef = useRef<VoiceSession | null>(null)
  const voiceGen = useRef(0)
  const finalTimer = useRef<number | null>(null)
  // 识别回调可能晚于发起录音时的那次渲染：始终用最新的 props 决定「发送还是插话」。
  const liveRef = useRef({ streaming, deliver, sendPending, setText })
  useEffect(() => {
    liveRef.current = { streaming, deliver, sendPending, setText }
  }, [streaming, deliver, sendPending, setText])

  // 高度跟着内容长，但到上限就内部滚动，避免输入框把对话区顶没。
  useEffect(() => {
    const node = ref.current
    if (!node) return
    node.style.height = 'auto'
    node.style.height = `${Math.min(node.scrollHeight, 220)}px`
  }, [text])

  // —— `/` 技能与命令面板 ——
  // 只在整段文本以 `/` 开头且还没打空格时出现（与后端斜杠命令的识别口径一致）。
  const [skillList, setSkillList] = useState<PaletteItem[] | null>(null)
  const [paletteLoading, setPaletteLoading] = useState(false)
  const [paletteDismissed, setPaletteDismissed] = useState(false)
  const [paletteActive, setPaletteActive] = useState(0)
  const skillRequested = useRef(false)
  const slash = slashQuery(text)
  const paletteOpen = slash !== null && !paletteDismissed && !disabled
  const paletteItems = useMemo(
    () => filterPalette([...BUILTIN_COMMANDS, ...(skillList ?? [])], slash ?? ''),
    [slash, skillList],
  )
  const activeIndex = paletteItems.length ? Math.min(paletteActive, paletteItems.length - 1) : 0

  // 首次打开面板时懒取一次已安装技能；取不到也保留内置命令。
  useEffect(() => {
    if (!paletteOpen || skillRequested.current) return
    skillRequested.current = true
    setPaletteLoading(true)
    Promise.resolve()
      .then(() => api.skills())
      .then((list) => setSkillList(skillItems(Array.isArray(list) ? list : [])))
      .catch(() => {
        skillRequested.current = false
        setSkillList([])
      })
      .finally(() => setPaletteLoading(false))
  }, [paletteOpen])

  // 查询串变了就把高亮拉回第一条。
  useEffect(() => {
    setPaletteActive(0)
  }, [slash])

  const pickPaletteItem = useCallback((item: PaletteItem) => {
    stopAnnounce()
    setText(item.insert)
    setPaletteDismissed(true)
    setPaletteActive(0)
    // 保持焦点并把光标放到末尾，方便接着补参数
    requestAnimationFrame(() => {
      const node = ref.current
      if (!node) return
      node.focus()
      const end = item.insert.length
      node.setSelectionRange(end, end)
    })
  }, [setText])

  // 语音能力探测：只有后端明确 enabled 且 available 才露出语音按钮，否则不影响现有界面。
  useEffect(() => {
    let cancelled = false
    fetchVoiceStatus()
      .then((status) => {
        if (cancelled) return
        const ready = status.enabled && status.available
        setVoiceReady((prev) => (prev === ready ? prev : ready))
      })
      .catch(() => {
        if (cancelled) return
        setVoiceReady((prev) => (prev ? false : prev))
      })
    return () => {
      cancelled = true
    }
  }, [])

  // 卸载时释放麦克风与 WS；不在这里 setState。
  useEffect(() => {
    return () => {
      voiceGen.current += 1
      if (finalTimer.current !== null) {
        window.clearTimeout(finalTimer.current)
        finalTimer.current = null
      }
      const session = voiceRef.current
      voiceRef.current = null
      if (session) {
        try {
          session.capture.stop()
        } catch {
          // ignore
        }
        try {
          session.stream?.close()
        } catch {
          // ignore
        }
      }
    }
  }, [])

  const teardownVoice = () => {
    voiceGen.current += 1
    if (finalTimer.current !== null) {
      window.clearTimeout(finalTimer.current)
      finalTimer.current = null
    }
    const session = voiceRef.current
    voiceRef.current = null
    if (session) {
      try {
        session.capture.stop()
      } catch {
        // ignore
      }
      try {
        session.stream?.close()
      } catch {
        // ignore
      }
    }
  }

  const failVoice = (gen: number, err: unknown) => {
    if (voiceRef.current?.gen !== gen) return
    teardownVoice()
    setVoicePhase('idle')
    setPartial('')
    const message = err instanceof Error ? err.message : String(err)
    setNotice(message || '语音输入出错，请重试')
  }

  /** 收到 final：收尾并像回车一样把转写发出去（运行中等价于插话）。 */
  const completeVoice = (gen: number, raw: string) => {
    if (voiceRef.current?.gen !== gen) return
    const stats = voiceRef.current?.capture.stats()
    teardownVoice()
    setVoicePhase('idle')
    setPartial('')
    const value = raw.trim()
    if (!value) {
      // 空结果时带出可定位的采集统计：0 帧 = 没采到数据；峰值≈0 = 麦克风静音/选错设备。
      if (!stats || stats.frames === 0) {
        setNotice('没听清：麦克风没有采到任何音频，请检查系统输入设备是否静音或被占用')
      } else if (stats.peak < 0.01) {
        setNotice(
          `没听清：收到 ${stats.frames} 帧但音量几乎为 0（麦克风静音或输入设备选错），请检查系统录音设备`,
        )
      } else {
        setNotice(`没听清，请再说一次（已采集 ${stats.frames} 帧，峰值 ${stats.peak.toFixed(3)}）`)
      }
      return
    }
    setNotice('')
    const live = liveRef.current
    if (live.sendPending) {
      live.setText(previous => previous ? `${previous}\n${value}` : value)
    } else if (live.streaming) {
      if (!group) void live.deliver(value, [], [], true, true)
    } else void live.deliver(value, [], [], true)
  }

  const startVoice = async () => {
    if (!voiceReady || disabled || sendPending || voicePhase !== 'idle' || voiceRef.current) return
    stopAnnounce()
    setNotice('')
    setPartial('')
    setVoicePhase('recording')
    voiceGen.current += 1
    const gen = voiceGen.current
    const capture = createMicCapture()
    const session: VoiceSession = { gen, capture, stream: null, ready: false }
    voiceRef.current = session
    try {
      const stream = new VoiceStream({
        onPartial: (text) => {
          if (voiceRef.current?.gen === gen) setPartial(text)
        },
        onFinal: (text) => completeVoice(gen, text),
        onError: (err) => failVoice(gen, err),
      })
      session.stream = stream
      await stream.open()
      if (voiceRef.current?.gen !== gen) {
        stream.close()
        return
      }
      await capture.start((pcm) => {
        if (voiceRef.current?.gen !== gen) return
        try {
          stream.sendPcm(pcm)
        } catch (err) {
          failVoice(gen, err)
        }
      })
      if (voiceRef.current?.gen !== gen) {
        capture.stop()
        stream.close()
        return
      }
      session.ready = true
    } catch (err) {
      failVoice(gen, err)
    }
  }

  const finishVoice = () => {
    const session = voiceRef.current
    if (!session || voicePhase !== 'recording') return
    if (!session.ready) {
      // 还在连 WS / 等麦克风授权：这次点击视为取消。
      teardownVoice()
      setVoicePhase('idle')
      setPartial('')
      return
    }
    try {
      session.capture.stop()
      session.stream?.commit()
    } catch (err) {
      failVoice(session.gen, err)
      return
    }
    setVoicePhase('finishing')
    if (finalTimer.current !== null) window.clearTimeout(finalTimer.current)
    const gen = session.gen
    finalTimer.current = window.setTimeout(() => {
      finalTimer.current = null
      failVoice(gen, new Error('识别超时，请再说一次'))
    }, 10000)
  }

  const handleStop = () => {
    stopAnnounce()
    onStop()
  }

  // 当前会话生效的模型：会话有绑定用绑定的，没有跟随默认模型。
  const modelOptions = catalog?.models ?? []
  const defaultModel = modelOptions.find((item) => item.is_default) ?? null
  const boundModel = modelId ? (modelOptions.find((item) => item.id === modelId) ?? null) : null
  const effectiveModel = boundModel ?? defaultModel
  const showModelPicker =
    catalog !== null && modelOptions.length > 0 && typeof onModelChange === 'function'

  // 智能体选择器：外部智能体（如 Claude Code / Codex）由该 CLI 自己管理凭据与权限，
  // 选中后隐藏模型、权限等只对内置阿墨生效的控件。
  const agentOptions = agents ?? []
  const showAgentPicker =
    typeof onAgentChange === 'function' && (agentOptions.length > 0 || Boolean(agentId))
  const activeAgent = agentId ? (agentOptions.find((item) => item.id === agentId) ?? null) : null
  const agentLabel = agentId ? (activeAgent?.name ?? agentId) : '阿墨'
  const external = Boolean(agentId)

  async function chooseAgent(nextId: string | null) {
    if (agentBusy) return
    if (nextId === (agentId ?? null)) {
      setAgentOpen(false)
      return
    }
    if (!onAgentChange) return
    setAgentBusy(true)
    setNotice('')
    try {
      await onAgentChange(nextId)
      setAgentOpen(false)
      const label = nextId
        ? (agentOptions.find((item) => item.id === nextId)?.name ?? nextId)
        : '阿墨'
      setNotice(`已切换到 ${label}，下一轮生效`)
    } catch (err) {
      setNotice(err instanceof Error ? err.message : String(err))
    } finally {
      setAgentBusy(false)
    }
  }

  async function chooseModel(nextId: string | null) {
    if (modelBusy) return
    // 点已选中的那项只是收起菜单，不发请求。
    if (nextId === (boundModel?.id ?? null)) {
      setModelOpen(false)
      return
    }
    if (!onModelChange) return
    setModelBusy(true)
    setNotice('')
    try {
      await onModelChange(nextId)
      setModelOpen(false)
      setNotice('已切换模型，下一轮对话生效')
    } catch (err) {
      setNotice(err instanceof Error ? err.message : String(err))
    } finally {
      setModelBusy(false)
    }
  }

  const submit = () => {
    const value = text.trim()
    if (attachments.some(item => item.status === 'error')) {
      setNotice('部分附件上传失败，请移除失败项后重新上传或仅发送文字。')
      return
    }
    if (readyRefs.length && (external || group || streaming)) {
      setNotice(streaming ? '插话不支持附件，请等待本轮结束或移除附件。' : '当前会话不支持传递附件，请移除附件后再发送。')
      return
    }
    if ((!value && !readyRefs.length) || disabled || uploading || sendPending || sendingRef.current) return
    stopAnnounce()
    if (streaming) {
      // 外部智能体与群聊运行中不支持插话：等本轮结束或先点停止/暂停。
      if (external || group) return
      void deliver(value || '（附件）', [], [], false, true)
      return
    }
    void deliver(value || '请分析我上传的附件', readyRefs, readyKeys)
  }

  const sendActions = (
    <>
      {voiceReady && (
        <button
          type="button"
          className={`composer__voice-btn${voicePhase !== 'idle' ? ' is-active' : ''}`}
          onClick={() => {
            if (voicePhase === 'idle') void startVoice()
            else if (voicePhase === 'recording') finishVoice()
          }}
          disabled={disabled || sendPending || voicePhase === 'finishing'}
          aria-label={
            voicePhase === 'recording'
              ? '结束语音输入'
              : voicePhase === 'finishing'
                ? '正在识别语音'
                : '语音输入'
          }
          aria-pressed={voicePhase === 'recording'}
          title={
            voicePhase === 'recording'
              ? '正在听… 再点一次结束并发送'
              : voicePhase === 'finishing'
                ? '正在识别语音…'
                : '语音输入：点一下开始说话，再点一下结束'
          }
        >
          {voicePhase === 'recording' ? (
            <>
              <span className="composer__voice-dot is-live" aria-hidden="true" />
              <span>正在听…</span>
            </>
          ) : (
            <Icon name="mic" size={16} />
          )}
        </button>
      )}
      {voicePhase !== 'idle' ? (
        <div className="composer__running">
          {streaming && text.trim() && !external && !group ? (
            <button
              className="composer__steer"
              onClick={submit}
              type="button"
              disabled={sendPending}
              aria-label="发送插话"
              title="插话：下一个 step 边界进入上下文"
            >
              <Icon name="arrowUp" size={14} />
              插话
            </button>
          ) : null}
          <button
            className="composer__voice-done"
            onClick={finishVoice}
            disabled={voicePhase === 'finishing'}
            type="button"
            aria-label={voicePhase === 'finishing' ? '正在识别语音' : '完成语音输入'}
            title={voicePhase === 'finishing' ? '正在识别语音…' : '结束录音，识别后作为消息发送'}
          >
            {voicePhase === 'finishing' ? '识别中…' : '完成'}
          </button>
          {streaming && (
            <button
              className="composer__stop"
              onClick={handleStop}
              type="button"
              aria-label="停止生成"
            >
              <Icon name="stop" size={13} />
              停止
            </button>
          )}
        </div>
      ) : streaming ? (
        <div className="composer__running">
          {text.trim() && !external && !group ? (
            <button
              className="composer__steer"
              onClick={submit}
              type="button"
              disabled={sendPending}
              aria-label="发送插话"
              title="插话：下一个 step 边界进入上下文"
            >
              <Icon name="arrowUp" size={14} />
              插话
            </button>
          ) : null}
          <button className="composer__stop" onClick={handleStop} type="button" aria-label="停止生成">
            <Icon name="stop" size={13} />
            停止
          </button>
        </div>
      ) : (
        <button
          className="composer__send"
          onClick={submit}
          disabled={(!text.trim() && !readyRefs.length) || disabled || uploading || sendPending}
          type="button"
          aria-label="发送"
          title="发送（Enter）"
        >
          <Icon name="arrowUp" size={18} />
        </button>
      )}
    </>
  )

  return (
    <div className={`composer${permission === 'allow' ? ' composer--loose' : ''}`}>
      <div className="composer__inner">
        {paletteOpen && (
          <SlashPalette
            items={paletteItems}
            active={activeIndex}
            loading={paletteLoading}
            onPick={pickPaletteItem}
            onHover={setPaletteActive}
          />
        )}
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
          {voicePhase !== 'idle' && (
            <div className="composer__voice-preview" role="status" aria-live="polite">
              <span
                className={`composer__voice-dot${voicePhase === 'recording' ? ' is-live' : ''}`}
                aria-hidden="true"
              />
              <span className="composer__voice-state">
                {voicePhase === 'finishing' ? '识别中…' : '正在听…'}
              </span>
              <span className="composer__voice-text">
                {partial ||
                  (voicePhase === 'finishing' ? '' : '请说话，说完点「完成」')}
              </span>
            </div>
          )}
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
                  {a.status === 'error' && <span role="alert" className="composer__chip-state">失败：{a.error}</span>}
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
                : group && streaming
                  ? '群聊回复中：本轮结束后再发下一条，或点停止/全体暂停'
                  : group
                    ? groupRouting === 'host'
                      ? '给群聊主持人发消息'
                      : groupRouting === 'parallel'
                        ? '给全体成员发消息'
                        : '给协作组发消息，@ 点名成员，/ 选择指令'
                    : external && streaming
                      ? `${agentLabel} 运行中：本轮结束后再发下一条，或点停止`
                      : external
                        ? `给 ${agentLabel} 发消息（Enter 发送；凭据与权限由它自己管理）`
                        : streaming
                          ? '运行中：可以在这里追加指令，会在下一步生效（Enter 发送）'
                          : home ? '交给我一个任务，或输入 / 选择技能'
                          : '输入消息，/ 调用技能与命令，或拖入文件'
            }
            disabled={disabled}
            aria-expanded={paletteOpen}
            aria-controls={paletteOpen ? 'composer-palette' : undefined}
            aria-autocomplete="list"
            aria-activedescendant={
              paletteOpen && paletteItems.length
                ? `composer-palette-opt-${activeIndex}`
                : undefined
            }
            onChange={(event) => {
              setText(event.target.value)
              setPaletteDismissed(false)
            }}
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
              if (paletteOpen && !event.nativeEvent.isComposing) {
                if (event.key === 'ArrowDown') {
                  event.preventDefault()
                  if (paletteItems.length) {
                    setPaletteActive((activeIndex + 1) % paletteItems.length)
                  }
                  return
                }
                if (event.key === 'ArrowUp') {
                  event.preventDefault()
                  if (paletteItems.length) {
                    setPaletteActive((activeIndex - 1 + paletteItems.length) % paletteItems.length)
                  }
                  return
                }
                if (event.key === 'Escape') {
                  event.preventDefault()
                  setPaletteDismissed(true)
                  return
                }
                if (
                  (event.key === 'Enter' || event.key === 'Tab') &&
                  !event.shiftKey &&
                  paletteItems.length
                ) {
                  // 面板开着时 Enter 只把选中项填进输入框，不直接发送
                  event.preventDefault()
                  pickPaletteItem(paletteItems[activeIndex])
                  return
                }
              }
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
          {!workbench && sendActions}
        </div>
        {notice && <div className="composer__notice">{notice}</div>}
        <div className="composer__footer">
          {workbench ? (
            <>
              <div className="slim-more" ref={moreRef}>
                <button type="button" className="icon-btn" title="附件、文件与终端" aria-label="更多操作"
                  aria-expanded={moreOpen} onClick={() => setMoreOpen(!moreOpen)}>
                  <Icon name="plus" size={18}/>
                </button>
                {moreOpen && (
                  <div className="slim-menu" onClick={closeMore}>
                    <button type="button" onClick={() => fileInput.current?.click()} disabled={!sessionId}>
                      <Icon name="paperclip" size={15}/>{sessionId ? '上传附件' : '创建任务后可上传附件'}
                    </button>
                    <button type="button" onClick={() => onBrowse?.()}><Icon name="folder" size={15}/>查看工作区文件</button>
                    <button type="button" onClick={onTerminal}><Icon name="terminal" size={15}/>{terminalOpen ? '收起终端' : '打开终端'}</button>
                  </div>
                )}
              </div>
              <button className="slim-project" type="button" disabled={streaming} onClick={onProject}
                title={project ? '工作区：' + project : '选择工作区'} aria-label={project ?? '选择工作区'}>
                <Icon name="folderOpen" size={15}/><span>{project ?? '个人空间'}</span><Icon name="chevronDown" size={12}/>
              </button>
              {home && !sessionId && <button className="icon-btn slim-collab" type="button" aria-label="智能体协作"
                title="新建多智能体群聊" onClick={onCollaborate}><Icon name="users" size={16}/></button>}
            </>
          ) : (
            <button
            type="button"
            className="composer__attach"
            onClick={() => fileInput.current?.click()}
            disabled={!sessionId}
            aria-label="附件"
            title="上传附件（TXT/MD/PDF/Word/Excel/CSV/JSON/源码/图片），也可 Ctrl+V 粘贴或拖入"
          >
            <Icon name="paperclip" size={13} />
            <span>附件</span>
          </button>
          )}
          {group && onToggleGroup && (
            <button
              type="button"
              className="composer__group"
              onClick={onToggleGroup}
              aria-expanded={groupExpanded}
              aria-controls="group-controls"
              title="成员、路由与写任务"
            >
              <Icon name="users" size={15} />协作组<Icon name="chevronDown" size={12} />
              <span className="composer__group-mode">
                {groupRouting === 'parallel' && groupSize
                  ? '并行发给 ' + groupSize + ' 人 · 用量分别累计'
                  : '默认只读'}
              </span>
            </button>
          )}
          {showAgentPicker && (
            <div className="composer__model composer__agent" ref={agentRef}>
              <button
                type="button"
                className={`composer__model-btn${agentOpen ? ' is-on' : ''}`}
                aria-haspopup="listbox"
                aria-expanded={agentOpen}
                disabled={agentBusy || streaming}
                onClick={() => setAgentOpen((prev) => !prev)}
                title="切换当前会话由谁回答（下一轮生效）"
              >
                <Icon name={external ? 'zap' : 'sparkles'} size={12} />
                <span className="composer__model-name">{agentLabel}</span>
                {external && <span className="composer__model-tag">外部</span>}
                <Icon name="chevronDown" size={12} />
              </button>
              {agentOpen && (
                <div className="modelmenu" role="listbox" aria-label="选择当前会话使用的智能体">
                  <div className="modelmenu__head">
                    <span>本会话由谁回答</span>
                    <span className="faint small">切换后下一轮生效</span>
                  </div>
                  <button
                    type="button"
                    role="option"
                    aria-selected={!agentId}
                    className={`modelmenu__item${!agentId ? ' is-on' : ''}`}
                    onClick={() => void chooseAgent(null)}
                  >
                    <span className="modelmenu__text">
                      <b>阿墨（内置）</b>
                      <span className="small faint">使用本应用的模型与工具权限</span>
                    </span>
                    {!agentId && <Icon name="check" size={14} />}
                  </button>
                  {agentOptions.map((agent) => (
                    <button
                      key={agent.id}
                      type="button"
                      role="option"
                      aria-selected={agentId === agent.id}
                      className={`modelmenu__item${agentId === agent.id ? ' is-on' : ''}`}
                      onClick={() => void chooseAgent(agent.id)}
                    >
                      <span className="modelmenu__text">
                        <b>{agent.name}</b>
                        <span className="small faint">
                          {agent.vendor}
                          {agent.version ? ` · ${agent.version}` : ''} · 凭据与权限由它自己管理
                        </span>
                      </span>
                      {agentId === agent.id && <Icon name="check" size={14} />}
                    </button>
                  ))}
                </div>
              )}
            </div>
          )}
          {!external && !group && (
            <PermissionPicker compact={workbench} value={permission} onChange={onPermissionChange} />
          )}
          {onConfigureModel && !showModelPicker && !external && !group && (
            <button type="button" className="composer__model-btn slim-configure" onClick={onConfigureModel}
              aria-label="配置模型" title="前往模型设置">
              <Icon name="zap" size={13} /><span>配置模型</span>
            </button>
          )}
          {showModelPicker && !external && (
            <div className="composer__model" ref={modelRef}>
              <button
                type="button"
                className={`composer__model-btn${modelOpen ? ' is-on' : ''}`}
                aria-haspopup="listbox"
                aria-expanded={modelOpen}
                disabled={modelBusy}
                onClick={() => setModelOpen((prev) => !prev)}
                title={group ? '只切换阿墨的模型，外部成员沿用各自配置' : '切换当前会话使用的模型（下一轮生效）'}
              >
                <Icon name="zap" size={12} />
                <span className="composer__model-name">
                  {group && '阿墨 · '}{effectiveModel?.name ?? '默认模型'}
                </span>
                {!boundModel && <span className="composer__model-tag">默认</span>}
                <Icon name="chevronDown" size={12} />
              </button>
              {modelOpen && (
                <div className="modelmenu" role="listbox" aria-label="选择当前会话使用的模型">
                  <div className="modelmenu__head">
                    <span>{group ? '仅切换阿墨的模型' : '本会话使用的模型'}</span>
                    <span className="faint small">切换后下一轮生效</span>
                  </div>
                  <button
                    type="button"
                    role="option"
                    aria-selected={!boundModel}
                    className={`modelmenu__item${!boundModel ? ' is-on' : ''}`}
                    onClick={() => void chooseModel(null)}
                  >
                    <span className="modelmenu__text">
                      <b>跟随默认模型</b>
                      <span className="small faint">
                        {defaultModel ? `${defaultModel.name} · ${defaultModel.model}` : '未设置默认模型'}
                      </span>
                    </span>
                    {!boundModel && <Icon name="check" size={14} />}
                  </button>
                  {modelOptions.map((item) => (
                    <button
                      key={item.id}
                      type="button"
                      role="option"
                      aria-selected={boundModel?.id === item.id}
                      className={`modelmenu__item${boundModel?.id === item.id ? ' is-on' : ''}`}
                      onClick={() => void chooseModel(item.id)}
                    >
                      <span className="modelmenu__text">
                        <b>{item.name}</b>
                        <span className="small faint">
                          {item.provider} · {item.model}
                        </span>
                      </span>
                      {boundModel?.id === item.id && <Icon name="check" size={14} />}
                    </button>
                  ))}
                </div>
              )}
            </div>
          )}
          <button
            type="button"
            aria-label="阿墨账本"
            className={`composer__quota${home ? ' quota-home' : ''}${workbench && !home && !avatarEnabled ? ' composer__sprout' : ''}${quotaOpen ? ' is-on' : ''}`}
            onClick={toggleQuota}
            aria-expanded={quotaOpen}
            title="阿墨的账本：看看当前模型的额度与用量（双击阿墨也行）"
          >
            {workbench && !home && !avatarEnabled ? (
              <Robot mood={fishMood === 'idle' && text.length ? 'typing' : fishMood} paused={quotaOpen} className="quota-robot" />
            ) : (
              <>
                <Icon name="sparkles" size={12} />
                <span className="composer__quota-text">阿墨账本</span>
              </>
            )}
          </button>
          <span className="composer__meta">
            {external && (
              <span className="composer__agent-hint faint small">
                凭据与权限由 {agentLabel} 自己管理
              </span>
            )}
            {group && !onToggleGroup && (
              <span className="composer__agent-hint faint small">
                群聊默认只读；需要改文件先在群聊面板领取写任务
              </span>
            )}
            <span className="composer__kbd">
              <kbd>Enter</kbd> {streaming && !external && !group ? '插话' : '发送'} · <kbd>Shift</kbd> +{' '}
              <kbd>Enter</kbd> 换行
            </span>
            {text.length > 0 && <span className="composer__count">{text.length} 字</span>}
          </span>
          {workbench && sendActions}
        </div>
      </div>
    </div>
  )
}
