/**
 * 电脑端语音交互的传输层：状态探测 / 流式识别 WebSocket / TTS 拉取 / 麦克风采集。
 *
 * 只负责把后端契约（`/voice/status`、`/voice/stream`、`/voice/tts`）包成
 * Promise 与回调；所有失败都抛带中文可读 message 的 Error，交给调用方展示，
 * 不静默吞掉。
 */

import { VOICE_SAMPLE_RATE, float32ToPcm16k } from './pcm'

export interface VoiceStatus {
  enabled: boolean
  available: boolean
  reason: string
  asr: string | null
  tts: string | null
  sample_rate: number
  tts_sample_rate: number | null
  speakers: number | null
  missing: string[]
}

type ServerMessage =
  | { type: 'ready'; sample_rate?: number }
  | { type: 'partial'; text?: string }
  | { type: 'final'; text?: string }
  | { type: 'error'; code?: string; message?: string }

/** 从非 2xx 响应里抽出给人看的一句话（兼容 `{"detail": "..."}` 与 `{"detail": {code, message}}`）。 */
async function errorFromResponse(response: Response): Promise<string> {
  let code = ''
  let message = ''
  try {
    const text = typeof response.text === 'function' ? await response.text() : ''
    if (text) {
      try {
        const parsed = JSON.parse(text) as { detail?: unknown; code?: unknown; message?: unknown }
        if (typeof parsed.detail === 'string') {
          message = parsed.detail
        } else if (parsed.detail && typeof parsed.detail === 'object') {
          const detail = parsed.detail as { code?: unknown; message?: unknown }
          if (typeof detail.code === 'string') code = detail.code
          if (typeof detail.message === 'string') message = detail.message
        }
        if (!code && typeof parsed.code === 'string') code = parsed.code
        if (!message && typeof parsed.message === 'string') message = parsed.message
      } catch {
        message = text
      }
    }
  } catch {
    // 读不出响应体就按状态码兜底。
  }
  if (message) return message
  if (response.status === 503 || code === 'VOICE_UNAVAILABLE') {
    return '语音服务不可用：语音引擎尚未就绪'
  }
  if (response.status === 400) return '语音请求无效：文本为空或过长'
  return `语音请求失败（HTTP ${response.status}）`
}

function streamErrorMessage(code: string, message: string): string {
  const base =
    code === 'UNAVAILABLE'
      ? '语音服务不可用'
      : code === 'ENGINE'
        ? '语音引擎出错'
        : code === 'BAD_AUDIO'
          ? '音频数据无法识别'
          : '语音识别出错'
  if (!message) return base
  if (message.includes(base)) return message
  return `${base}：${message}`
}

/** `GET /voice/status`（同源、沿用现有 api client 的 cookie 鉴权方式）。 */
export async function fetchVoiceStatus(): Promise<VoiceStatus> {
  let response: Response
  try {
    response = await fetch('/voice/status', { headers: { Accept: 'application/json' } })
  } catch {
    throw new Error('连不上语音服务：后端可能已退出，请稍后重试')
  }
  if (!response.ok) throw new Error(await errorFromResponse(response))
  let data: Partial<VoiceStatus>
  try {
    data = (await response.json()) as Partial<VoiceStatus>
  } catch {
    throw new Error('语音服务状态返回格式异常')
  }
  return {
    enabled: Boolean(data.enabled),
    available: Boolean(data.available),
    reason: typeof data.reason === 'string' ? data.reason : '',
    asr: typeof data.asr === 'string' ? data.asr : null,
    tts: typeof data.tts === 'string' ? data.tts : null,
    sample_rate: typeof data.sample_rate === 'number' ? data.sample_rate : VOICE_SAMPLE_RATE,
    tts_sample_rate: typeof data.tts_sample_rate === 'number' ? data.tts_sample_rate : null,
    speakers: typeof data.speakers === 'number' ? data.speakers : null,
    missing: Array.isArray(data.missing) ? data.missing.map((item) => String(item)) : [],
  }
}

export interface VoiceStreamHandlers {
  onPartial?: (text: string) => void
  onFinal?: (text: string) => void
  onError?: (error: Error) => void
}

const READY_TIMEOUT_MS = 8000

/**
 * `WS /voice/stream` 的封装。
 *
 * `open()` 等到服务端发来 `{"type":"ready"}` 才算就绪；之后用 `sendPcm`
 * 持续发 16k PCM 分片，`commit()` 结束当前句并等 `final` 回调。
 */
export class VoiceStream {
  private readonly handlers: VoiceStreamHandlers
  private ws: WebSocket | null = null
  private ready = false
  private closed = false
  private failPending: ((error: Error) => void) | null = null
  private notifiedError = false

  constructor(handlers: VoiceStreamHandlers = {}) {
    this.handlers = handlers
  }

  open(): Promise<void> {
    if (typeof WebSocket === 'undefined') {
      return Promise.reject(new Error('当前环境不支持 WebSocket，无法使用语音输入'))
    }
    if (this.ws) return Promise.reject(new Error('语音连接已创建，请勿重复打开'))
    if (this.closed) return Promise.reject(new Error('语音连接已关闭'))

    return new Promise<void>((resolve, reject) => {
      let settled = false
      let timer = 0
      const settle = (action: () => void) => {
        if (settled) return
        settled = true
        window.clearTimeout(timer)
        this.failPending = null
        action()
      }
      timer = window.setTimeout(() => {
        settle(() => reject(new Error('语音服务响应超时，请稍后重试')))
        this.close()
      }, READY_TIMEOUT_MS)
      this.failPending = (error: Error) => settle(() => reject(error))

      const scheme = window.location.protocol === 'https:' ? 'wss:' : 'ws:'
      const url = `${scheme}//${window.location.host}/voice/stream`
      let socket: WebSocket
      try {
        socket = new WebSocket(url)
      } catch {
        settle(() => reject(new Error('无法连接语音服务')))
        return
      }
      this.ws = socket
      socket.binaryType = 'arraybuffer'

      socket.onmessage = (event: MessageEvent) => {
        if (this.closed) return
        if (typeof event.data !== 'string') return
        let message: ServerMessage
        try {
          message = JSON.parse(event.data) as ServerMessage
        } catch {
          return
        }
        if (!message || typeof message !== 'object') return
        switch (message.type) {
          case 'ready':
            this.ready = true
            settle(() => resolve())
            break
          case 'partial':
            if (typeof message.text === 'string') this.handlers.onPartial?.(message.text)
            break
          case 'final':
            this.handlers.onFinal?.(typeof message.text === 'string' ? message.text : '')
            break
          case 'error': {
            const error = new Error(
              streamErrorMessage(message.code ?? '', message.message ?? ''),
            )
            if (!settled) {
              settle(() => reject(error))
            } else if (!this.closed) {
              this.notifiedError = true
              this.handlers.onError?.(error)
            }
            break
          }
          default:
            break
        }
      }

      socket.onerror = () => {
        if (this.closed) return
        const error = new Error('语音连接异常：无法连接语音服务，请确认后端已启动')
        if (!settled) {
          settle(() => reject(error))
        } else if (!this.notifiedError) {
          this.notifiedError = true
          this.handlers.onError?.(error)
        }
      }

      socket.onclose = () => {
        this.ready = false
        if (this.closed) return
        const error = new Error('语音连接已断开，请重试')
        if (!settled) {
          settle(() => reject(error))
        } else if (!this.notifiedError) {
          this.notifiedError = true
          this.handlers.onError?.(error)
        }
      }
    })
  }

  /** 发送一段 16kHz 单声道 s16le 分片（binary 帧）。 */
  sendPcm(chunk: Int16Array | ArrayBuffer): void {
    const socket = this.ws
    if (!socket || socket.readyState !== WebSocket.OPEN || !this.ready) {
      throw new Error('语音连接尚未就绪，请稍后重试')
    }
    let payload: ArrayBuffer
    if (chunk instanceof Int16Array) {
      // 拷贝一段独立的 ArrayBuffer，确保按小端 s16le 发出且不与调用方复用缓冲。
      const copy = new Int16Array(chunk.length)
      copy.set(chunk)
      payload = copy.buffer
    } else {
      payload = chunk
    }
    socket.send(payload)
  }

  /** 结束当前句：通知服务端出 final。 */
  commit(): void {
    const socket = this.ws
    if (!socket || socket.readyState !== WebSocket.OPEN || !this.ready) {
      throw new Error('语音连接已断开，无法完成识别')
    }
    socket.send(JSON.stringify({ type: 'commit' }))
  }

  /** 主动关闭：之后不再触发任何回调。 */
  close(): void {
    if (this.closed) return
    this.closed = true
    this.ready = false
    const pending = this.failPending
    this.failPending = null
    pending?.(new Error('语音连接已关闭'))
    const socket = this.ws
    this.ws = null
    if (socket) {
      socket.onmessage = null
      socket.onerror = null
      socket.onclose = null
      try {
        socket.close(1000)
      } catch {
        // 已断开/正在连接中关闭失败可忽略。
      }
    }
  }
}

/** `POST /voice/tts`：取回 wav 二进制。503/400 抛可读错误。 */
export async function fetchVoiceWav(text: string): Promise<Blob> {
  const content = text.trim()
  if (!content) throw new Error('播报文本为空')
  let response: Response
  try {
    response = await fetch('/voice/tts', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ text: content }),
    })
  } catch {
    throw new Error('连不上语音服务：无法获取语音播报')
  }
  if (!response.ok) throw new Error(await errorFromResponse(response))
  const contentType = response.headers?.get?.('content-type') ?? ''
  if (contentType.includes('application/json')) {
    throw new Error(await errorFromResponse(response))
  }
  let blob: Blob
  try {
    blob = await response.blob()
  } catch {
    throw new Error('语音播报音频读取失败')
  }
  if (!blob || blob.size === 0) throw new Error('语音播报返回了空音频')
  return blob
}

function describeMicError(error: unknown): string {
  const name = (error as { name?: string } | null)?.name ?? ''
  const raw = error instanceof Error ? error.message : String(error ?? '')
  switch (name) {
    case 'NotAllowedError':
    case 'PermissionDeniedError':
    case 'SecurityError':
      return '麦克风权限被拒绝：请在浏览器地址栏允许本页面使用麦克风后再试'
    case 'NotFoundError':
    case 'DevicesNotFoundError':
      return '没有找到可用的麦克风设备'
    case 'NotReadableError':
    case 'TrackStartError':
      return '麦克风被其他程序占用，暂时无法读取'
    case 'OverconstrainedError':
      return '当前麦克风不支持所需的录音参数'
    default:
      return raw ? `无法打开麦克风：${raw}` : '无法打开麦克风'
  }
}

export interface MicCaptureStats {
  /** 已采集并送给回调的分片数。 */
  frames: number
  /** 已送出的 16k Int16 采样点数（bytes = samples * 2）。 */
  samples: number
  /** 采集期间见过的最大原始振幅（0~1+）；接近 0 说明麦克风没在出声或静音。 */
  peak: number
  /** AudioContext 实际采样率。 */
  rate: number
}

export interface MicCapture {
  /** 申请麦克风并开始采集；每 ~100ms 通过 `onChunk` 吐出一段 16k Int16 PCM。 */
  start(onChunk: (pcm: Int16Array) => void): Promise<void>
  /** 释放麦克风轨道与 AudioContext；可重复调用。 */
  stop(): void
  /** 采集统计快照（stop 之后仍可读，用于「没听清」时给出可定位的提示）。 */
  stats(): MicCaptureStats
}

const MIC_CONSTRAINTS: MediaStreamConstraints = {
  audio: {
    channelCount: 1,
    echoCancellation: true,
    noiseSuppression: true,
    autoGainControl: true,
  },
}

interface CaptureState {
  stream: MediaStream | null
  context: AudioContext | null
  source: MediaStreamAudioSourceNode | null
  processor: ScriptProcessorNode | null
  gain: GainNode | null
  stopped: boolean
  frames: number
  samples: number
  peak: number
  rate: number
}

/**
 * 麦克风采集器：getUserMedia → AudioContext（优先 16k，不支持则用实际采样率
 * 并在回调里降采样）→ ScriptProcessorNode → 每块转成 16k Int16 分片。
 *
 * 用 ScriptProcessorNode 而不是 AudioWorklet：无需额外模块打包，桌面端 Edge
 * 与开发态 Vite 都能直接跑。
 */
export function createMicCapture(): MicCapture {
  const state: CaptureState = {
    stream: null,
    context: null,
    source: null,
    processor: null,
    gain: null,
    stopped: false,
    frames: 0,
    samples: 0,
    peak: 0,
    rate: VOICE_SAMPLE_RATE,
  }

  const release = () => {
    state.stopped = true
    const { processor, source, gain, context, stream } = state
    if (processor) {
      processor.onaudioprocess = null
      try {
        processor.disconnect()
      } catch {
        // ignore
      }
    }
    try {
      source?.disconnect()
    } catch {
      // ignore
    }
    try {
      gain?.disconnect()
    } catch {
      // ignore
    }
    try {
      stream?.getTracks().forEach((track) => track.stop())
    } catch {
      // ignore
    }
    if (context && context.state !== 'closed') {
      void context.close().catch(() => undefined)
    }
    state.processor = null
    state.source = null
    state.gain = null
    state.context = null
    state.stream = null
  }

  return {
    async start(onChunk: (pcm: Int16Array) => void): Promise<void> {
      if (state.stopped) throw new Error('麦克风采集已停止')
      const media = navigator.mediaDevices
      if (!media || typeof media.getUserMedia !== 'function') {
        throw new Error('当前环境不支持麦克风录音：需要桌面端或 localhost 安全上下文')
      }
      let stream: MediaStream
      try {
        stream = await media.getUserMedia(MIC_CONSTRAINTS)
      } catch (error) {
        throw new Error(describeMicError(error))
      }
      if (state.stopped) {
        try {
          stream.getTracks().forEach((track) => track.stop())
        } catch {
          // ignore
        }
        throw new Error('麦克风采集已停止')
      }
      state.stream = stream

      const Ctor: typeof AudioContext | undefined =
        window.AudioContext ??
        (window as unknown as { webkitAudioContext?: typeof AudioContext }).webkitAudioContext
      if (!Ctor) {
        release()
        throw new Error('当前环境不支持 Web Audio，无法采集麦克风')
      }
      let context: AudioContext
      try {
        context = new Ctor({ sampleRate: VOICE_SAMPLE_RATE })
      } catch {
        try {
          context = new Ctor()
        } catch {
          release()
          throw new Error('无法初始化音频采集（Web Audio 不可用）')
        }
      }
      state.context = context
      if (context.state === 'suspended') {
        try {
          await context.resume()
        } catch {
          // 浏览器未放行时保持原状，下面统一检查状态并给出明确提示。
        }
      }
      if (context.state !== 'running') {
        const detail = `AudioContext.state=${context.state}`
        release()
        throw new Error(
          `音频采集没有启动（${detail}）：浏览器未放行音频。请再点一次语音按钮重试`,
        )
      }
      if (state.stopped) {
        release()
        throw new Error('麦克风采集已停止')
      }

      try {
        const source = context.createMediaStreamSource(stream)
        state.source = source
        // 约 85~128ms 一块：16k 用 2048，32k 以上用 4096。
        const bufferSize = context.sampleRate >= 32000 ? 4096 : 2048
        const processor = context.createScriptProcessor(bufferSize, 1, 1)
        state.processor = processor
        const gain = context.createGain()
        gain.gain.value = 0
        state.gain = gain
        const inputRate = context.sampleRate || VOICE_SAMPLE_RATE
        state.rate = inputRate
        processor.onaudioprocess = (event: AudioProcessingEvent) => {
          if (state.stopped) return
          const channel = event.inputBuffer.getChannelData(0)
          // inputBuffer 会被复用，先拷一份再降采样。
          const frame = new Float32Array(channel.length)
          frame.set(channel)
          let peak = state.peak
          for (let i = 0; i < frame.length; i += 1) {
            const amp = Math.abs(frame[i])
            if (amp > peak) peak = amp
          }
          state.peak = peak
          const pcm = float32ToPcm16k(frame, inputRate)
          if (pcm.length > 0) {
            state.frames += 1
            state.samples += pcm.length
            onChunk(pcm)
          }
        }
        source.connect(processor)
        // ScriptProcessor 需要连到 destination 才会被驱动；中间串一个 0 增益节点避免回声。
        processor.connect(gain)
        gain.connect(context.destination)
      } catch (error) {
        release()
        const detail = error instanceof Error ? error.message : String(error)
        throw new Error(`无法启动麦克风采集：${detail}`)
      }
    },
    stop() {
      release()
    },
    stats(): MicCaptureStats {
      return {
        frames: state.frames,
        samples: state.samples,
        peak: state.peak,
        rate: state.rate,
      }
    },
  }
}
