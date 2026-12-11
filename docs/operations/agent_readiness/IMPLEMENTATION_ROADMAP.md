# 实施路线图（按依赖关系与优先级）

> 快照 2026-12-11。**本文件只规划，不实施**。
> 排序原则：先修"事实层破口"，再修"通用性空白"，最后补"验证与体验"。
> 每一步都能单独验收，不要求一次性大改造；与 `CRITICAL_GAPS.md` 的 G1–G10 对应。

---

## 0. 依赖关系总览

```mermaid
graph LR
  G1["G1 外部事件落盘"] --> G3["G3 跨 World 编排"]
  G1 --> G9["G9 多进程隔离"]
  G2["G2 pause/checkpoint"] --> G9
  G3 --> G8["G8 完成判定"]
  G6["G6 生产 handler"] --> G4["G4 真实设备验证"]
  G7["G7 token 估算"] --> G10["G10 超时治理"]
  G5["G5 记忆更新"] --> G8
```

**关键依赖**：G1 是所有中台/设备事件的前置；G2 是长任务的前置；
G3 是"通用"的前置。三者互不依赖，可以并行，但都不能跳过。

---

## 阶段 P0-1：外部事件落盘（修 G1）

**做什么**

1. `InboxItem` 加结构化 `payload: dict`，`text` 降级为渲染结果（`inbox.py:29`）。
2. 新增 `SessionEventType.EXTERNAL_EVENT` + `ExternalEventData`（`core/session/events.py`）。
3. `Agent.inject()` 之前先 `log.external_event(...)`，再进队列；
   被 claim 时若已落盘则不重复写。
4. `api.py` 增加通用 `POST /events`（world 名 + 类型 + payload），核心只转发。
5. 唤醒路由：空闲会话收到事件 → 唤醒哪个 session（唯一必要的新核心原语）。

**不改**：loop、tool 协议、world 契约、prompt。

**验收**（见 `ACCEPTANCE_TEST_PLAN.md` A1）：灌事件 → 重启 → 事件仍在；
`grep` 核心里无 world 名。

**依赖**：无。**这是所有后续阶段的入口。**

---

## 阶段 P0-2：暂停与 checkpoint（修 G2）

**做什么**

1. 新增 `agent/paused` 事件 + `TurnEndReason`（或独立状态机，不污染七元闭集）。
2. checkpoint 内容：当前 step、已折叠上下文的边界 seq、在途工具调用三分类
   （未启动 / 已启动无结果 / 有结果——复用 `session/repair.py` 的判定）。
3. `POST /sessions/{id}/pause` 与 `/resume`；`Agent.status` 增加 PAUSED。
4. resume 时从 checkpoint 重建，而不是重新起一个 turn。

**关键点**：checkpoint 必须是**事件**，不是内存快照——否则重启后仍无法恢复。

**验收**（A2）：跑一个 3 步任务 → 第 2 步 pause → 重启进程 → resume →
第 3 步执行且旧事件不重复。

**依赖**：G1（暂停信号可能来自外部事件）。

---

## 阶段 P0-3：跨 World 编排（修 G3）

**做什么**

1. `WorldGroup` 增加"能力声明"：这个 world 能解决什么类型的问题、
   只读还是可写、需要什么前置观察（`/worlds` 已经能列，扩展字段即可）。
2. 新增跨 world 任务状态投影（来自 `todo/update` + `tool/*` 事件），
   不引入第二份可变状态。
3. 任务分发：把子任务拆给不同 world 的工具；runtime 跟踪每个子任务的
   tool_call_id → 结果映射。
4. 结果汇总节点：所有子任务完成后生成一条汇总事件，再让模型继续。
5. 失败补偿：某个 world 失败时，已成功的动作不回滚（物理世界不可回滚），
   但要显式标记"部分完成"。

**不改**：各 world 的 Protocol、工具实现、PromptBuilder。

**验收**（A3）：一条任务同时用 web 查资料 + 写本地文件 + 查 news，
三个 world 的子任务状态都能从日志投影出来，失败时有部分完成报告。

**依赖**：G1（外部状态变化要能进来）。

---

## 阶段 P1-1：记忆更新与遗忘（修 G5）

**做什么**

1. `MemoryStore` 加 `update(id, text, tags)` / `forget(id)`，都写成事件（跨会话一致）。
2. 暴露 `memory_update` / `memory_forget` 工具，危险等级 WRITE。
3. prompt 里提醒"用户纠正的事实用 memory_update，不要重复 write"。

**验收**（A4）：写入 → 更新 → 重启 → `memory_search` 只返回新版本；
forget 后不再进 system。

**依赖**：无，可与 P0 并行。

---

## 阶段 P1-2：把生产 handler 挂到三个 stage（修 G6）

**做什么**

1. 把路径监狱 / danger 判定前置到 `tools/pre-execute`，用一个真实 handler
   证明"改参在 policy 之前"。
2. 在 `tools/post-execute` 挂审计 handler（只 emit，不改值）。
3. `agent/pre-step` 挂一个预算 handler（示例：剩余步数不足时提醒模型收尾）。

**验收**（A5）：去掉测试里的假 handler 后，`tests/test_stages.py` 的等价行为
仍由生产 handler 提供；`bus.listener_count("tools/pre-execute") >= 1`。

**依赖**：无。

---

## 阶段 P1-3：token 估算与超时治理（修 G7 / G10）

**做什么**

1. `TokenMeter` 加事前估算（字符启发式 + 已发生 usage 锚点校正）。
2. 在 `_messages()` 后、发请求前判断：若估算超预算就先压缩，不等 400。
3. turn 级总时限 + LLM 请求级超时，超时写 `turn/end{error}` 并释放 resident 槽位。
4. 补"400 → force 压缩 → 重发"的集成测试。

**验收**（A6）：构造长历史，断言没有发生 CONTEXT_OVERFLOW 就先压缩；
卡住的假 adapter 在时限内被收尾。

**依赖**：无（但 G1 的事件会让压缩后的历史更完整）。

---

## 阶段 P1-4：真实设备契约验证（修 G4）

**做什么**

1. 把 `test_home_ha_live.py` / `test_live_provider.py` 的关键断言整理成
   **JSON fixture 回放**（真实的实体 id、亮度口径、usage 字段），进 CI。
2. Mobile 真机测试保留 `live` 标记，但在文档里明确"未验证"而不是默认看起来通过。
3. 给每个 world 加一张"已验证 / 未验证"状态表，随代码维护。

**验收**（A7）：CI 中跑 fixture 回放，覆盖 live 测试注释里点名的三类坑。

**依赖**：无。

---

## 阶段 P1-5：并发隔离与人工接管（修 G8 / G9）

**做什么**

1. 会话锁外置（文件或 Redis），支持多 worker。
2. `turn-stopping` 钩子：把"完成判定"从模型自报改成可插拔策略。
3. 接管流程：pause → 人修改 todo/goal → resume，不丢已执行副作用。

**验收**（A8）：两个进程并发发同一 session，只有一个跑；
goal 未完成时策略能阻止 turn 结束。

**依赖**：G1 + G2。

---

## 阶段 P2：体验与规模化

- 记忆语义检索（现在只有词重叠，`store.py:85`）。
- 工具按需发现（现在全量 schema 都发）。
- 把 `max_steps` 降级成 turn-stopping 默认策略（`ENGINE_GAP.md §5` 已判定可取）。
- Computer World 正式契约（当前只有 `__init__.py`）。

---

## 推荐的并行与串行组合

```
第 1 周：P0-1（G1）   ┐
         P1-1（G5）   ├─ 三条并行，互不依赖
         P1-2（G6）   ┘
第 2 周：P0-2（G2） ← 依赖 P0-1
         P1-3（G7/G10）
第 3 周：P0-3（G3） ← 依赖 P0-1、P0-2
         P1-4（G4）
第 4 周：P1-5（G8/G9） ← 依赖 P0-1、P0-2
```

**不要跳步**：先做跨 World 编排（G3）而不做外部事件落盘（G1），
会让"跨 world 状态"只能存在内存里，继续破"模型可见 ⟺ 已记录"。

---

## 不做的事（明确边界）

1. **不为了"通用"重构 World 契约**——Home/Mobile 接口形状不同是真实差异。
2. **不把 SessionLog 搬去中台**——那是 Agent 自己的事实层。
3. **不引入 Planner 类替代模型规划**——除非有真实证据表明模型规划失败率高。
4. **不为 live 测试造假**——缺设备就标 UNKNOWN。
5. **不修改 `MAP.md` 与既有报告**，除非用户明确要求。
