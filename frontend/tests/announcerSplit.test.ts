import { describe, expect, it } from 'vitest'

import { TTS_MAX_CHUNK_CHARS, splitAnnounceText } from '../src/core/voice/announcer'

describe('voice announcer 分段纯函数', () => {
  it('长文本被切成 ≤900 字且拼回去等于原文', () => {
    const sentence = '这是一句用于测试自动语音播报分段的中文回答，包含标点与足够的长度。'
    const long = `${sentence.repeat(60)}结尾没有标点的长串${'啊'.repeat(2500)}`
    const chunks = splitAnnounceText(long)
    expect(chunks.length).toBeGreaterThan(1)
    for (const chunk of chunks) {
      expect(chunk.length).toBeGreaterThan(0)
      expect(chunk.length).toBeLessThanOrEqual(TTS_MAX_CHUNK_CHARS)
    }
    expect(chunks.join('')).toBe(long)
  })
})
