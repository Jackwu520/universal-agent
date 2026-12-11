# Universal Agent 可用性与能力成熟度审计

> 快照 2026-12-11。**只读审计**：未修改任何源码、配置、设备状态；未执行有副作用的真实任务。
> 全量逐项矩阵见 `CAPABILITY_MATRIX.md`；关键缺口见 `CRITICAL_GAPS.md`；
> 修复顺序见 `IMPLEMENTATION_ROADMAP.md`；验收标准见 `ACCEPTANCE_TEST_PLAN.md`。

---

## 0. 判定口径（严格执行）

| 状态 | 定义 |
|---|---|
| **VERIFIED** | 有**可追溯的真实测试或验收证据**（测试文件:测试名:行号） |
| **IMPLEMENTED** | 代码存在且可读，但缺少充分验证 |
| **PARTIAL** | 只实现了一部分语义 |
| **MISSING** | 代码中不存在该能力 |
| **UNKNOWN** | 证据不足，无法判断 |

四条禁令全程遵守：

1. 代码存在 **不** 直接判 VERIFIED；
2. Fake 测试通过 **不** 当作真实设备能力通过；
3. Open-AutoGLM / dsh 上游有的能力 **不** 当作本项目能力；
4. 没有证据一律 UNKNOWN，不猜。

**证据基线**：`tests/` 下 60 个测试文件、**1,026 个 pytest 用例**（AST/`--co` 统计），
另有两个 `pytest -m live` 组（`test_home_ha_live.py`、`test_live_provider.py`）默认不进 CI，
且无 token / 无 `.env` 时**整组 skip**——这两组不能算 VERIFIED。

---

## 1. 总体结论

> **当前 Universal Agent 是一个"引擎完整、闭环可用、但真实世界验证不足、长任务治理缺失"的单机智能体。**

它不是原型：事件日志、上下文压缩、取消、权限审批、工具流水线、六个世界、
跨会话记忆、CLI/HTTP/Desktop 三宿主都已实现且有测试。
一次"读文件 → 改文件 → 跑测试"的多步任务可以真正跑完（`tests/test_mock_world.py:240`），
工具失败、模型报错、取消、崩溃恢复都有对应测试。

但它也还不是"通用智能体"：

- **暂停 / 原地恢复不存在**；长任务只能取消重来；
- **外部事件不落盘**（`inbox.py` 是内存 deque），中台/设备告警推进来会丢；
- **记忆只能写和搜，不能改、不能删**；
- **跨 World 没有规划、分发、结果汇总**——多个世界只是"各自注册工具"，
  任务编排完全交给模型临场发挥；
- **真实设备能力基本未验证**：Mobile 真机、Home 真 HA/MQTT、真 provider 的测试
  要么标 `live` 默认跳过，要么 skipif 无设备。

### 成熟度分布（按 `CAPABILITY_MATRIX.md` 逐项统计）

| 范围 | V | I | P | M | U | 观察 |
|---|---:|---:|---:|---:|---:|---|
| Agent 基础能力 | 8 | 0 | 2 | 0 | 0 | 闭环完整，弱在自动规划与完成判定 |
| Agent Runtime | 6 | 0 | 5 | 1 | 0 | 暂停缺失、注入不落盘、并发隔离仅限单进程 |
| LLM | 5 | 1 | 2 | 0 | 0 | 协议层扎实；事前 token 估算缺 |
| Tool System | 9 | 1 | 0 | 0 | 0 | 最成熟的一层；插口无生产 handler |
| Session / Memory | 6 | 0 | 1 | 1 | 0 | 事实层最硬；记忆更新缺失 |
| Policy / Security | 6 | 0 | 2 | 0 | 0 | fail-closed 完整；人工接管流程不完整 |
| World（6 个） | 多数 V（契约/Fake） | — | 真实操作普遍 P | Computer 无契约 | 真机 U | 见 §4 |
| 跨 World | 0 | 0 | 4 | 3 | 0 | **最薄弱的一层** |

---

## 2. 回答任务书的十个重点问题

### Q1 当前 Agent 能否连续完成多步骤任务？

**能，VERIFIED。** `Agent._drive():514` 的 while 循环每步做一次 LLM + 工具，
`tests/test_agent_loop.py:200` `test_tool_call_round_trip` 验证往返，
`tests/test_mock_world.py:240` `test_same_agent_loop_runs_a_home_task` 真实跑了三步
（两次工具调用 + 最终回答）。步数上限由 `AgentConfig.max_steps` 控制，
到顶返回 BLOCKED（`tests/test_agent_loop.py:371`）。

### Q2 一个工具失败后，能否正确恢复？

**部分支持，VERIFIED（恢复机制）/ PARTIAL（决策质量）。**
- 工具异常归一成 `ToolOutcome`（`ToolExecutor._execute():468`），不崩循环（`tests/test_tools.py:328`）；
- `DriftDetector`（`drift.py:51`）检测同一错误重复三次并提醒模型，
  `tests/test_drift.py` 10 项验证；
- 压缩失败放弃而非遮蔽原文（`tests/test_compaction.py:227`）。
- **缺**：没有"失败后自动换工具 / 换参数 / 补偿"的决策层，能否恢复完全取决于模型。

### Q3 能否真正取消一个运行中的任务？

**能，VERIFIED。** `CancelToken`（`core/kernel/cancel.py:47`）+ HTTP `/cancel`（`api.py:569`）。
证据：`tests/test_agent_loop.py:301` 验证流中取消后半截消息仍落盘；
`tests/test_tools.py:312` 工具取消；`tests/test_kernel_cancel.py` 6 项（父子级联、幂等、可中断 sleep）；
`tests/test_inbound.py:160` 验证"取消过一次的令牌不污染下一轮"。

### Q4 能否在任务执行中接受用户的新指令？

**能，VERIFIED。** 两条队列：`steer`（唤醒，下一步生效）与 `inject`（不唤醒，
下一个已被接纳的 step 生效）。证据：`tests/test_agent_loop.py:338`、
`tests/test_inbound.py:65/88/105/139`。
**但**：`inbox.py:37-40` 是内存 deque，注入内容**不落盘**，崩溃后丢失——这是 P0。

### Q5 是否能独立判断工具执行成功与否？

**能，但判断在 World 层，VERIFIED（Fake/mock）/ PARTIAL（真实设备）。**
`ActionResult.status` 五态闭集（`tools/types.py:52`）；Home 的 `act():192` 执行前后校验状态，
区分 MISMATCH / UNREACHABLE / 已达成；Mobile 的 `verify.py` 做三轴判定。
`tests/test_mobile_verify.py` 69 项、`tests/test_mock_world.py` 12 项。
**但**：真实设备的判定口径只有 `pytest -m live` 覆盖，默认不进 CI。

### Q6 是否能安全执行高风险操作？

**能，VERIFIED。** `DangerLevel` 三级 + `Policy.check():108` + `ToolExecutor._ask():329`；
无 approver 的 ASK 按拒绝处理（fail-closed）；`home_lock_unlock` 每次都要确认；
路径监狱阻止越界（`tests/test_tools.py:112`）。
证据：`tests/test_policy.py` 8 项、`tests/test_tools.py:125/134/143`、
`tests/test_product.py:73-78`（审批事件顺序）、`tests/test_approval_memory.py` 6 项、
`tests/test_mobile_sensitive.py` 16 项。

### Q7 能否保存任务状态并在重启后恢复？

**能"续接会话"，VERIFIED；不能"原地恢复"，PARTIAL。**
`SessionLog.load():106` + `session/repair.py` 修复半开 turn，
`tests/test_session.py:60`、`tests/test_recovery.py:62/95/116` 验证重载一致。
压缩与裁剪都作为事件落盘，重放可复现（`tests/test_compaction.py`）。
**但**没有暂停点：重启后是从 turn 边界重新开始，不是从中断的那一步继续。

### Q8 是否存在多个 World 已经接入，但没有完整任务闭环的情况？

**是。** 六个 World 中 Web/Music/News 只有只读或半动作能力，
Computer World 目录里只有 `__init__.py`（实际操作走 builtin shell）。
更关键的是**跨 World 闭环 MISSING**：全仓 grep `cross.world` / `multi.world` /
`orchestrat` / `aggregate` / `synthesize` 均无命中。
多个世界只是把工具注册进同一个 `ToolRegistry`（`runtime.py:213-490`），
"先查网页再改文件再发通知"这类任务全靠模型自己串，runtime 不跟踪跨 world 状态。

### Q9 当前最影响实际可用性的五个问题？

1. **外部事件不落盘**（`inbox.py:37`）——任何外部推送（中台、设备告警、定时）都留不下，P0。
2. **没有暂停/原地恢复**——长任务只能取消重来，P0。
3. **跨 World 无规划与结果汇总**——"通用"主要体现在单 world 任务，P0。
4. **真实设备验证缺失**——真机/真 HA/真 provider 测试默认 skip 或标 live，能力声明与真实行为之间有信任缺口，P1。
5. **记忆不可更新/删除**——记错的事实会持续污染后续 prompt，P1。

（完整排序与依赖关系见 `CRITICAL_GAPS.md`。）

### Q10 是否存在代码已经实现但缺少测试的关键能力？

**存在，四处：**

| 能力 | 代码位置 | 测试现状 |
|---|---|---|
| 三个 waterfall stage 的**生产**接线 | `executor.py:199/264`、`agent.py:475` | 只有测试注册 handler；生产 handler 为 0（`CRITICAL_GAPS` G6） |
| `LlmRegistry.from_env()` 的非 OpenAI 兼容 provider | `registry.py:119` | 只有 `test_llm_registry.py` 4 项，`test_live_provider.py` 默认 skip |
| 桌面端完整装配 | `desktop.py:553` | `test_desktop.py` 12 项，但多为启动器行为，端到端会话 UNKNOWN |
| 上下文溢出后的强制压缩重试 | `agent.py::CONTEXT_OVERFLOW` 分支 | 静态代码确认，未见专门的 400→压缩→重发测试 |

---

## 3. 各层成熟度摘要

### 3.1 基础能力与 Agent Runtime：闭环已成立

最强证据链：`TestClient` 端到端审批（`test_product.py:54`）、
多轮与重启（`test_agent_loop.py:384`）、事件顺序（`test_plain_text_turn_event_sequence`）、
system 入院（`test_system_prompt_is_admitted_once_per_session`）。
**可以直接说"这个 Agent 能干活"**，不是 demo。

### 3.2 LLM 与 Tool：协议层扎实

7 种 chunk 折叠、usage 必须先于 finish、重试只在首 chunk 前、
工具参数校验、超时、取消、并发 fail-closed、结果五态——全部有测试。
`core/llm` 与 `agent/tools` 是本项目最经得起审的两层。

### 3.3 Session 与 Policy：不变量守得最好

seq 连续、未知事件 fail-closed、surface replace 区间校验、撕裂尾部截断、
审批事件顺序、授权记忆按 turn 清空——`test_session.py` / `test_recovery.py` /
`test_approval_memory.py` 构成很强的证据。
"模型可见 ⟺ 已记录"在**对话内部**已完整，**外部事件入口**仍是例外。

### 3.4 World：契约漂亮，真实行为证据不足

每个世界都有"契约 / fake / 真实现"三层，且分层测试禁止跨 world import。
但除 mock/fake 外，真机行为几乎都靠 `pytest -m live` 或 skipif。
**不能把 `test_mobile_caps.py` 93 项通过说成"手机世界可用"**——它们验证的是
Fake 与契约，不是 adb 真机。

### 3.5 跨 World：目前是空白

见 Q8。这是"通用智能体"与"带很多工具的 Agent"的分界线。

---

## 4. 证据强度说明

- 本报告所有 VERIFIED 判定都能定位到具体测试函数；没有用"应该有测试"来充数。
- 对 `IMPLEMENTED` 的能力（如三个 stage），明确写了"生产 handler 为 0"。
- 对 `UNKNOWN`（真机行为、桌面端装配、前端事件消费）没有给状态推断。
- 两个 live 测试组默认跳过，**不能计入 VERIFIED**；它们存在本身说明项目作者知道
  Fake 与真实的差距，这是诚实的做法。
- 本报告与 `docs/ROADMAP.md` / `docs/ENGINE_GAP.md` / `docs/agent_readiness/*` 之间
  若有表述差异，以**源码与测试**为准，差异已记录在 `CRITICAL_GAPS.md` §6。
