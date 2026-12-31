import { act, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { describe, expect, it, vi } from 'vitest'

import { api } from '../src/core/api/client'
import { requestAuthCheck } from '../src/core/api/request'
import { streamNotices } from '../src/core/api/stream'
import { AuthBoundary, LoginDevices } from '../src/features/auth/AuthPanel'
import { useOwner } from '../src/features/auth/ownerContext'

const sessionUrl = '/api/auth/session'
const session = { owner_id: 'o1', capabilities: { device_management: true }, device: { id: 'd1', name: '测试电脑', expires_at: '2099-01-01T00:00:00Z', revoked_at: null } }
const remote = { ...session.device, id: 'd2', name: '测试手机' }
const json = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status })
const refused = () => json({ detail: { code: 'ADMIN_TOKEN_INVALID', message: '未登录' } }, 403)

function Workspace() {
  const owner = useOwner()!
  return <>
    <h2>工作台内容</h2>
    <input aria-label="文字草稿" defaultValue={owner.drafts.get('s1')} onChange={e => owner.drafts.set('s1', e.target.value)} />
    <input aria-label="文件草稿" defaultValue={owner.editorDrafts.get('f')} onChange={e => owner.editorDrafts.set('f', e.target.value)} />
    <LoginDevices />
  </>
}

function start() {
  return render(<AuthBoundary><Workspace /></AuthBoundary>)
}

async function enter() {
  fireEvent.change(await screen.findByLabelText('设备名称'), { target: { value: '  测试电脑  ' } })
  fireEvent.change(screen.getByLabelText('一次性配对码'), { target: { value: 'one-use-ticket' } })
  fireEvent.click(screen.getByRole('button', { name: '配对并进入' }))
}

describe('登录和设备授权：真实客户端、隔离传输桩', () => {
  it('does not mount business UI until a cookie check succeeds, including after an uncertain exchange', async () => {
    const fetcher = vi.fn().mockResolvedValueOnce(refused()).mockRejectedValueOnce(new Error('response lost')).mockResolvedValueOnce(json(session))
    vi.stubGlobal('fetch', fetcher)
    start()
    await screen.findByText('连接个人工作台')
    expect(screen.queryByText('工作台内容')).toBeNull()
    await enter()
    await screen.findByText('工作台内容')
    expect(fetcher.mock.calls.map(([url, options]) => [url, options.method || 'GET'])).toEqual([
      [sessionUrl, 'GET'], [sessionUrl, 'POST'], [sessionUrl, 'GET'],
    ])
    expect(JSON.parse(fetcher.mock.calls[1][1].body)).toEqual({ code: 'one-use-ticket', device_name: '测试电脑' })
    expect(window.location.href).not.toContain('one-use-ticket')
    expect(JSON.stringify(localStorage)).not.toContain('one-use-ticket')
  })

  it('distinguishes service errors, invalid codes and valid authentication', async () => {
    const fetcher = vi.fn().mockResolvedValueOnce(json({ detail: '暂时不可用' }, 503))
      .mockResolvedValueOnce(refused()).mockResolvedValueOnce(json({ detail: { code: 'ADMIN_PAIR_INVALID', message: '配对码已过期' } }, 403))
    vi.stubGlobal('fetch', fetcher)
    start()
    expect(await screen.findByRole('alert')).toHaveTextContent('暂时不可用')
    expect(screen.queryByLabelText('一次性配对码')).toBeNull()
    fireEvent.click(screen.getByText('重新检查连接'))
    await enter()
    expect(await screen.findByRole('alert')).toHaveTextContent('配对码已过期')
    expect(screen.getByLabelText('一次性配对码')).toHaveValue('')
    expect(screen.queryByText('工作台内容')).toBeNull()
    expect(fetcher).toHaveBeenCalledTimes(3)
  })

  it('does not log out on resource denial; coalesces stream and socket expiry, restores drafts and never replays writes', async () => {
    window.history.replaceState({}, '', '/?session=s1&file=plan.txt')
    let finish!: (value: Response) => void
    const expiry = new Promise<Response>(resolve => { finish = resolve })
    const fetcher = vi.fn().mockResolvedValueOnce(json(session))
      .mockResolvedValueOnce(json({ detail: { code: 'RESOURCE_DENIED' } }, 403))
      .mockResolvedValueOnce(refused()).mockReturnValueOnce(expiry)
      .mockResolvedValueOnce(json(session)).mockResolvedValueOnce(json(session))
    vi.stubGlobal('fetch', fetcher)
    start()
    fireEvent.change(await screen.findByLabelText('文字草稿'), { target: { value: '尚未发送' } })
    fireEvent.change(screen.getByLabelText('文件草稿'), { target: { value: '尚未保存' } })
    await expect(api.listSessions()).rejects.toMatchObject({ code: 'RESOURCE_DENIED' })
    expect(fetcher).toHaveBeenCalledTimes(2)
    await act(async () => {
      await expect(streamNotices({ onFrame: vi.fn() })).rejects.toMatchObject({ code: 'ADMIN_TOKEN_INVALID' })
      requestAuthCheck()
      requestAuthCheck()
      expect(fetcher).toHaveBeenCalledTimes(4)
      finish(refused())
    })
    expect(await screen.findByText('登录已失效，请重新配对')).toBeInTheDocument()
    expect(screen.queryByText('工作台内容')).toBeNull()
    await enter()
    expect(await screen.findByLabelText('文字草稿')).toHaveValue('尚未发送')
    expect(screen.getByLabelText('文件草稿')).toHaveValue('尚未保存')
    expect(location.search).toBe('?session=s1&file=plan.txt')
    expect(fetcher.mock.calls.filter(([, options]) => options.method === 'POST')).toHaveLength(1)
    expect(fetcher).toHaveBeenCalledTimes(6)
  })

  it('shows server devices, issues tickets on demand, confirms revocation and drops drafts on explicit logout', async () => {
    const devices = (revoked: boolean) => json({ current_id: 'd1', devices: [session.device, { ...remote, revoked_at: revoked ? '2026-12-30' : null }] })
    const fetcher = vi.fn().mockResolvedValueOnce(json(session)).mockResolvedValueOnce(devices(false))
      .mockResolvedValueOnce(json({ code: 'temporary-ticket', expires_in: 60 }))
      .mockResolvedValueOnce(new Response(null, { status: 204 })).mockResolvedValueOnce(devices(true))
      .mockResolvedValueOnce(new Response(null, { status: 204 })).mockResolvedValueOnce(json(session)).mockResolvedValueOnce(json(session))
    vi.stubGlobal('fetch', fetcher)
    start()
    fireEvent.change(await screen.findByLabelText('文字草稿'), { target: { value: '退出时清空' } })
    fireEvent.click(screen.getByText('登录设备'))
    await screen.findByText('测试手机')
    fireEvent.click(screen.getByText('生成配对码'))
    await screen.findByText('temporary-ticket')
    expect(JSON.stringify(localStorage)).not.toContain('temporary-ticket')
    fireEvent.click(screen.getByText('撤销授权'))
    fireEvent.click(screen.getByText('取消'))
    expect(fetcher).toHaveBeenCalledTimes(3)
    fireEvent.click(screen.getByText('撤销授权'))
    fireEvent.click(screen.getByText('确认撤销'))
    await screen.findByText(/已撤销/)
    expect(fetcher.mock.calls[3][0]).toBe('/api/auth/devices/d2/revoke')
    expect(fetcher.mock.calls[3][1].method).toBe('POST')
    await waitFor(() => expect(screen.getByText('退出登录')).toBeEnabled())
    fireEvent.click(screen.getByText('退出登录'))
    fireEvent.click(screen.getByText('确认退出'))
    await screen.findByText('连接个人工作台')
    expect(fetcher.mock.calls[5][1].method).toBe('DELETE')
    expect(screen.queryByText('temporary-ticket')).toBeNull()
    await enter()
    expect(await screen.findByLabelText('文字草稿')).toHaveValue('')
  })
})

describe('服务端设备管理能力：缺失或降级均关闭', () => {
  it.each([
    undefined,
    { device_management: false },
    { device_management: 'true' },
  ])('shows only the current device and logout without querying any device list (%j)', async capabilities => {
    const fetcher = vi.fn().mockResolvedValueOnce(json({ ...session, capabilities }))
      .mockResolvedValueOnce(new Response(null, { status: 204 }))
    vi.stubGlobal('fetch', fetcher)
    start()
    fireEvent.click(await screen.findByText('登录设备'))
    await screen.findByText(/当前为远端或受限入口/)
    expect(screen.getByText('测试电脑', { selector: 'strong' })).toBeInTheDocument()
    expect(screen.queryByText('生成配对码')).toBeNull()
    expect(screen.queryByText('刷新设备')).toBeNull()
    expect(screen.queryByText('撤销授权')).toBeNull()
    expect(fetcher).toHaveBeenCalledTimes(1)
    fireEvent.click(screen.getByText('退出登录'))
    fireEvent.click(screen.getByText('确认退出'))
    await screen.findByText('连接个人工作台')
    expect(fetcher.mock.calls.map(([url, options]) => [url, options.method || 'GET'])).toEqual([
      [sessionUrl, 'GET'], [sessionUrl, 'DELETE'],
    ])
  })

  it('only rechecks identity after an uncertain remote logout, keeps drafts and never resends DELETE', async () => {
    const limited = { ...session, capabilities: { device_management: false } }
    const fetcher = vi.fn().mockResolvedValueOnce(json(limited))
      .mockRejectedValueOnce(new Error('receipt lost')).mockResolvedValueOnce(json(limited))
    vi.stubGlobal('fetch', fetcher)
    start()
    fireEvent.change(await screen.findByLabelText('文字草稿'), { target: { value: '未确认退出前保留' } })
    fireEvent.click(screen.getByText('登录设备'))
    fireEvent.click(await screen.findByText('退出登录'))
    fireEvent.click(screen.getByText('确认退出'))
    expect(await screen.findByRole('alert')).toHaveTextContent('操作未确认')
    await waitFor(() => expect(fetcher).toHaveBeenCalledTimes(3))
    expect(screen.getByLabelText('文字草稿')).toHaveValue('未确认退出前保留')
    expect(fetcher.mock.calls.map(([url, options]) => [url, options.method || 'GET'])).toEqual([
      [sessionUrl, 'GET'], [sessionUrl, 'DELETE'], [sessionUrl, 'GET'],
    ])
  })

  it.each([undefined, { device_management: false }])('reconciles uncertain self-logout even after the devices panel is closed (%j)', async capabilities => {
    let reject!: (reason: Error) => void
    const receipt = new Promise<Response>((_, fail) => { reject = fail })
    const limited = { ...session, capabilities }
    const fetcher = vi.fn().mockResolvedValueOnce(json(limited))
      .mockReturnValueOnce(receipt).mockResolvedValueOnce(json(limited))
    vi.stubGlobal('fetch', fetcher)
    start()
    fireEvent.change(await screen.findByLabelText('文字草稿'), { target: { value: '关闭列表不等于退出确认' } })
    fireEvent.click(screen.getByText('登录设备'))
    fireEvent.click(await screen.findByText('退出登录'))
    fireEvent.click(screen.getByText('确认退出'))
    await waitFor(() => expect(fetcher).toHaveBeenCalledTimes(2))
    fireEvent.click(screen.getByText('登录设备'))
    expect(screen.queryByText('确认退出')).toBeNull()
    await act(async () => { reject(new Error('logout receipt lost after closing panel')) })
    await waitFor(() => expect(fetcher).toHaveBeenCalledTimes(3))
    expect(screen.getByLabelText('文字草稿')).toHaveValue('关闭列表不等于退出确认')
    expect(fetcher.mock.calls.map(([url, options]) => [url, options.method || 'GET'])).toEqual([
      [sessionUrl, 'GET'], [sessionUrl, 'DELETE'], [sessionUrl, 'GET'],
    ])
  })

  it.each([true, false])('starts a fresh identity read after an uncertain logout despite a stale read (old first=%s)', async oldFirst => {
    let finishOld!: (value: Response) => void
    let finishFresh!: (value: Response) => void
    let rejectLogout!: (reason: Error) => void
    const oldRead = new Promise<Response>(resolve => { finishOld = resolve })
    const freshRead = new Promise<Response>(resolve => { finishFresh = resolve })
    const receipt = new Promise<Response>((_, reject) => { rejectLogout = reject })
    const limited = { ...session, capabilities: { device_management: false } }
    const fetcher = vi.fn().mockResolvedValueOnce(json(limited))
      .mockReturnValueOnce(oldRead).mockReturnValueOnce(receipt).mockReturnValueOnce(freshRead)
      .mockResolvedValueOnce(json(limited)).mockResolvedValueOnce(json(limited))
    vi.stubGlobal('fetch', fetcher)
    start()
    fireEvent.change(await screen.findByLabelText('文字草稿'), { target: { value: '读写交错仍保留文字' } })
    fireEvent.change(screen.getByLabelText('文件草稿'), { target: { value: '读写交错仍保留文件' } })
    await act(async () => { requestAuthCheck() })
    await waitFor(() => expect(fetcher).toHaveBeenCalledTimes(2))
    fireEvent.click(screen.getByText('登录设备'))
    fireEvent.click(await screen.findByText('退出登录'))
    fireEvent.click(screen.getByText('确认退出'))
    await waitFor(() => expect(fetcher).toHaveBeenCalledTimes(3))
    fireEvent.click(screen.getByText('登录设备'))
    await act(async () => { rejectLogout(new Error('logout committed but receipt lost')) })
    await waitFor(() => expect(fetcher).toHaveBeenCalledTimes(4))
    if (oldFirst) await act(async () => { finishOld(json(limited)) })
    await act(async () => { finishFresh(refused()) })
    await screen.findByText('登录已失效，请重新配对')
    if (!oldFirst) await act(async () => { finishOld(json(limited)) })
    expect(screen.queryByText('工作台内容')).toBeNull()
    expect(fetcher.mock.calls.filter(([, options]) => options.method === 'DELETE')).toHaveLength(1)
    await enter()
    expect(await screen.findByLabelText('文字草稿')).toHaveValue('读写交错仍保留文字')
    expect(screen.getByLabelText('文件草稿')).toHaveValue('读写交错仍保留文件')
    expect(fetcher.mock.calls.map(([url, options]) => [url, options.method || 'GET'])).toEqual([
      [sessionUrl, 'GET'], [sessionUrl, 'GET'], [sessionUrl, 'DELETE'], [sessionUrl, 'GET'],
      [sessionUrl, 'POST'], [sessionUrl, 'GET'],
    ])
  })

  it('drops an issued ticket, other devices and pending revoke confirmation when server capability is reduced', async () => {
    const fetcher = vi.fn().mockResolvedValueOnce(json(session))
      .mockResolvedValueOnce(json({ current_id: 'd1', devices: [session.device, remote] }))
      .mockResolvedValueOnce(json({ code: 'old-local-ticket', expires_in: 60 }))
      .mockResolvedValueOnce(json({ ...session, capabilities: { device_management: false } }))
    vi.stubGlobal('fetch', fetcher)
    start()
    fireEvent.click(await screen.findByText('登录设备'))
    await screen.findByText('测试手机')
    fireEvent.click(screen.getByText('生成配对码'))
    await screen.findByText('old-local-ticket')
    fireEvent.click(screen.getByText('撤销授权'))
    expect(screen.getByText('确认撤销')).toBeInTheDocument()
    await act(async () => { requestAuthCheck() })
    await screen.findByText(/当前为远端或受限入口/)
    expect(screen.queryByText('old-local-ticket')).toBeNull()
    expect(screen.queryByText('测试手机')).toBeNull()
    expect(screen.queryByText('确认撤销')).toBeNull()
    expect(fetcher.mock.calls.filter(([url]) => String(url).includes('/revoke'))).toHaveLength(0)
    expect(fetcher).toHaveBeenCalledTimes(4)
  })

  it.each([
    ['pair', false, { device_management: false }],
    ['pair', false, undefined],
    ['revoke', true, { device_management: false }],
    ['revoke', true, undefined],
    ['revoke', false, { device_management: false }],
    ['revoke', false, undefined],
  ] as const)('does not resume an unmounted %s action (success=%s, capabilities=%j)', async (operation, success, capabilities) => {
    let finish!: () => void
    const receipt = new Promise<Response>((resolve, reject) => {
      finish = () => success ? resolve(new Response(null, { status: 204 })) : reject(new Error('late receipt lost'))
    })
    const fetcher = vi.fn().mockResolvedValueOnce(json(session))
      .mockResolvedValueOnce(json({ current_id: 'd1', devices: [session.device, remote] }))
      .mockReturnValueOnce(receipt)
      .mockResolvedValueOnce(json({ ...session, capabilities }))
    vi.stubGlobal('fetch', fetcher)
    start()
    fireEvent.change(await screen.findByLabelText('文字草稿'), { target: { value: '保留当前草稿' } })
    fireEvent.click(screen.getByText('登录设备'))
    await screen.findByText('测试手机')
    if (operation === 'pair') fireEvent.click(screen.getByText('生成配对码'))
    else {
      fireEvent.click(screen.getByText('撤销授权'))
      fireEvent.click(screen.getByText('确认撤销'))
    }
    await waitFor(() => expect(fetcher).toHaveBeenCalledTimes(3))
    await act(async () => { requestAuthCheck() })
    await screen.findByText(/当前为远端或受限入口/)
    await act(async () => { finish() })
    expect(screen.getByLabelText('文字草稿')).toHaveValue('保留当前草稿')
    expect(screen.queryByText('生成配对码')).toBeNull()
    expect(screen.queryByText('测试手机')).toBeNull()
    expect(screen.queryByText('确认撤销')).toBeNull()
    expect(fetcher.mock.calls.map(([url, options]) => [url, options.method || 'GET'])).toEqual([
      [sessionUrl, 'GET'], ['/api/auth/devices', 'GET'],
      [operation === 'pair' ? '/api/auth/pair-codes' : '/api/auth/devices/d2/revoke', 'POST'],
      [sessionUrl, 'GET'],
    ])
  })

  it('never remounts a late pair ticket after management capability is lost', async () => {
    let finish!: (response: Response) => void
    const ticket = new Promise<Response>(resolve => { finish = resolve })
    const fetcher = vi.fn().mockResolvedValueOnce(json(session))
      .mockResolvedValueOnce(json({ current_id: 'd1', devices: [session.device, remote] }))
      .mockReturnValueOnce(ticket)
      .mockResolvedValueOnce(json({ ...session, capabilities: { device_management: false } }))
    vi.stubGlobal('fetch', fetcher)
    start()
    fireEvent.click(await screen.findByText('登录设备'))
    await screen.findByText('测试手机')
    fireEvent.click(screen.getByText('生成配对码'))
    await waitFor(() => expect(fetcher).toHaveBeenCalledTimes(3))
    await act(async () => { requestAuthCheck() })
    await screen.findByText(/当前为远端或受限入口/)
    await act(async () => { finish(json({ code: 'late-ticket', expires_in: 60 })) })
    expect(screen.queryByText('late-ticket')).toBeNull()
    expect(screen.queryByText('生成配对码')).toBeNull()
    expect(screen.queryByText('测试手机')).toBeNull()
    expect(fetcher).toHaveBeenCalledTimes(4)
  })
})
