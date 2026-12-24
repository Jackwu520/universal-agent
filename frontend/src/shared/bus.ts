/**
 * 跨组件的"跳一下"动作。
 *
 * 对话里的工具卡片想把用户送到文件抽屉，但它嵌在 Message → ToolCard 两层里，
 * 为了一个点击动作把回调一路透传下来会污染所有中间组件的 props。用 CustomEvent
 * 是因为这类动作**没有状态**：发出去就结束，不需要谁记住它。
 *
 * 事件名只在定义处写一次：两边各写一个字符串，改一侧另一侧不会报错，
 * 只会安静地失效。
 */
export const OPEN_FILE_EVENT = 'ua:open-file'

/** 模型请求追踪列表的实时刷新信号， reframes 现有 SSE 帧，不新建实时通道。 */
export const LLM_TRACE_EVENT = 'ua:llm-trace'

/**
 * 变更台账状态变化（应用 / 撤销 / 全部撤销）后的刷新信号。
 * 每张工具卡各自向服务端核对自己 change_id 的状态，这里只负责通知"该重查了"，
 * 不携带状态本身——服务端返回的才是准的。
 */
export const CHANGES_EVENT = 'ua:changes-changed'

/** 请求在右侧文件抽屉里打开某个工作区相对路径。没人监听时什么都不发生。 */
export function requestOpenFile(path: string): void {
  window.dispatchEvent(new CustomEvent<string>(OPEN_FILE_EVENT, { detail: path }))
}

/** 广播一次变更台账刷新信号（参数是发生变化的 session_id，仅作提示）。 */
export function notifyChangesChanged(sessionId: string): void {
  window.dispatchEvent(new CustomEvent<string>(CHANGES_EVENT, { detail: sessionId }))
}

/** 订阅变更台账刷新信号；返回取消订阅函数。 */
export function onChangesChanged(handler: (sessionId: string) => void): () => void {
  const listener = (event: Event) => handler(String((event as CustomEvent<string>).detail ?? ''))
  window.addEventListener(CHANGES_EVENT, listener)
  return () => window.removeEventListener(CHANGES_EVENT, listener)
}
