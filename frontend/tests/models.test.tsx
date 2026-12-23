import { render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import type {
  ModelProfileView,
  ModelsView,
  SettingsView,
  UsageView,
} from '../src/core/contracts/types'

const apiMocks = vi.hoisted(() => ({
  models: vi.fn(),
  usage: vi.fn(),
  settings: vi.fn(),
  createModel: vi.fn(),
  patchModel: vi.fn(),
  deleteModel: vi.fn(),
  setModelPreferences: vi.fn(),
  testModel: vi.fn(),
}))

vi.mock('../src/core/api/client', () => {
  class ApiError extends Error {
    readonly status = 0
    readonly detail = null
    readonly code = null
  }
  return {
    api: apiMocks,
    ApiError,
    OFFLINE_HINT: '连不上后端',
    errorText: (err: unknown) => (err instanceof Error ? err.message : String(err)),
    readToolState: () => 'unknown',
    TOOL_STATE_KEYS: [],
    TOOL_STATE_LABELS: {},
  }
})

import { Composer } from '../src/features/chat/Composer'
import { ModelPane } from '../src/features/settings/SettingsDialog'

function profile(over: Partial<ModelProfileView> & Pick<ModelProfileView, 'id' | 'name'>): ModelProfileView {
  return {
    provider: 'openai_compat',
    base_url: 'https://api.example.com/v1',
    model: 'gpt-x',
    api_key_masked: '',
    api_key_set: false,
    api_key_len: 0,
    session_header: '',
    usage_schema: 'openai',
    timeout: 120,
    max_tokens: 2048,
    images: false,
    context_window: 0,
    max_output_tokens: 0,
    safety_margin_tokens: 0,
    reasoning_effort: '',
    reasoning_in_output: null,
    temperature: null,
    is_default: false,
    is_aux: false,
    ...over,
  }
}

const CATALOG: ModelsView = {
  version: 1,
  default_id: 'm_a',
  aux_id: 'm_b',
  path: 'E:/data/models.json',
  models: [
    profile({
      id: 'm_a',
      name: 'DeepSeek',
      provider: 'deepseek',
      base_url: 'https://api.deepseek.com/v1',
      model: 'deepseek-chat',
      api_key_masked: 'sk-12345…',
      api_key_set: true,
      api_key_len: 12,
      is_default: true,
    }),
    profile({
      id: 'm_b',
      name: 'Claude',
      provider: 'anthropic',
      base_url: 'https://api.anthropic.com/v1',
      model: 'claude-sonnet',
      is_aux: true,
    }),
  ],
}

const SETTINGS = { token_guard: null } as unknown as SettingsView
const USAGE: UsageView = {
  remote: { available: false, reason: '未配置额度查询', windows: [] },
  local: {
    input_tokens: 0,
    output_tokens: 0,
    cache_read_tokens: 0,
    cache_write_tokens: 0,
    total_tokens: 0,
    sessions: 0,
    turns: 0,
  },
  read_at: '2026-12-23T00:00:00Z',
}

beforeEach(() => {
  vi.clearAllMocks()
  apiMocks.models.mockResolvedValue(CATALOG)
  apiMocks.usage.mockResolvedValue(USAGE)
  apiMocks.settings.mockResolvedValue(SETTINGS)
})

describe('设置 › 模型与额度（多模型档案）', () => {
  it('列出全部模型、标注默认/辅助；默认模型禁止删除；下拉切换走偏好接口', async () => {
    const user = userEvent.setup()
    apiMocks.setModelPreferences.mockResolvedValue({ ...CATALOG, default_id: 'm_b' })
    render(<ModelPane readOnly={false} />)

    expect(await screen.findByText('DeepSeek')).toBeInTheDocument()
    expect(screen.getByText('Claude')).toBeInTheDocument()
    expect(screen.getByText('默认')).toBeInTheDocument()
    expect(screen.getByText('辅助')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: '删除 DeepSeek' })).toBeDisabled()
    expect(screen.getByRole('button', { name: '删除 Claude' })).toBeEnabled()

    await user.selectOptions(screen.getByLabelText('辅助任务模型'), '')
    await waitFor(() => expect(apiMocks.setModelPreferences).toHaveBeenCalledWith({ aux_id: null }))

    await user.selectOptions(screen.getByLabelText('默认模型'), 'm_b')
    await waitFor(() =>
      expect(apiMocks.setModelPreferences).toHaveBeenCalledWith({ default_id: 'm_b' }),
    )
  })

  it('添加模型：弹层校验必填，保存调用 createModel 并清掉空白密钥', async () => {
    const user = userEvent.setup()
    const created = profile({
      id: 'm_c',
      name: 'GPT 主模型',
      model: 'gpt-4o',
      base_url: 'https://api.openai.com/v1',
    })
    apiMocks.createModel.mockResolvedValue({ ...CATALOG, models: [...CATALOG.models, created] })
    render(<ModelPane readOnly={false} />)

    await screen.findByText('DeepSeek')
    await user.click(screen.getByRole('button', { name: /添加模型/ }))
    const dialog = await screen.findByRole('dialog', { name: '添加模型' })

    await user.click(screen.getByRole('button', { name: '保存' }))
    expect(await screen.findByText('显示名称、Base URL、模型名都不能为空')).toBeInTheDocument()
    expect(apiMocks.createModel).not.toHaveBeenCalled()

    await user.type(screen.getByLabelText('显示名称'), 'GPT 主模型')
    await user.type(screen.getByLabelText('模型名'), 'gpt-4o')
    await user.type(screen.getByLabelText('Base URL'), 'https://api.openai.com/v1')
    await user.click(screen.getByRole('button', { name: '保存' }))

    await waitFor(() =>
      expect(apiMocks.createModel).toHaveBeenCalledWith(
        expect.objectContaining({
          name: 'GPT 主模型',
          model: 'gpt-4o',
          base_url: 'https://api.openai.com/v1',
          api_key: '',
        }),
      ),
    )
    await waitFor(() => expect(screen.queryByRole('dialog', { name: '添加模型' })).toBeNull())
    expect(dialog).toBeTruthy()
  })

  it('测试连接：点击行内测试按钮调用 testModel 并展示结果', async () => {
    const user = userEvent.setup()
    apiMocks.testModel.mockResolvedValue({
      ok: true,
      latency_ms: 120,
      model: 'deepseek-chat',
      reply: 'pong',
    })
    render(<ModelPane readOnly={false} />)

    await screen.findByText('DeepSeek')
    await user.click(screen.getByRole('button', { name: '测试连接 DeepSeek' }))
    expect(apiMocks.testModel).toHaveBeenCalledWith('m_a')
    expect(await screen.findByText(/连接正常 · 120ms/)).toBeInTheDocument()
  })

  it('只读（窄屏）：只列出模型与默认/辅助标记，不出现写操作', async () => {
    render(<ModelPane readOnly />)
    expect(await screen.findByText('DeepSeek')).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: /添加模型/ })).toBeNull()
    expect(screen.queryByLabelText('默认模型')).toBeNull()
  })
})

describe('输入台模型切换（会话级）', () => {
  it('显示跟随默认的模型名；选择另一条模型后回调 onModelChange 并提示下一轮生效', async () => {
    const user = userEvent.setup()
    const onModelChange = vi.fn().mockResolvedValue(undefined)
    render(
      <Composer
        streaming={false}
        disabled={false}
        permission="ask"
        fishMood="idle"
        avatarId="amo"
        avatarEnabled={false}
        onPermissionChange={() => undefined}
        onSend={() => undefined}
        onSteer={() => undefined}
        onStop={() => undefined}
        sessionId="s1"
        modelId={null}
        onModelChange={onModelChange}
      />,
    )

    const chip = await screen.findByRole('button', { name: /DeepSeek/ })
    await user.click(chip)
    const list = await screen.findByRole('listbox', { name: '选择当前会话使用的模型' })
    expect(list).toBeInTheDocument()
    await user.click(screen.getByRole('option', { name: /Claude/ }))
    await waitFor(() => expect(onModelChange).toHaveBeenCalledWith('m_b'))
    expect(await screen.findByText('已切换模型，下一轮对话生效')).toBeInTheDocument()
  })
})
