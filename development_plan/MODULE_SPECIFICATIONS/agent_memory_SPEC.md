# SPEC：agent/memory — 跨会话长期笔记

> 源码快照 2026-12-11 · 2 个模块文件 · 依赖：kernel/llm/policy/execution/tools/runtime（runtime 仅为 ContextSource 协议）。
> 边界：Memory 与 Session 分开——Session 是单会话事实，Memory 是跨会话笔记。

---

## 1. 模块目标
让 Agent 跨会话记住事实：写、搜、注入 prompt。不碰 Session 日志。

## 2. 职责范围
- `MemoryStore`：JSONL 追加存储（进程重启仍在）
- `tokenize`（英文按词、中文按字）+ `search`（词重叠打分）
- `MemorySource(ContextSource)`：每轮取 recent 注入 system prompt
- `build_memory_tools`：暴露 memory_write / memory_search 工具

## 3. 非职责范围
- 不碰 session 日志（不写 `SessionLog`）
- 不做语义检索（当前只有词重叠）
- 不判权限（工具危险等级由 ToolDefinition 声明，判定在 Policy）

## 4. 当前实现（源码核实）
文件：`store.py`（`MemoryRecord` / `MemoryStore` / `MemorySource` / `tokenize` / `build_memory_tools`）。
测试：`tests/test_extensions.py`(22，含 memory_write/search)、`test_agents_md.py`（ContextSource 组合）。

## 5. 目标能力
补 `update` / `forget`（G5/P1）：工具与事件化，跨会话一致。语义检索列 P2。

## 6. 现有类清单
`MemoryRecord`·`MemoryStore`·`MemorySource`。（均 KEEP）

## 7. 候选新增类
无。update/forget 是 `MemoryStore` 新方法 + 新工具定义，不新增类。

## 8. 需要调整职责的类
- `MemoryStore` — **MODIFY（候选）**：加 `update(id, text, tags)` / `forget(id)`，写成事件（追加记录，不改历史）
- `build_memory_tools` 函数 — **MODIFY（候选）**：加 `memory_update` / `memory_forget`（危险等级 WRITE）
- `MemorySource` — **KEEP**；`MemoryRecord` — **KEEP**（可能需要加 `updated_at` / `tombstone` 字段，候选）

## 9. 函数级规格（核心）

| 函数 | 签名 | 职责 / 规则 | 调用者 → 被调用者 | 异常 / 状态 | 测试 | 标记 |
|---|---|---|---|---|---|---|
| `MemoryStore.remember` | `(text, tags=()) -> MemoryRecord` | 追加一条笔记到 JSONL | memory_write 工具 → _load/append | — | test_extensions | KEEP |
| `MemoryStore.search` | `(query, limit=5) -> list[MemoryRecord]` | 词重叠打分；无语义检索 | memory_search 工具 → tokenize | — | test_extensions | MODIFY（P2 语义检索） |
| `MemoryStore.recent` | `(limit=5) -> list[MemoryRecord]` | 最近 N 条 | MemorySource.contribute | — | test_extensions | KEEP |
| `MemorySource.contribute` | `() -> SourceBlock|None` | 取 recent(4)/max_chars=2000 注入 system | PromptBuilder.build → — | — | test_agents_md | KEEP |
| `tokenize` | `(text) -> list[str]` | 英文按词、中文按字 | search | — | test_extensions | KEEP |
| `MemoryStore.update` | **候选** `(id, text, tags) -> MemoryRecord` | 追加"更新"记录（不改历史），search 只返回新版本 | memory_update 工具 | id 不存在→明确错误（不新建） | 新增 A4-1/A4-3 | ADD（候选） |
| `MemoryStore.forget` | **候选** `(id) -> None` | 追加"遗忘"记录，重启后不再进 system | memory_forget 工具 | id 不存在→错误 | 新增 A4-2 | ADD（候选） |

## 10. 数据结构与 Schema
`MemoryRecord(id, text, tags, created_at)` → 候选加 `updated_at` / `superseded_by` / `tombstone`（用追加事件表达更新与遗忘，不物理删除）。JSONL 一 Append-only 文件。

## 11. 对外接口
`MemoryStore` 给 `Runtime.create`（持有）与 `build_memory_tools`；`MemorySource` 作为 ContextSource 注入 Agent sources。

## 12. 依赖关系
依赖 kernel/llm/tools；**可依赖 runtime.runtim.prompt.ContextSource 协议**（test_layering 允许 memory→runtime），但 runtime 不反向依赖 memory。被 app/product/runtime.py 装配。

## 13. 调用链
```
Runtime.create → MemoryStore(path) → build_memory_tools(store) → ToolRegistry.extend
Runtime.agent → sources=[..., MemorySource(store, limit=4, max_chars=2000)]
每轮：PromptBuilder.build → MemorySource.contribute → recent → SourceBlock → system
memory_write/search（/update/forget 候选）→ ToolExecutor → MemoryStore 方法
```

## 14. 异常处理
- 记错事实无法纠正（G5）——候选 update/forget 解决
- update 不存在的 id → 明确错误，不新建（A4-4）
- 写入失败不应污染已有记忆

## 15. 安全要求
- 记忆内容进 system prompt，需防注入（作为 SourceBlock，与用户消息区分）
- 工具危险等级 WRITE（候选）；update/forget 需要可追溯（事件化）
- 不写 Session 日志（边界）

## 16. 单元测试
现有：test_extensions(22) 覆盖 write/search。缺失：update/forget 测试（A4 全套）。

## 17. 集成测试
`test_agents_md.py` 端到端验证 SourceBlock 真进 `fake.requests[0].messages[0]`（记忆同理可参照）。

## 18. 回归测试
- 写入→更新→重启→search 只返回新版本（A4-1）
- forget 后不再进 system（A4-2）
- 事件化后重启状态一致（A4-3）

## 19. 验收标准
- A4-1~A4-4 全绿
- 现有 memory 测试不回退
- Memory 与 Session 边界清晰（grep：MemoryStore 无 SessionLog 引用）

## 20. 尚未确认的问题
- 语义检索方案（向量库？）未定，P2 再设计
- 记忆冲突（同 tag 多版本）的合并策略 UNKNOWN
- 事件化存储格式与现有 JSONL 的兼容（追加 vs 重写）需评审
