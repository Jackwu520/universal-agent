import { fireEvent, render, screen } from '@testing-library/react'
import { afterEach, expect, it } from 'vitest'
import { RobotEntrance } from '../src/avatar/RobotEntrance'
import { AvatarStage } from '../src/avatar/AvatarStage'

afterEach(() => sessionStorage.removeItem('ua.silver.entered'))

it('首次进入可挥手，进入真实子页面后同一标签页不重复开场', async () => {
  const page = <RobotEntrance>工作台内容</RobotEntrance>
  const { unmount } = render(page)
  fireEvent.click(screen.getByRole('button', { name: '和阿墨打招呼' }))
  fireEvent.click(screen.getByRole('button', { name: /进入工作台/ }))
  expect(await screen.findByText('工作台内容')).toBeInTheDocument()
  unmount()
  render(page)
  expect(screen.getByText('工作台内容')).toBeInTheDocument()
})

it('会话深链不被开场阻挡', () => {
  history.replaceState({}, '', '/?session=test')
  render(<RobotEntrance>会话内容</RobotEntrance>)
  expect(screen.getByText('会话内容')).toBeInTheDocument()
})

it('输入台跟随状态且保留角色开关', () => {
  const { container, rerender } = render(<AvatarStage avatarId="amo" enabled mood="idle" typing />)
  expect(container.querySelector('canvas')).toHaveAttribute('data-robot', 'typing')
  rerender(<AvatarStage avatarId="amo" enabled mood="approval" />)
  expect(container.querySelector('canvas')).toHaveAttribute('data-robot', 'approval')
  rerender(<AvatarStage avatarId="amo" enabled={false} mood="idle" />)
  expect(container).toBeEmptyDOMElement()
})

it('桌面启动（带 ua_rev，无论是否带 companion）都播开场；会话深链跳过；同一次启动刷新不重播', async () => {
  const page = <RobotEntrance>桌面工作台</RobotEntrance>
  history.replaceState({}, '', '/?ua_rev=123&companion=1')
  const first = render(page)
  expect(screen.getByRole('button', { name: /进入工作台/ })).toBeInTheDocument()
  first.unmount()
  // 不带 companion 的桌面启动同样播开场（桌面已默认 --no-companion）
  history.replaceState({}, '', '/?ua_rev=124')
  const second = render(page)
  expect(screen.getByRole('button', { name: /进入工作台/ })).toBeInTheDocument()
  fireEvent.click(screen.getByRole('button', { name: /进入工作台/ }))
  expect(await screen.findByText('桌面工作台')).toBeInTheDocument()
  second.unmount()
  // 同一次启动（ua_rev 不变）内刷新不重播
  const third = render(page)
  expect(screen.getByText('桌面工作台')).toBeInTheDocument()
  third.unmount()
  // 会话深链不被开场阻挡
  history.replaceState({}, '', '/?ua_rev=125&session=test')
  render(page)
  expect(screen.getByText('桌面工作台')).toBeInTheDocument()
})
