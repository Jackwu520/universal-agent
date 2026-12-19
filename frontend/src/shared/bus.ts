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

/** 请求在右侧文件抽屉里打开某个工作区相对路径。没人监听时什么都不发生。 */
export function requestOpenFile(path: string): void {
  window.dispatchEvent(new CustomEvent<string>(OPEN_FILE_EVENT, { detail: path }))
}
