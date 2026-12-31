import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { PluginManager } from '../src/features/capability/PluginManager'

const mocks = vi.hoisted(() => ({ plugins: vi.fn(), previewPlugin: vi.fn(), installPlugin: vi.fn(), uninstallPlugin: vi.fn(), callPlugin: vi.fn(), setWorld: vi.fn() }))
vi.mock('../src/core/api/client', () => ({ api: mocks, errorText: (e: unknown) => e instanceof Error ? e.message : String(e) }))
const plugin = { id: 'fixture-module', name: '本地知识库', version: '1', description: '独立插件', data_dir: 'D:/external/data', server_name: 'plugin-fixture-module', panel: 'panel.html', panel_tools: ['kb_search'], runtime: { enabled: true, state_label: '已启用' } }

beforeEach(() => {
  vi.resetAllMocks()
  mocks.plugins.mockResolvedValue([])
  mocks.previewPlugin.mockResolvedValue({ id: plugin.id, name: plugin.name, version: '1', description: '独立插件', source: 'D:/local/plugin', warning: '插件以当前用户权限执行代码，环境不等于沙箱。' })
  mocks.installPlugin.mockResolvedValue(plugin)
  mocks.uninstallPlugin.mockResolvedValue({ ok: true, data_preserved: true })
  mocks.setWorld.mockResolvedValue({ ok: true })
  mocks.callPlugin.mockResolvedValue({ text: '{"results":[]}', is_error: false })
})

describe('本地插件管理', () => {
  it('只有预览并确认信任后才能安装，源码路径与信任确认传到后端', async () => {
    const user = userEvent.setup()
    render(<PluginManager />)
    await screen.findByText('已安装 0 个插件')
    await user.type(screen.getByLabelText('本地插件目录'), 'D:/local/plugin')
    await user.click(screen.getByRole('button', { name: '预览插件' }))
    const install = await screen.findByRole('button', { name: '安装到本机' })
    expect(install).toBeDisabled()
    expect(screen.getByText(/当前用户权限执行/)).toBeInTheDocument()
    await user.click(screen.getByRole('checkbox'))
    expect(install).toBeEnabled()
    mocks.plugins.mockResolvedValue([plugin])
    await user.click(install)
    await screen.findByText('插件已安装并启用。')
    expect(mocks.installPlugin).toHaveBeenCalledWith('D:/local/plugin', true)
  })

  it('改动路径会撤销预览，失败不冒充成功', async () => {
    const user = userEvent.setup()
    render(<PluginManager />)
    await user.type(screen.getByLabelText('本地插件目录'), 'D:/local/plugin')
    await user.click(screen.getByRole('button', { name: '预览插件' }))
    await screen.findByRole('checkbox')
    await user.type(screen.getByLabelText('本地插件目录'), '-other')
    expect(screen.queryByRole('checkbox')).not.toBeInTheDocument()
    mocks.previewPlugin.mockRejectedValue(new Error('清单格式无效'))
    await user.click(screen.getByRole('button', { name: '预览插件' }))
    expect(await screen.findByRole('alert')).toHaveTextContent('清单格式无效')
    expect(mocks.installPlugin).not.toHaveBeenCalled()
  })

  it('卸载需二次确认，明确保留数据，取消无请求', async () => {
    const user = userEvent.setup()
    mocks.plugins.mockResolvedValue([plugin])
    const confirm = vi.spyOn(window, 'confirm').mockReturnValue(false)
    render(<PluginManager />)
    await user.click(await screen.findByRole('button', { name: '卸载' }))
    expect(confirm).toHaveBeenCalledWith(expect.stringContaining('不删除文档、索引与原始源码'))
    expect(mocks.uninstallPlugin).not.toHaveBeenCalled()
    confirm.mockReturnValue(true)
    mocks.plugins.mockResolvedValue([])
    await user.click(screen.getByRole('button', { name: '卸载' }))
    expect(await screen.findByText('插件已卸载，文档与索引已保留。')).toBeInTheDocument()
    expect(mocks.uninstallPlugin).toHaveBeenCalledWith(plugin.id)
    confirm.mockRestore()
  })

  it('面板只允许当前文档的一次性端口握手和已声明工具，停用会断开', async () => {
    const user = userEvent.setup()
    mocks.plugins.mockResolvedValue([plugin])
    render(<PluginManager />)
    await user.click(await screen.findByRole('button', { name: '打开插件' }))
    const frame = screen.getByTitle('本地知识库管理界面') as HTMLIFrameElement
    expect(frame.getAttribute('sandbox')).toBe('allow-scripts')
    const token = new URL(frame.src).searchParams.get('channel')
    expect(token).toBeTruthy()
    const port = mockPort()
    const connect = { channel: 'ua-plugin-connect', token }
    const data = { channel: 'ua-plugin', id: 1, tool: 'kb_search', arguments: { query: '关键词' } }
    fireEvent(window, new MessageEvent('message', { source: window, origin: 'null', data: connect, ports: [port] }))
    fireEvent(window, new MessageEvent('message', { source: frame.contentWindow, origin: 'https://evil.example', data: connect, ports: [port] }))
    fireEvent(window, new MessageEvent('message', { source: frame.contentWindow, origin: 'null', data: { ...connect, token: 'wrong' }, ports: [port] }))
    expect(port.start).not.toHaveBeenCalled()
    fireEvent(window, new MessageEvent('message', { source: frame.contentWindow, origin: 'null', data: connect, ports: [port] }))
    expect(port.start).toHaveBeenCalledOnce()
    fireEvent(window, new MessageEvent('message', { source: frame.contentWindow, origin: 'null', data }))
    expect(mocks.callPlugin).not.toHaveBeenCalled()
    port.onmessage?.(new MessageEvent('message', { data: { ...data, tool: 'shell' } }))
    expect(mocks.callPlugin).not.toHaveBeenCalled()
    port.onmessage?.(new MessageEvent('message', { data: { ...data, id: 2 } }))
    await waitFor(() => expect(mocks.callPlugin).toHaveBeenCalledWith(plugin.id, 'kb_search', { query: '关键词' }))
    await waitFor(() => expect(port.postMessage).toHaveBeenCalledWith({ channel: 'ua-plugin-result', id: 2, result: { results: [] }, error: undefined }))
    mocks.plugins.mockResolvedValue([{ ...plugin, runtime: { enabled: false } }])
    await user.click(screen.getByRole('button', { name: '停用' }))
    expect(mocks.setWorld).toHaveBeenCalledWith('mcp:plugin-fixture-module', false)
    await waitFor(() => expect(screen.queryByTitle('本地知识库管理界面')).not.toBeInTheDocument())
    expect(port.close).toHaveBeenCalledOnce()
    expect(screen.getByRole('button', { name: '打开插件' })).toBeDisabled()
  })

  it('面板导航撤销端口，不向新文档交付旧响应，也不接受重新握手', async () => {
    const user = userEvent.setup()
    mocks.plugins.mockResolvedValue([plugin])
    let finish!: (value: { text: string, is_error: boolean }) => void
    mocks.callPlugin.mockImplementation(() => new Promise(resolve => { finish = resolve }))
    render(<PluginManager />)
    await user.click(await screen.findByRole('button', { name: '打开插件' }))
    const frame = screen.getByTitle('本地知识库管理界面') as HTMLIFrameElement
    const token = new URL(frame.src).searchParams.get('channel')
    const port = mockPort()
    fireEvent.load(frame)
    fireEvent(window, new MessageEvent('message', { source: frame.contentWindow, origin: 'null', data: { channel: 'ua-plugin-connect', token }, ports: [port] }))
    const data = { channel: 'ua-plugin', id: 1, tool: 'kb_search', arguments: { query: '关键词' } }
    port.onmessage?.(new MessageEvent('message', { data }))
    expect(mocks.callPlugin).toHaveBeenCalledOnce()
    fireEvent.load(frame)
    expect(port.close).toHaveBeenCalledOnce()
    expect(screen.getByRole('alert')).toHaveTextContent('连接已关闭')
    const replacement = mockPort()
    fireEvent(window, new MessageEvent('message', { source: frame.contentWindow, origin: 'null', data: { channel: 'ua-plugin-connect', token }, ports: [replacement] }))
    port.onmessage?.(new MessageEvent('message', { data: { ...data, id: 2 } }))
    expect(replacement.start).not.toHaveBeenCalled()
    expect(mocks.callPlugin).toHaveBeenCalledOnce()
    finish({ text: '{"private":"source"}', is_error: false })
    await new Promise(resolve => setTimeout(resolve, 0))
    expect(port.postMessage).not.toHaveBeenCalled()
  })
})

function mockPort() {
  return { onmessage: null as ((event: MessageEvent) => void) | null, start: vi.fn(), close: vi.fn(), postMessage: vi.fn() } as unknown as MessagePort & { start: ReturnType<typeof vi.fn>, close: ReturnType<typeof vi.fn>, postMessage: ReturnType<typeof vi.fn> }
}
