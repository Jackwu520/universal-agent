# 关键缺口：影响实际使用的部分

> 快照 2026-12-11。只列**真实影响可用性**的缺口，不把"dsh 有我们没有"当缺口。
> 每项给：代码位置、现状、影响、证据、建议优先级。
> 完整矩阵见 `CAPABILITY_MATRIX.md`，修复顺序见 `IMPLEMENTATION_ROADMAP.md`。

---

## G1 · 外部事件不落盘（P0）

- **位置**：`agent/runtime/inbox.py:29-40`（`InboxItem` 无 payload；两条 deque）；
  `api.py:621` `/inject` → `agent.py:251` `inject()`。
- **现状**：注入内容进内存 next-step 队列，下一 step 被 claim 后写成 `user_message`；
  **进队列那一刻没有事件**，进程崩溃即丢。全仓无 `external/event` 事件类型。
- **影响**：中台告警、设备上报、定时任务、审批结果都无法可靠推送。
  这是"Agent 独立运行 + 中台通过接口接入"的最低前提，也是不变量
  "模型可见 ⟺ 已记录"唯一破口。
- **证据**：`tests/test_inbound.py:65/88/139` 验证"不唤醒 / 留到下一步"，
  但没有任何测试覆盖"重启后注入仍在"。
- **缺失**：结构化 payload、`external/event` 落盘、唤醒路由（哪个会话）、
  重放时已消费/未消费状态。
- **优先级 P0**：其余中台能力都依赖它。

## G2 · 没有暂停 / 原地恢复（P0）

- **位置**：全仓 `grep -rn "def pause|def resume|PAUSED" src/universal_agent --include=*.py`
  除 `goal` 状态机外**无命中**；`Agent` 只有 `_running` 布尔。
- **现状**：能取消（`CancelToken` + `/cancel`），能重启续接
  （`SessionLog.load():106` + `repair.py`），但没有"挂起当前 step、稍后从原处继续"。
- **影响**：长任务（研究、大批量操作）不能跨进程/跨会话暂停；用户只能取消重来，
  已执行的副作用和已生成的中间结论都要重新推导。
- **证据**：`tests/test_recovery.py:62` 只验证"半开 turn 被 interrupted 收尾"，不是恢复执行。
- **缺失**：pause 事件 + checkpoint（当前 step、已折叠产物、工具在途状态）、resume 入口、
  API 端点。
- **优先级 P0**：这是"长任务管理"的硬门槛。

## G3 · 跨 World 没有规划 / 分发 / 汇总（P0）

- **位置**：`app/product/runtime.py:213-490` 只做工具注册；
  `grep -rn "cross.world|multi.world|orchestrat|aggregate|synthesize" src/` **无命中**。
- **现状**：六个 world 各自注册工具到同一个 `ToolRegistry`，模型凭 schema 自行选择。
  `WorldGroup`（`runtime.py:103`）只提供"列出来 / 开关"，无语义能力声明。
- **影响**："通用智能体"退化为"带很多工具的 Agent"；多 world 任务的进度、失败补偿、
  结果汇总全靠模型在上下文里自己记，长任务一定会丢。
- **证据**：`tests/test_worlds.py` 验证工具定义与隔离，无跨 world 编排测试。
- **缺失**：能力目录（每个 world 能解决什么）、任务分发器、跨 world 状态跟踪、
  结果汇总节点、失败补偿。
- **优先级 P0**：这是"通用"与"工具箱"的分界线。

## G4 · 真实设备行为验证不足（P1）

- **位置**：`tests/test_home_ha_live.py:20` `pytestmark = pytest.mark.live`（无 token 则 skip）；
  `tests/test_live_provider.py:20` 同上；`tests/test_esp32_light.py:53` `skipif`；
  `tests/test_home_mqtt.py:51` `skipif`。
- **现状**：Fake 与契约测试很扎实（mobile 系列 400+ 用例、home mock 12 项），
  但真实 HA / MQTT / adb / 真 provider 的行为只在 live 组，默认不进 CI。
- **影响**：能力声明（schema、危险等级、五态）与真实设备口径可能不一致。
  例如 HA 亮度 0-255 与百分比、实体 id 形状、`unavailable` 写法——
  这些恰恰是 live 测试的注释里点名的坑。
- **证据**：live 测试文件头自己写了"没有本地实例或没有 token 时整组跳过，不伪装通过"。
- **缺失**：CI 中可重复的真机契约验证（至少 JSON fixture 回放），或明确标注"未验证"。
- **优先级 P1**：不影响代码正确性，影响用户信任。

## G5 · 记忆只能写和搜，不能改、不能删（P1）

- **位置**：`agent/memory/store.py:132` `build_memory_tools()` 只注册
  `memory_write:157` 与 `memory_search:164`。
- **现状**：`MemoryStore` 内部也只提供 `remember / all / recent / search`，
  没有 update / forget / delete。
- **影响**：模型记错一件事（或用户纠正了它），错误事实会持续通过
  `MemorySource.contribute()` 进入后续每一轮 system，且无法清除。
- **证据**：`tests/test_extensions.py` 覆盖写入与检索，无更新/删除测试。
- **缺失**：`memory_update` / `memory_forget` 工具 + 事件化（跨会话一致）。
- **优先级 P1**。

## G6 · 三个 stage 插口通了，生产 handler 为零（P1）

- **位置**：`executor.py:199` / `:264`、`agent.py:475` 的 `waterfall` 调用；
  `grep -rn "\.on(EVENT_TOOL\|\.on(\"tools/" src/` 无命中。
- **现状**：`tests/test_stages.py` 7 项证明了改参、拒绝、屏蔽、零 step 全部可行，
  但生产装配里没有任何 handler 注册。
- **影响**：沙箱改参、MCP 前置策略、审计钩子都还没有落点；
  "可扩展"停留在 API 层，不是已生效能力。
- **证据**：`tests/test_stages.py` 全过；生产注册点为 0。
- **缺失**：至少把现有 `Policy` / 路径监狱接到 `tools/pre-execute`，
  用一个真实 handler 证明接线可用。
- **优先级 P1**（架构风险，不是当前功能故障）。

## G7 · 事前 token 估算缺失（P1）

- **位置**：`core/llm/meter.py:24-44`（`_pressure()` 只在有 context_window 时算，默认 None）；
  `agent.py::CONTEXT_OVERFLOW` 分支（400 后才强制压缩）。
- **现状**：本地用字符估算（`context.py::estimate_chars`），图片折算固定 8,000 字符；
  真超限时等网关 400，再 `force=True` 压缩重发一次。
- **影响**：每次溢出多付一次注定失败的请求；代码类内容 1 token≈3-4 字符时估算偏乐观。
- **证据**：`tests/test_context_budget.py` 15 项验证字符预算，
  未见"400 → 压缩 → 重发"的专门测试。
- **缺失**：启发式 token 估算 + usage 锚点校正；溢出重试的集成测试。
- **优先级 P1**。

## G8 · 任务完成判定依赖模型自报（P1）

- **位置**：`agent.py::_drive:514`（`if not calls: COMPLETED`）；
  `todo.py` / `goal.py` 工具；`DriftDetector` 只检测打转。
- **现状**：runtime 不知道"目标是否达成"，只看模型还调不调工具。
- **影响**：模型可能提前宣布完成（todo 未做完）或无限打磨（已完成仍继续）。
- **证据**：`tests/test_goal.py` 验证 goal 状态机，但没有"runtime 根据目标判定 turn 结束"的测试。
- **缺失**：完成判定策略（可挂 `agent/turn-stopping`），与 goal/todo 投影联动。
- **优先级 P1**。

## G9 · 并发任务隔离仅限单进程（P1）

- **位置**：`api.py` 会话锁；`state.residents:248` 是进程内 `OrderedDict`；
  Runtime 文档头写"一个 session 只跑一个 turn"是**约定**不是分布式保证。
- **现状**：单 worker 下靠锁与 resident 缓存；多 worker / 多进程部署时无共享锁。
- **影响**：两个请求可能同时跑同一会话，日志交错、授权记忆串扰。
- **证据**：`tests/test_inbound.py:118` 验证同进程两轮共享一个 resident log；多进程 UNKNOWN。
- **缺失**：外部锁或会话亲和（sticky routing）。
- **优先级 P1**（仅当计划多 worker 部署时才升级为 P0）。

## G10 · turn 级 / LLM 请求级超时未见（P1）

- **位置**：工具超时在 `ToolExecutor._guard`；shell 超时转后台
  （`tests/test_tools.py:236`）；`RetryPolicy` 无总时限。
- **现状**：工具层有超时，但一次 LLM 流或整个 turn 没有硬超时；
  网关不返回时只能靠用户取消。
- **影响**："卡住"的会话会一直占用 resident 槽位。
- **证据**：全仓未找到 turn 级 timeout 配置；UNKNOWN 而非 MISSING（可能有上游网关超时）。
- **缺失**：turn 总时限 + 超时事件 + 自动收尾。
- **优先级 P1**。

---

## 已实现但容易误判为缺口的项（不要修）

| 项 | 为什么不是缺口 |
|---|---|
| `Agent` 没有独立 Planner 类 | 规划由模型写 todo/goal 完成，是设计选择（`prompt.py::RULES`、`builtin/todo.py`） |
| `SessionLog` 存在本地 | 这是 Agent 自己的事实层，不是控制中台数据库 |
| `WorldStore` 接口形状不统一 | `HomeStore` 同步 observe、`MobileStore` async observe 是刻意差异（注释在 `mobile/caps.py:7-17`） |
| `max_steps` 硬编码 | 在没有 turn-stopping 钩子前是唯一防死循环手段；`ENGINE_GAP.md §5` 已判定"有意不同" |
| live 测试默认跳过 | 是诚实标注而非缺陷；比假装通过好 |

---

## 与已有文档的差异（记录，不修改）

| 已有文档 | 本次核对结果 |
|---|---|
| `docs/ROADMAP.md:34` 称不变量 2 没守住 | **仍成立但含义变了**：`inject` 已在 API + Agent 层实现（`agent.py:251`、`api.py:621`），仍不落盘；差距在"外部事件入口"而非"用户插话" |
| `docs/ENGINE_GAP.md` §2.1/2.3 | 已修复并提交，本次审计按修复后代码判定 |
| `docs/code_knowledge/AGENT_ARCHITECTURE_AUDIT.md` §5 | 当时写 `inject` 部分实现；本次补充了 `residents` / `rebind` 常驻路径 |
| `docs/MAP.md` | 未登记工作区新增的 `status/inject/rebind/_run_turn` 与 `tests/test_inbound.py`；**不自行修改** |
