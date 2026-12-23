import { describe, expect, it } from 'vitest'

import {
  VOICE_SAMPLE_RATE,
  float32ToInt16,
  float32ToPcm16k,
  resampleTo16k,
} from '../src/core/voice/pcm'

describe('voice pcm 纯函数（Float32→Int16 / 降采样到 16k）', () => {
  it('float32ToInt16：按满量程缩放并夹紧到 [-1, 1]，非法值归零', () => {
    expect(VOICE_SAMPLE_RATE).toBe(16000)
    const input = new Float32Array([-1, -0.5, 0, 0.5, 1, 2, -2, Number.NaN])
    const out = float32ToInt16(input)
    expect(out).toBeInstanceOf(Int16Array)
    expect(Array.from(out)).toEqual([-32768, -16384, 0, 16384, 32767, 32767, -32768, 0])
  })

  it('resampleTo16k：48k/32k 降采样按窗口平均；16k 原样副本；8k 线性升采样', () => {
    // 48k → 16k（3:1）：每 3 个样本取均值（用二进制可精确表示的小数）
    const at48k = new Float32Array([0.125, 0.25, 0.375, 0.5, 0.625, 0.75])
    expect(Array.from(resampleTo16k(at48k, 48000))).toEqual([0.25, 0.625])

    // 32k → 16k（2:1）
    expect(Array.from(resampleTo16k(new Float32Array([1, 3, 5, 7]), 32000))).toEqual([2, 6])

    // 已经是 16k：值不变，但返回新数组不改入参
    const at16k = new Float32Array([0.25, -0.25])
    const same = resampleTo16k(at16k, 16000)
    expect(Array.from(same)).toEqual([0.25, -0.25])
    expect(same).not.toBe(at16k)

    // 8k → 16k：线性插值
    expect(Array.from(resampleTo16k(new Float32Array([0, 1]), 8000))).toEqual([0, 0.5, 1, 1])

    // 一步到位：48k Float32 → 16k Int16（0.25→8192，0.625→20479）
    const pcm = float32ToPcm16k(at48k, 48000)
    expect(Array.from(pcm)).toEqual([8192, 20479])

    // 空输入与非法采样率
    expect(resampleTo16k(new Float32Array(0), 48000).length).toBe(0)
    expect(() => resampleTo16k(new Float32Array([1]), 0)).toThrow(/采样率/)
  })
})
