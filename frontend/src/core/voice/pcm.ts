/**
 * 语音链路的音频纯函数：不碰 DOM、不碰网络，可独立单测。
 *
 * 后端约定输入为 16kHz 单声道 PCM s16le。浏览器麦克风常见采样率是
 * 44.1k / 48k，因此采集端先把 Float32 帧降采样到 16k，再转成 Int16 字节流。
 */

/** 后端约定的输入采样率。 */
export const VOICE_SAMPLE_RATE = 16000

/** Float32 [-1, 1] → Int16（小端由 WebSocket 发送时按平台字节序写出，x86/ARM 均为小端）。 */
export function float32ToInt16(samples: Float32Array): Int16Array {
  const out = new Int16Array(samples.length)
  for (let i = 0; i < samples.length; i += 1) {
    const raw = samples[i]
    if (!Number.isFinite(raw)) {
      out[i] = 0
      continue
    }
    const clamped = raw > 1 ? 1 : raw < -1 ? -1 : raw
    out[i] = clamped < 0 ? Math.round(clamped * 0x8000) : Math.round(clamped * 0x7fff)
  }
  return out
}

/**
 * 把任意采样率的 Float32 单声道帧转成 16kHz。
 *
 * - 降采样：按比例做窗口均值（粗糙但有效的低通，避免直接把混叠高频丢给 ASR）。
 * - 升采样（极少见）：线性插值。
 * - 已经是 16k：返回副本，不改入参。
 */
export function resampleTo16k(samples: Float32Array, fromRate: number): Float32Array {
  if (!Number.isFinite(fromRate) || fromRate <= 0) {
    throw new Error(`无效的音频采样率：${String(fromRate)}`)
  }
  if (samples.length === 0) return new Float32Array(0)
  if (fromRate === VOICE_SAMPLE_RATE) return samples.slice()

  if (fromRate > VOICE_SAMPLE_RATE) {
    const ratio = fromRate / VOICE_SAMPLE_RATE
    const outLength = Math.floor(samples.length / ratio)
    const out = new Float32Array(Math.max(0, outLength))
    for (let i = 0; i < out.length; i += 1) {
      const start = Math.round(i * ratio)
      let end = Math.round((i + 1) * ratio)
      if (end <= start) end = start + 1
      if (end > samples.length) end = samples.length
      let sum = 0
      for (let j = start; j < end; j += 1) sum += samples[j]
      out[i] = sum / (end - start)
    }
    return out
  }

  const step = fromRate / VOICE_SAMPLE_RATE
  const outLength = Math.max(1, Math.round(samples.length / step))
  const out = new Float32Array(outLength)
  for (let i = 0; i < outLength; i += 1) {
    const pos = i * step
    const index = Math.min(Math.floor(pos), samples.length - 1)
    const frac = pos - Math.floor(pos)
    const a = samples[index]
    const b = samples[Math.min(index + 1, samples.length - 1)]
    out[i] = a + (b - a) * frac
  }
  return out
}

/** 一步到位：任意采样率 Float32 帧 → 16kHz Int16 PCM 分片。 */
export function float32ToPcm16k(samples: Float32Array, fromRate: number): Int16Array {
  return float32ToInt16(resampleTo16k(samples, fromRate))
}
