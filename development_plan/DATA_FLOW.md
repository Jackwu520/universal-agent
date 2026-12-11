# 数据流（源码核实）

> 快照 2026-12-11。回答"一条信息从哪里来、经过谁、落到哪里、谁能看到"。
> **两类事件严格分开**：`core/session` 的**事实事件**（append-only 落盘）vs `TypedEventBus` 的**广播事件**（可丢，给 UI/拦截链）。

---

## 1. 主数据流：一次请求的全生命周期

```
用户输入 / 外部事件
   │
   ├─(HTTP /steer /inject)──> SteeringInbox（内存 deque）  ← G1：不落盘
   │
   ▼
InboxItem(text) ──claim_turn/claim_step──> Agent._run_turn / _drive
   │
   │ ① 落事实
   ├──> SessionLog.user_message(text) ──append──> JsonlStore 内存缓冲
   │                                              │
   │ ② 装配上下文（纯函数重放）                    └─flush(durable)──> .ua/sessions/<id>/events.jsonl
   ├──> fold_surface_nodes(events) ──> [(seq, Message)]
   │        ├─ system 单例固定队首（不看 shadowed）
   │        └─ 应用 SurfaceReplace 遮蔽区间（压缩/裁剪）
   ├──> ContextBuilder.build(nodes) ──> BuiltContext(messages, dropped_seqs...)
   │        └─ 有裁剪 → log.context_trimmed() → 再折一次
   │
   │ ③ 调模型
   ├──> LlmRegistry.build_request(spec, messages, tool_specs, session_id)
   ├──> stream_with_retry(opener) ──> OpenAiCompatAdapter.stream ──> SSE ──> StreamChunk×7
   │        └─ 每 chunk: bus.emit("agent/chunk")  [广播，不落盘]
   ├──> fold_chunks(chunks) ──> AssistantMessage + FinishReason + Usage
   │
   │ ④ 落事实 + 判完成
   ├──> log.assistant_message(message, usage, model)
   └──> 无 tool_calls ? COMPLETED : _run_tools()
                │
                │ 先落盘再执行
                ├──> log.tool_call + log.tool_start + flush(durable=True)
                ├──> ToolExecutor.run_batch → run():
                │       参数校验 → waterfall("tools/pre-execute")[可改参]
                │       → Policy.check(改后的参数) → Approver(ask)
                │       → _execute(副作用) → waterfall("tools/post-execute")
                │       → spill(超长) → ToolRun
                ├──> log.tool_result(message, code, value, action, arguments)
                └──> bus.emit("agent/tool-finish")  [广播]
   │
   ▼
log.turn_end(reason, error, cancel_cause) + flush(durable) + bus.emit(EVENT_TURN_END)
   │
   ▼
TurnResult → HTTP dict / SSE 帧 / CLI 输出
```

---

## 2. 事实流（持久化，唯一可信）

### 2.1 写入路径

- **唯一写入口**：`SessionLog.append(event_type, data, surface, source_event_seqs)`（log.py:134）。所有 `user_message` / `assistant_message` / `tool_*` / `turn_*` / `step_*` / `compaction` / `context_trimmed` / `approval_*` / `goal_change` / `todo_update` / `llm_retry` 都经它。
- **缓冲与落盘分离**：`SessionStore.append` 只入内存缓冲；`flush(durable=False/True)` 决定何时 fsync（`JsonlStore._write_sync`，store.py:122）。durable 点：turn 边界、工具执行前、压缩后。
- **事件信封**：`SessionEvent`（events.py:93）= seq + type + data + surface op；类型闭集 `SessionEventType`（events.py:39）；未知事件 fail-closed。
- **JSONL 是唯一事实**：`JsonlStore.load` 从文件重建；索引是派生的，删掉也能重建。
- **Blob 内容寻址**：大内容进 `BlobStore`（store.py:254），事件只存 sha256 引用（D-011）。

### 2.2 读取 / 重放路径

```
events.jsonl ──load──> SessionEvent[]
   ├─ fold_surface(events) ──> list[Message]                （对话视图）
   ├─ fold_surface_nodes(events) ──> [(seq, Message)]        （带身份，给 ContextBuilder/Compactor）
   ├─ ProjectionRegistry.compute_all(events) ──> dict       （title/status/usage/todo/goal，给 UI/API）
   ├─ SessionMetrics.from_events(events) ──> 用量
   ├─ fold_goal(events) / latest_todos(events) ──> 当前目标/计划
   └─ plan_repair(events) / repair(log) ──> 半开 turn 收尾（幂等）
```

**不变量**："模型可见 ⟺ 已记录"。任何让模型少看到东西的动作必须是追加的 surface 事件（压缩 = `compaction` + `surface.replace`；裁剪 = `context/trimmed` + `surface.replace`），不能就地删历史。唯一破口：`inject` 入内存队列不落盘（G1）。

### 2.3 Surface 遮蔽规则（`surface.py:42-84`）

- system 单例、固定队首、**不看 shadowed**（否则压缩会遮掉规则）。
- `SurfaceReplace` 记录被遮蔽区间 `[start_seq, end_seq]` 与 `source_event_seqs`（可追溯原文）。
- 代替者（摘要/裁剪说明）输出在**区间起点**而不是自身 seq——重放顺序才正确（D-030）。
- `fold_surface_detailed` / `_shadowed` 集中做区间校验：撕裂尾部截断，中间损坏拒绝。

---

## 3. 广播流（不落盘，可丢）

| 事件（`agent/runtime/events.py`） | 触发点 | 消费者 |
|---|---|---|
| `TurnStarted` / `TurnFinished` | `_run_turn` 前后 | SSE（api.py）、CLI 渲染 |
| `StepStarted` | `_drive` 每步 | UI 进度 |
| `ChunkEmitted` | 每个 StreamChunk | SSE `agent/chunk`、CLI `ChunkHandler` 实时打印 |
| `AssistantEmitted` | fold 后 | UI 消息气泡 |
| `ToolStarted` / `ToolFinished` | `_run_tools` | 工具卡片、审批卡 |
| `Compacted` | 压缩完成 | UI 提示（事实在 `compaction` 事件里） |
| `DriftNoticed` | 漂移检测 | UI 提示（提醒文本进下一步 system，**不落盘**） |
| `NoticeRaised` | 命令结果/提示 | UI 通知 |

**拦截链（waterfall，可改值/拒绝，非广播）**：
- `tools/pre-execute`：`ToolCallStage.arguments` 是"作数的参数"，改写后重新校验，Policy 判的是改写后的值。
- `tools/post-execute`：`ToolResultStage` 可屏蔽/替换；handler 崩溃按原样返回（副作用已发生）。
- `agent/pre-step`：`StepGate`；拒绝则 `step/start` 不写、`steps=0`、LLM 一次不调。

---

## 4. 副作用流（真实世界）

```
ToolDefinition.handler(ctx, args)
   │
   ├─ 文件/shell 类 ──> LocalExecution / Workspace.resolve（路径监狱）
   │                      ├─ read_text / write_text / list_dir / glob
   │                      └─ start(command) ──> ExecHandle ──> ExecRegistry（可回头读/杀）
   │
   ├─ Home ──> HomeStore 实现（Mock / MqttHomeStore / HaHomeStore）
   │             publish/请求 ──> 等状态回话 ──> Entity ──> _success/_mismatch
   │
   ├─ Mobile ──> MobileStore 实现（AdbMobileStore / FakeMobileStore）
   │             observe() 前置 → sensitive 拦截 → tap/input/swipe/launch/open_uri
   │             → observe() 后置 → verify.* 三轴判定 → ActionResult(五态) + 证据
   │
   └─ Web/Music/News ──> Seam._pick(capability) ──> provider（http/kugou/rss/fake）
                          → 无 provider 不注册工具（模型看不到就不会声称能做）
```

**关键**：副作用只从 `core/execution` 或 World store 出去；`tools` 不知道是本地、容器还是远端。权限检查（`Policy.check`）在副作用之前、与模型决策无关。

---

## 5. 用户输入分流（`SteeringInbox`，inbox.py:37）

| 方法 | 队列 | 唤醒 | 生效时机 | 落盘 |
|---|---|---|---|---|
| `send` | `NEXT_TURN` | 是 | 下一轮开始 | 落（`_run_turn` 写 user_message） |
| `steer` | `NEXT_STEP` | 是 | 下一步边界 | 落（`_drive` claim 后写） |
| `inject` | `NEXT_STEP` | **否** | 下一个已被接纳的 step | **否（G1）** |

`return_items` 保证写日志失败时把输入放回队首，不丢用户的话。

---

## 6. 配置与密钥流

- `Settings.load`（config.py:228）：`.env` + 进程环境覆盖（D-009）；`UA_WORKSPACES` 白名单、`UA_HOME_WORLD`、`UA_MOBILE_WORLD`、`UA_LLM_*`。
- `Runtime.settings_view`（runtime.py:531）：**密钥只回掩码**，完整 key 不进 HTTP 响应与日志。
- `Runtime._llm_env`（runtime.py:521）：文件配置 + 进程环境显式覆盖；`reload_llm` 按当前 `.env` 重建 provider，Agent 每条消息新建，下一轮生效。
- 世界开关状态写 `<data_dir>/worlds.json`；写失败只记日志（不让点击变 500）。
- 桌面端口写 `<data_dir>/port`；`forget_port` 只删自己写的那份。

---

## 7. 跨会话记忆流

```
memory_write(text, tags) ──> MemoryStore.remember ──> JSONL 追加（进程重启仍在）
                                    │
每轮 system ──> MemorySource.contribute() ──> 取 recent(4) / max_chars=2000 ──> SourceBlock
                                    │
memory_search(query) ──> tokenize + 词重叠打分 ──> 最近 N 条
```
缺口：无 update / forget（G5），记错的事实会持续污染每一轮 prompt。

---

## 8. 待补数据流（候选设计，未实现）

| 流 | 当前 | 候选目标 | 阶段 |
|---|---|---|---|
| 外部事件 | 内存 deque，崩溃丢 | `external/event` 落盘 + `EventSource` 唤醒路由（按 session_id，不按 world 名） | P5 |
| Pause/Resume | 无 checkpoint | `agent/paused` + checkpoint 事件（step / 边界 seq / 在途工具三分类） | P5 |
| 跨 World 汇总 | 只有 last tool result 在上下文 | 汇总事件（三路结果摘要）+ 部分完成标记 | P4 |
| 事前 token 估算 | 字符估算 + 400 后压缩 | 启发式 token 估算 + usage 锚点校正，发请求前先压 | P1 |
| 生产 stage handler | 注册点 0 | 至少挂 1 个真实 handler 证明接线可用 | P1 |
