# SPEC：app/visual — 只给人看的渲染产物（合规 SVG）

> 源码快照 2026-12-11 · 2 个模块文件 · 依赖：kernel/llm/policy/execution/tools/visual；不得依赖 runtime/session/product。
> 约束：视觉产物**不影响模型上下文**（除 WidgetBlock 作为工具回执的一部分显式回传）。

---

## 1. 模块目标
把结构化数据渲染成合规 SVG 图表（柱状/折线/流程），供前端展示；用契约校验保证 SVG 不含脚本等危险内容。

## 2. 职责范围
- `charts.py`：`BarArgs` / `LineArgs` / `FlowArgs` → SVG markup；`build_visual_tools()` 注册为工具
- `contract.py`：`validate(markup)`（HTMLParser 白名单检查）、`svg_doc(title, height, body)` 生成合规外壳
- 工具结果带 `WidgetBlock`（`core/llm.types`），由前端 `WidgetView.tsx` 渲染

## 3. 非职责范围
- 不改事实流、不造会话事件
- 不做模型可见性决策（图表是否进上下文由 ToolOutcome 显式决定）
- 不依赖产品与 Agent

## 4. 当前实现（源码核实）
文件：`charts.py`（_esc 转义、_bar_markup/_line_markup/_flow_markup、build_visual_tools）、`contract.py`（WidgetError、_Inspector、validate、svg_doc）。前端 `frontend/src/components/WidgetView.tsx` 消费。

测试：`tests/test_visual.py`。

## 5. 目标能力
保持现状。无调整需求。

## 6. 现有类清单
`BarItem`·`BarArgs`·`SeriesArgs`·`LineArgs`·`FlowArgs`·`WidgetError`·`_Inspector`。（均 KEEP）

## 7. 候选新增类
无。

## 8. 需要调整职责的类
全部 **KEEP**。

## 9. 函数级规格（核心）

| 函数 | 签名 | 职责 / 规则 | 调用者 → 被调用者 | 异常 / 状态 | 测试 | 标记 |
|---|---|---|---|---|---|---|
| `validate` | `(markup: str) -> str` | 检查并返回原 markup；不合格抛 WidgetError（白名单标签/属性，禁脚本） | 各 _markup → _Inspector | WidgetError | test_visual | KEEP |
| `svg_doc` | `(*, title, height, body) -> str` | 造合规 SVG 外壳；工具只填 body，不碰颜色/属性细节 | _bar/_line/_flow_markup | — | test_visual | KEEP |
| `_bar_markup` / `_line_markup` / `_flow_markup` | `(args) -> str` | 结构化数据 → SVG body；数值转义 | build_visual_tools 的 handler | — | test_visual | KEEP |
| `build_visual_tools` | `() -> list[ToolDefinition]` | 注册图表工具 | Runtime.create | — | test_visual | KEEP |
| `_esc` | `(value) -> str` | XML 转义（防注入） | 各 markup | — | test_visual | KEEP |

## 10. 数据结构与 Schema
`WidgetBlock`（core/llm.types，只给 UI 看的内联图表）；`BarArgs`/`LineArgs`/`FlowArgs`（pydantic 参数模型）。

## 11. 对外接口
`build_visual_tools()` 给 Runtime.create；`validate` / `svg_doc` 给 charts 内部与测试。

## 12. 依赖关系
依赖 kernel/llm（WidgetBlock）/tools/policy/execution；被 app/product/runtime.py 装配；前端 WidgetView.tsx 消费。禁止 import runtime/session/product。

## 13. 调用链
`Runtime.create → build_visual_tools → ToolRegistry.extend → 模型调用 chart 工具 → _bar_markup → svg_doc → validate → ToolOutcome(widgets=[WidgetBlock]) → log.tool_result → 前端 WidgetView`。

## 14. 异常处理
- markup 不合规 → WidgetError → 工具明确失败，不把危险内容发出去
- 转义防 XSS（SVG 内嵌脚本）

## 15. 安全要求
- **合规 SVG**：白名单标签/属性，禁 `<script>` / on* 事件属性
- 所有用户数据经 `_esc` 转义
- 图表只给人看，不污染模型上下文（除非显式 WidgetBlock）

## 16. 单元测试
现有：test_visual。覆盖合理。

## 17. 集成测试
前端 WidgetView.tsx 渲染（前端测试 UNKNOWN，未逐行确认）。

## 18. 回归测试
- 危险 markup 必须被 validate 拒绝（XSS 回归）
- 图表工具不写会话事实（grep 无 SessionLog）

## 19. 验收标准
- validate 拒绝任何含脚本的 markup
- 既有 test_visual 全绿
- 不新增对 runtime/session/product 的依赖

## 20. 尚未确认的问题
- 前端 WidgetView 的渲染安全（是否用 innerHTML）UNKNOWN——建议前端审计确认
- 图表类型覆盖了哪些数据结构，以 `charts.py` 源码为准（本规格按 AST 列出的三类）
