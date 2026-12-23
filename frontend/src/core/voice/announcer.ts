/**
 * 助手回答的自动语音播报（TTS）：
 * - 受本地开关 `ua.voice.autoplay`（默认开）与后端 `/voice/status` 双重门控；
 * - 按消息 key / 文本去重，同一段回答不会重复播报；
 * - 长文本按句末标点/换行切成 ≤ 900 字的片段，逐段合成并播放（上一段播完再请求下一段）；
 * - `stopAnnounce()` 立即打断当前播放，并作废尚未返回/尚未播放的播报片段；
 * - 任何失败只 `console.warn` 一次并停止后续片段，绝不弹错误或打断主流程；
 * - 只用 `HTMLAudioElement` 播放，不插入 DOM、不抢输入框焦点。
 */

import { fetchVoiceStatus, fetchVoiceWav, type VoiceStatus } from './voiceClient'

export const VOICE_AUTOPLAY_KEY = 'ua.voice.autoplay'

/** 单次 `/voice/tts` 请求允许的最大字数（后端上限 1000，留出余量）。 */
export const TTS_MAX_CHUNK_CHARS = 900

/**
 * 把待播报文本切成不超过 `maxChars` 字的片段：
 * 优先在句末标点（。！？!?）或换行后切分；无标点的长串按长度硬切。
 * 纯函数：所有片段按顺序拼回去与原文完全一致。
 */
export function splitAnnounceText(raw: string, maxChars: number = TTS_MAX_CHUNK_CHARS): string[] {
  if (!raw) return []
  const limit = Math.max(1, Math.floor(maxChars))
  if (raw.length <= limit) return [raw]
  const pieces = raw.match(/[^。！？!?\n]*[。！？!?\n]+|[^。！？!?\n]+/g) ?? []
  const chunks: string[] = []
  let buf = ''
  const flush = () => {
    if (buf) {
      chunks.push(buf)
      buf = ''
    }
  }
  for (const piece of pieces) {
    if (piece.length > limit) {
      flush()
      for (let i = 0; i < piece.length; i += limit) {
        chunks.push(piece.slice(i, i + limit))
      }
      continue
    }
    if (buf.length + piece.length > limit) flush()
    buf += piece
  }
  flush()
  return chunks
}

/** 本地自动播报开关：默认开启，只有显式写 `'0'` 才关闭。 */
export function isVoiceAutoplayEnabled(): boolean {
  try {
    return localStorage.getItem(VOICE_AUTOPLAY_KEY) !== '0'
  } catch {
    return true
  }
}

let currentAudio: HTMLAudioElement | null = null
let currentUrl: string | null = null
let token = 0
let abortPendingPlayback: (() => void) | null = null
const spokenKeys = new Set<string>()
const warned = new Set<string>()

function warnOnce(tag: string, error: unknown): void {
  if (warned.has(tag)) return
  warned.add(tag)
  console.warn(`[voice] ${tag}`, error)
}

function releaseAudio(): void {
  const audio = currentAudio
  const url = currentUrl
  currentAudio = null
  currentUrl = null
  if (audio) {
    audio.onended = null
    audio.onerror = null
    try {
      audio.pause()
    } catch {
      // ignore
    }
    try {
      audio.removeAttribute('src')
      audio.load()
    } catch {
      // ignore
    }
  }
  if (url) {
    try {
      URL.revokeObjectURL(url)
    } catch {
      // ignore
    }
  }
  // 唤醒正在等待该段播放结束的循环，使其尽快检查作废状态并退出。
  const abort = abortPendingPlayback
  abortPendingPlayback = null
  if (abort) {
    try {
      abort()
    } catch {
      // ignore
    }
  }
}

/** 立即停止当前播报，并让尚未返回的播报请求作废（基础打断）。 */
export function stopAnnounce(): void {
  token += 1
  releaseAudio()
}

/** 清空播报去重记录（按需使用，例如切换会话后）。 */
export function resetAnnounceHistory(): void {
  spokenKeys.clear()
}

/**
 * 播报一轮助手回答。不抛异常：调用方 `void announceAnswer(...)` 即可。
 */
export async function announceAnswer(key: string, rawText: string): Promise<void> {
  const text = rawText.trim()
  if (!text) return
  if (!isVoiceAutoplayEnabled()) return

  const dedupeKey = key ? `key:${key}` : `text:${text}`
  const textKey = `text:${text}`
  if (spokenKeys.has(dedupeKey) || spokenKeys.has(textKey)) return

  // 先占住 token：从此刻起任何 stopAnnounce()/新播报都会让本次请求作废。
  const myToken = ++token
  releaseAudio()

  let status: VoiceStatus | null = null
  try {
    status = await fetchVoiceStatus()
  } catch {
    // 旧后端没有 /voice/status 或后端离线：静默跳过自动播报。
    return
  }
  if (myToken !== token) return
  if (!status.enabled || !status.available || !status.tts) return
  if (spokenKeys.has(dedupeKey) || spokenKeys.has(textKey)) return

  spokenKeys.add(dedupeKey)
  spokenKeys.add(textKey)
  if (spokenKeys.size > 300) {
    const oldest = spokenKeys.values().next().value
    if (oldest !== undefined) spokenKeys.delete(oldest)
  }

  const chunks = splitAnnounceText(text)
  for (const chunk of chunks) {
    // 等待上一段播放期间用户开始了新录音 / 点了停止 / 触发了新播报：后续片段全部作废。
    if (myToken !== token) return

    let blob: Blob
    try {
      blob = await fetchVoiceWav(chunk)
    } catch (error) {
      // 单段合成失败：只告警一次并停止后续片段，不影响已播内容与主流程。
      if (myToken === token) warnOnce('语音播报获取失败', error)
      return
    }
    if (myToken !== token) return

    let url: string
    try {
      url = URL.createObjectURL(blob)
    } catch (error) {
      warnOnce('语音播报音频无法创建', error)
      return
    }
    let audio: HTMLAudioElement
    try {
      audio = new Audio(url)
    } catch (error) {
      try {
        URL.revokeObjectURL(url)
      } catch {
        // ignore
      }
      warnOnce('语音播报播放失败', error)
      return
    }
    currentAudio = audio
    currentUrl = url

    let failed = false
    const finished = new Promise<void>((resolve) => {
      const done = () => {
        if (abortPendingPlayback === done) abortPendingPlayback = null
        resolve()
      }
      abortPendingPlayback = done
      audio.onended = done
      audio.onerror = () => {
        if (myToken === token) {
          warnOnce('语音播报播放失败', 'audio element error')
          failed = true
        }
        done()
      }
    })
    try {
      await audio.play()
    } catch (error) {
      // 用户打断导致的 play() reject 不算失败；其余（常见于自动播放策略拦截）只记一次并停止后续片段。
      if (myToken === token) warnOnce('语音播报播放失败', error)
      releaseAudio()
      return
    }
    await finished
    releaseAudio()
    if (myToken !== token || failed) return
  }
}
