# TASK-007 · 记忆可定位、可修改、可遗忘（原 G5）

> 编号：`TASK-007` · 对应计划项：`G5`（P1）· 授权：主 Agent（用户 2026-12-11 选定"操作日志折叠"范式）
> 派发日期：2026-12-11 · 派发人：主 Agent · 实施方式：隔离 worktree + 实施 Agent

---

## 1. 目标

让长期记忆从"只能写和搜"变成**可定位、可修改、可遗忘**：

1. 模型能**看到**每条记忆的 `id`，从而指得出要改哪一条；
2. 新增 `memory_update` / `memory_forget` 两个工具；
3. 被遗忘的条目**不再**通过 `MemorySource.contribute()` 进入后续 system prompt；
4. 落盘范式为**操作日志折叠**（追加事件 + 加载时折叠），保住"文件是唯一事实、只追加"这条既有原则。

## 2. 背景

`CRITICAL_GAPS.md` §G5：模型记错一件事，或用户纠正了它，错误事实会持续通过
`MemorySource.contribute()` 进入后续每一轮 system，且**无法清除**。这是 G5 的痛点：
不是"缺删除按钮"，而是"错误记忆会永久污染上下文"。

## 3. 现状（已核实于 2026-12-11，不是任务书假设）

| 事实 | 位置 | 意味着什么 |
|---|---|---|
| `MemoryRecord` 只有 `id/text/tags/created` | `store.py:35-39` | 没有状态位、没有版本 |
| 文件是 JSONL **追加写**，docstring 第 1 条写"文件是唯一事实" | `store.py:3-12`、`:77-80` | 改/删不能重写文件，否则破坏崩溃安全 |
| `_load` 逐行 `MemoryRecord.model_validate_json`，坏行跳过 | `store.py:61-71` | 折叠逻辑必须挂在这里，且保持"坏行不影响其余" |
| `MemoryStore` 只有 `remember/all/recent/search` | `store.py:73-104` | 无 update / forget |
| `memory_search` 的 `content` 只有文本，`value` 只有 `count` | `store.py:152-157` | **模型拿不到 id，无法定位**——这是可用性前提 |
| `memory_write` 返回 `value={"id": ...}` | `store.py:150` | 只有刚写过的那条有 id |
| `MemorySource.contribute` 用 `search/recent` 取记录 | `store.py:119-133` | 折叠正确后**自动**不含已删条目，无需改它 |
| 工具 `danger`：`memory_write=WRITE`、`memory_search=READ(默认)` | `store.py:165,172` | 新增工具需显式定档 |
| `DangerLevel` 四级：READ/WRITE/EXEC/DESTRUCTIVE | `security/policy/permission.py` | `DESTRUCTIVE` = 不可恢复 |
| 装配：`MemoryStore(settings.memory_file)` → `build_memory_tools` → `MemorySource` | `application.py:215,221,860` | 一个 store 实例被工具与 source 共享 |

**结论**：G5 的真正缺口是三个——**id 不可见**、**无改/删能力**、**无删除后的注入过滤**。
第三条在折叠范式下自动解决。

## 4. 范围（必须做的事）

### 4.1 落盘：操作日志折叠

新增 `MemoryOp`（与 `MemoryRecord` 并列，**不污染** `MemoryRecord` 的语义）：

```python
class MemoryOp(StrictModel):
    op: Literal["put", "update", "forget"] = "put"
    id: str
    text: str = ""
    tags: tuple[str, ...] = ()
    created: datetime
```

- **向后兼容**：现有行没有 `op` 字段 → 默认 `"put"`，必须能原样加载（`T1`）。
- `_load()` 改为**折叠**：按文件顺序，`put`/`update` 覆盖同 id，`forget` 删除该 id；
  结果写回 `self._records` 并**保持首次出现顺序**（`recent()` 依赖顺序，`T7`）。
- 坏行仍然跳过、不阻断（既有语义，`T6`）。

### 4.2 写入路径

- `remember()` 写 `MemoryOp(op="put", ...)`，返回值仍是 `MemoryRecord`（调用方无感）。
- 新增 `update(memory_id, text=None, tags=None) -> MemoryRecord`：
  - id 不存在 → 抛 `KeyError`（工具层转失败结果，**不得**顺手新建）；
  - `text` 与 `tags` 同时为 `None` → 抛 `ValueError`；
  - **保留原 `created`**，只换 `text`/`tags`（`T3`）；
  - 追加 `MemoryOp(op="update", ...)` 一行，内存状态同步更新。
- 新增 `forget(memory_id) -> None`：
  - id 不存在 → 抛 `KeyError`；
  - 追加 `MemoryOp(op="forget", id=...)` 一行（**墓碑，不物理删原文**），内存中移除。

### 4.3 工具层

| 工具 | 参数 | 返回 | danger |
|---|---|---|---|
| `memory_update` | `id: str`、`text: str \| None`、`tags: str \| None`（逗号分隔） | 成功 `updated {id}`；失败 `memory not found: {id}` 且 `value={"ok": False}` | `WRITE` |
| `memory_forget` | `id: str` | 成功 `forgot {id}`；失败 `memory not found: {id}` 且 `value={"ok": False}` | `WRITE` |

- **失败不抛异常穿透工具边界**：`KeyError`/`ValueError` 在 handler 内转成 `ToolOutcome` 的失败内容（与既有工具风格一致）。
- `memory_search` 的 `content` 改为 `- [{id}] ({date}) {text}`，`value` 增加 `"ids": [...]`（`T9`）。
  `memory_write` 的输出保持现状（已含 id）。
- **`MemorySource.contribute()` 的注入格式不得加 id**：system prompt 里不需要 id，
  加了只是浪费 token 并诱导模型复述 id。

### 4.4 危险级裁定（已由主 Agent 定，不再讨论）

- `memory_update` = `WRITE`：改的是记忆文本，与 `memory_write` 同性质。
- `memory_forget` = `WRITE`，**不升 `DESTRUCTIVE`**。理由：墓碑保留原文，
  文件里仍有该条，人工可恢复；`DESTRUCTIVE` 的定义是"不可恢复"，不适用。
  若实施中出现反驳证据，写进 `DESIGN.md` 并提出，由主 Agent 改判。

## 5. 非目标（明确不做）

1. **不做**文件 compaction / 墓碑清理（文件名会增长，另开任务）。
2. **不做**跨进程内存副本同步（属 G9，多进程锁在 GATE-5 后）。
3. **不做**批量删除、`forget_all`、按 tag 删除。
4. **不做** undo / 版本回滚 UI。
5. **不做** embedding 检索、不动 `tokenize` / `search` 的打分算法。
6. **不改** `MemorySource` 的注入格式与上限。
7. **不改** `memory_write` / `memory_search` 的现有参数与语义（除 `search` 输出加 id）。

## 6. 涉及文件（write-set，只许动这些）

| 文件 | 动作 |
|---|---|
| `src/universal_agent/agent/context/memory/providers/store.py` | MODIFY：`MemoryOp`、折叠 `_load`、`update`、`forget`、工具、search 输出 |
| `src/universal_agent/agent/context/memory/providers/__init__.py` | MODIFY：`__all__` 导出 `MemoryOp` |
| `tests/unit/test_memory_ops.py` | **ADD**：折叠语义单测 |
| `tests/integration/test_memory_tools.py` | **ADD**：三工具端到端 |
| `docs/development/tasks/TASK-007/*.md` | **ADD**：六份交付物 |

## 7. 禁区（改了就判 REJECTED）

- `tests/architecture/**`（分层是机器守的）。
- `tests/e2e/test_product.py` —— 既有 `test_memory_tool_then_recall` 一个字都不许改；
  要测端到端就写进新的 `test_memory_tools.py`。
- `src/universal_agent/agent/context/memory/**` 下除 `providers/store.py` 与
  `providers/__init__.py` 之外的所有文件。
- `pyproject.toml`、`AGENTS.md`、`docs/development/AGENT_HANDOFF_PROTOCOL.md`。
- `platform/bootstrap/application.py`（装配不需要变——工具集由 `build_memory_tools` 返回，自动生效）。
- `security/**`（危险级只在工具定义里声明，不改判定规则）。

## 8. 模块职责

| 模块 | 职责 | 不负责 |
|---|---|---|
| `MemoryStore` | 事件折叠、当前状态、持久化 | 不知道工具体验、不做审批 |
| `build_memory_tools` | 把失败翻译成 `ToolOutcome`、声明危险级 | 不实现折叠逻辑 |
| `MemorySource` | 注入当前有效记忆 | 不感知"曾经存在过什么" |

## 9. 类与函数

| 符号 | 动作 | 契约 |
|---|---|---|
| `MemoryOp` | ADD | `op` 默认 `"put"`；`text`/`tags` 有默认值（墓碑行可省略） |
| `MemoryStore._load` | MODIFY | 折叠而非直接 append；保序；坏行跳过 |
| `MemoryStore.remember` | MODIFY | 写 `op="put"`；返回值不变 |
| `MemoryStore.update` | ADD | 见 §4.2；不存在抛 `KeyError`；保 `created` |
| `MemoryStore.forget` | ADD | 见 §4.2；不存在抛 `KeyError` |
| `build_memory_tools` | MODIFY | 4 个工具；失败转 `ToolOutcome` |
| `memory_search` handler | MODIFY | content 带 `[id]`；value 加 `ids` |

## 10. 接口与数据结构

```python
class MemoryOp(StrictModel):
    op: Literal["put", "update", "forget"] = "put"
    id: str
    text: str = ""
    tags: tuple[str, ...] = ()
    created: datetime

# 落盘示例（追加顺序即真相来源）
{"id":"m_a1b2c3d4","text":"部署用 uvicorn","tags":["deploy"],"created":"..."}          # 旧格式/put
{"op":"update","id":"m_a1b2c3d4","text":"部署用 uvicorn:8000","tags":["deploy"],"created":"..."}
{"op":"forget","id":"m_a1b2c3d4","created":"..."}
```

## 11. 调用流程

```
启动: _load → 逐行解析 MemoryOp → 折叠 → self._records（保序）
memory_write  → remember → 追加 put 行 → 内存 append
memory_update → update   → KeyError? → ToolOutcome(失败)
                        → 追加 update 行（保原 created）→ 内存替换
memory_forget → forget   → KeyError? → ToolOutcome(失败)
                        → 追加 forget 行 → 内存移除
每轮: MemorySource.contribute → search/recent → 只看到折叠后的存活条目
```

## 12. 依赖

- 无新增第三方依赖。`Literal` 来自 `typing`。
- 依赖既有 `StrictModel`（`agent/intelligence/contracts/types.py`）。
- **不得**让 `MemoryStore` import `ToolOutcome` 之外的 `extensions` 内容；
  现有文件已 import `ToolDefinition`/`ToolContext`/`ToolOutcome`，保持一致即可。

## 13. 异常处理

| 情形 | 正确行为 |
|---|---|
| 旧格式行（无 `op`） | 按 `put` 加载，不报错 |
| 坏 JSON 行 / 缺必填字段 | 跳过该行，其余照常（既有语义） |
| `update` id 不存在 | 工具返回失败文本，**不新建**、不抛穿 |
| `forget` id 不存在 | 同上 |
| `update` 两参数全空 | 返回失败文本"nothing to update" |
| `forget` 后再次 `forget` | 第二次返回失败（id 已不在） |
| 文件不存在 | 空 store，首次写时建父目录（既有行为） |

## 14. 安全

- `memory_forget` **不得**物理删除文件内容——墓碑必须留在 JSONL 里。
- 新增工具必须显式声明 `danger`，不得依赖默认 `READ`。
- 不得让 `forget` 影响 `memory_write` 的审批档位。
- 不得在 `memory_search` 输出里泄露超出 `limit` 的 id。

## 15. 测试（必须真跑）

| 编号 | 用例 | 断言要点 |
|---|---|---|
| `T1` | 向后兼容 | 手写旧格式行（无 `op`）→ 加载出记录，`all()` 有它 |
| `T2` | forget 生效 | put 两条 → forget 一条 → `all()` 只剩一条；`search` 搜不到被忘的 |
| `T3` | update 保 id / created | update 后 `id` 不变、`created` 不变、`text` 变 |
| `T4` | update 不存在不新建 | 对假 id update → 抛 `KeyError`；`all()` 数量不变 |
| `T5` | forget 不存在 | 抛 `KeyError`；文件不新增 `forget` 行 |
| `T6` | 坏行跳过 | 中间插一行 `{oops` → 其余记录正常、不抛 |
| `T7` | 保序 + recent | 3 条写入 → `recent(2)` 是后两条（逆序）；update 不改变位置 |
| `T8` | 墓碑留痕 | forget 后文件行数 **+1**，原文仍在文件中 |
| `T9` | search 带 id | `memory_search` 的 content 含 `[m_xxx]`，`value["ids"]` 与条目对应 |
| `T10` | 危险级 | `memory_update.danger is WRITE`、`memory_forget.danger is WRITE` |
| `T11` | 端到端 | write → search 拿 id → update → search 见新文本 → forget → search 为空 |
| `T12` | 注入过滤 | `MemorySource` 对已 forget 的条目 `contribute()` 不再包含该文本 |

- 全量必须全绿，**既有 1089 用例一个不许少**。
- `tests/architecture` 必须全绿；`ruff` + `mypy` 必须过。
- 判红绿只认 junit xml 的 `failures`/`errors`（退出码 1 可能是安全沙箱拦临时目录清理）。

## 16. 验收标准

1. `T1`–`T12` 全绿，且每条在变异下会红（见 §17）。
2. 既有用例数不减；`tests/e2e/test_product.py` 零改动。
3. `grep -n "def update\|def forget\|class MemoryOp" src/.../store.py` 三处命中。
4. `MemorySource` 注入格式未变（不含 id）。
5. 六份交付物齐全，`TEST_REPORT.md` 如实区分 PASS/FAIL/NOT_RUN/BLOCKED。

## 17. 变异自检（实施 Agent 必须自己做并在 `TEST_REPORT.md` 记录）

| 变异 | 期望 |
|---|---|
| M1：`_load` 里忽略 `forget` 事件 | `T2`、`T12` 红 |
| M2：`update` 时重置 `created` | `T3` 红 |
| M3：`update` 不存在时顺手新建 | `T4` 红 |
| M4：`memory_search` 输出去掉 `[id]` | `T9`、`T11` 红 |

## 18. 交付物（六份，缺一判 REJECTED）

`docs/development/tasks/TASK-007/`：
`TASK.md` · `DESIGN.md` · `IMPLEMENTATION.md` · `TEST_REPORT.md` · `WALKTHROUGH.md` · `HANDOFF.md`

`TEST_REPORT.md` 必须含：命门命令原文 · 真实计数（`tests/failures/errors/skipped`）·
四条变异各自红/绿明细 · `NOT_RUN` 项及原因。

## 19. 回滚方案

删除 `update`/`forget`/`MemoryOp` 与两个工具注册，`_load` 退回直接 append；
已写入的 `update`/`forget` 行对新代码无影响（旧代码会把它们当坏行跳过），
但**会导致被遗忘的条目重新出现**——回滚时须同时清掉这两类行，或整文件重写。
