# 能力成熟度矩阵

> 快照 2026-12-11。**只读审计**。判定口径见 `AGENT_READINESS_REPORT.md` §0。
>
> 证据来源只认两类：**源码位置**（文件:类:方法:行）与**可追溯测试**（文件:测试名:行）。
> 代码存在 ≠ VERIFIED；Fake 测试通过 ≠ 真实设备能力通过；无证据写 UNKNOWN。
>
> 状态缩写：`V`=VERIFIED · `I`=IMPLEMENTED · `P`=PARTIAL · `M`=MISSING · `U`=UNKNOWN

---

## 1. Agent 基础能力

| 能力名称 | 状态 | 代码位置 | 实现情况 | 验收证据 | 缺失内容 | 影响 | 优先级 |
|---|---|---|---|---|---|---|---|
| 用户任务理解 | V | `agent/runtime/prompt.py::RULES:27`；`agents_md.py:39` | 规则 + 项目约定进 system | `tests/test_agent_loop.py:171` `test_request_and_log_agree_on_the_system_prompt`；`:186` `test_request_contains_system_prompt_and_tools` | 无独立意图分类层（由模型承担） | — | — |
| 多轮对话 | V | `agent/runtime/agent.py::run_turn:312`、`_run_turn:331` | turn 边界 + 日志连续 seq | `tests/test_agent_loop.py:384` `test_multi_turn_and_resume`；`tests/test_inbound.py:118` | — | — | — |
| 多步骤任务 | V | `agent.py::_drive:514`（while 步循环） | 一步 LLM + 工具后继续下一步 | `tests/test_agent_loop.py:200` `test_tool_call_round_trip`；`tests/test_mock_world.py:240` 三步家居任务 | — | — | — |
| 任务拆解 | P | `agent/tools/builtin/todo.py`；`goal.py` | 提供 `todo_write` / `update_goal` 工具，模型自己写计划 | `tests/test_todo.py:40,114`；`tests/test_goal.py:48,118` | 无自动拆解；拆解质量完全依赖模型 | 复杂任务可能不做计划就动手 | P1 |
| 工具选择 | V | `agent.py::_tool_specs:500`；`ToolRegistry.schemas()` | schema 列表交给模型选 | `tests/test_agent_loop.py:416` `test_request_tools_are_sorted_and_stable` | — | — | — |
| 多工具连续调用 | V | `ToolExecutor.run_batch:303`；`agent.py::_run_tools:700` | 同批并发或串行，批后继续下一步 | `tests/test_tools.py:345` `test_parallel_only_when_all_safe`；`:377` | — | — | — |
| 工具结果理解 | V | `ToolOutcome` / `ActionResult`（`tools/types.py:52,91`） | 文本 + 结构化值 + 五态动作结论 | `tests/test_tools.py:78`；`tests/test_agent_loop.py:200` | — | — | — |
| 任务完成判断 | V | `agent.py::_drive:514`（无 tool_calls → COMPLETED） | 模型决定是否继续调用工具；runtime 只看 tool_calls | `tests/test_agent_loop.py:121` `test_plain_text_turn_event_sequence` | 无独立"目标达成"判定器；`goal` 状态靠模型自己 update | 模型可能提前宣布完成 | P1 |
| 最终结果反馈 | V | `api.py::send_message:451` / `stream:475`；`cli.py::main:345` | 返回 `TurnResult` + SSE 推流 | `tests/test_api_ui.py`；`tests/test_desktop.py` | — | — | — |

---

## 2. Agent Runtime

| 能力名称 | 状态 | 代码位置 | 实现情况 | 验收证据 | 缺失内容 | 影响 | 优先级 |
|---|---|---|---|---|---|---|---|
| Agent Loop | V | `agent.py::_drive:514` | turn/step 双层循环 | `tests/test_agent_loop.py` 16 项 | — | — | — |
| 最大步数控制 | V | `AgentConfig.max_steps:24`；`_drive` while 条件 | 到顶返回 BLOCKED | `tests/test_agent_loop.py:371` `test_step_budget_blocks_turn` | dsh 用 turn-stopping 策略插件，我们是硬上限 | 无法按任务类型动态给预算 | P2 |
| 超时处理 | P | `ToolExecutor._guard`；`LocalExecution` 子进程超时；`config.shell_max_output_chars` | 工具级超时；shell 超时转后台 | `tests/test_tools.py:236` `test_shell_timeout_promotes_to_background` | **turn 级 / LLM 请求级超时未见** | 卡住的模型调用可能无限等 | P1 |
| 取消任务 | V | `CancelToken`；`api.py::cancel:569`；`agent.py::run_turn:312` | 流中取消 + 半截消息落盘 + 令牌一次性处理 | `tests/test_agent_loop.py:301` `test_cancel_mid_stream_persists_partial_message`；`tests/test_tools.py:312` `test_shell_cancel`；`tests/test_inbound.py:160` | — | — | — |
| 暂停任务 | M | 全仓搜索 `def pause` 无命中（goal 的 pause 不算） | 无 | 无 | 整个能力 | 长任务只能取消，不能挂起后续跑 | P1 |
| 恢复任务 | P | `SessionLog.load`；`session/repair.py`；`run_turn` 从日志恢复 system | 进程重启后可续接；崩溃后 repair 收尾半开 turn | `tests/test_recovery.py:62,95,116`；`tests/test_agent_loop.py:384` | 不是"暂停后原地恢复"，是"重启后重新起一轮" | 中断点语义丢失 | P1 |
| 长任务管理 | P | `jobs.py`；`ExecRegistry`；`goal` | 会话内后台任务 + 长目标 | `tests/test_tools.py:259,296`；`tests/test_goal.py` | 无跨会话任务队列、无进度持久化到中台 | 进程退出后后台任务结束 | P2 |
| 异常恢复 | P | `session/repair.py`；`_drive` except 兜底；`Compactor` 失败放弃 | 半开 turn 修复；未知异常收尾；压缩失败跳过 | `tests/test_recovery.py` 7 项；`tests/test_compaction.py:227` | 无"工具失败后自动换策略"的决策层 | 靠模型自己重试 | P1 |
| 中途用户插话 | V | `SteeringInbox`；`Agent.steer:249` / `inject:251`；`api.py:601,621` | next-turn / next-step 两队列；inject 不唤醒 | `tests/test_agent_loop.py:338`；`tests/test_inbound.py:65,88,139` | **inject 不落盘**（`inbox.py:37`） | 进程崩溃后注入内容丢失 | P0 |
| 上下文压缩 | V | `Compactor.plan:134` / `summarize:206` | 摘要 + `SurfaceReplace` 遮蔽，失败放弃 | `tests/test_compaction.py` 11 项 | 压缩由本地字符估算触发，不是 token 精确 | 可能多付一次 400 请求 | P1 |
| 并发任务隔离 | P | 会话锁（`api.py`）；每 session 一个 Agent 约束；子代理独立 log | 同 session 串行；子代理日志隔离 | `tests/test_subagent.py` 4 项；`tests/test_inbound.py:118` | `residents` 是进程内 OrderedDict，多进程无共享锁 | 多 worker 部署会双跑同一会话 | P1 |

---

## 3. LLM 能力

| 能力名称 | 状态 | 代码位置 | 实现情况 | 验收证据 | 缺失内容 | 影响 | 优先级 |
|---|---|---|---|---|---|---|---|
| 多模型接入 | I | `LlmRegistry.from_env:119` / `register:45`；一个 OpenAI 兼容适配器 | 通过 env 切 provider/model | `tests/test_llm_registry.py` 4 项；`test_openai_compat.py` 26 项 | 实际只验证了 OpenAI 兼容协议；其它厂商线路 UNKNOWN | 换 provider 可能踩 unknown 格式 | P2 |
| 流式输出 | V | `core/llm/fold.py`；`stream_with_retry`；SSE `emit("agent/chunk")` | 7 种 chunk → 消息 | `tests/test_llm_fold.py` 13 项；`test_api_ui.py` | — | — | — |
| 模型错误处理 | V | `fold_chunks` finish=error；`_drive` ERROR 收尾 | 不崩循环，落 turn/end | `tests/test_agent_loop.py:355` `test_llm_error_ends_turn_without_crashing` | — | — | — |
| 重试策略 | V | `core/llm/retry.py::stream_with_retry` | 首个 chunk 前重试；之后不重试；落 `llm/retry` | `tests/test_llm_retry.py` 5 项 | 重试只包 LLM 流；工具无内置重试（靠模型自己） | — | — |
| 工具调用解析 | V | `fold.py` tool-call-delta 折叠；`ToolExecutor` 解析 | 完整 JSON；截断调用丢弃 | `tests/test_llm_fold.py`；`test_tools.py:85` | — | — | — |
| 上下文限制 | P | `ContextBuilder(max_chars)`；`openai_compat.py:339` 映射 CONTEXT_OVERFLOW | 本地字符估算 + 400 后强制压缩重试 | `tests/test_context_budget.py` 15 项；`tests/test_llm_meter.py:25` | 无事前 token 精确估算（TokenMeter 只事后记账） | 溢出后多花一次请求 | P1 |
| Token 统计 | V | `core/llm/meter.py`；usage 落 assistant 事件 | input/cacheRead/cacheWrite 互斥 | `tests/test_llm_meter.py` 3 项；`test_session.py:192` 投影 | `contextPressure` 投影需要 context_window 配置，默认 None | 成本/压力看不见 | P2 |

---

## 4. Tool System

| 能力名称 | 状态 | 代码位置 | 实现情况 | 验收证据 | 缺失内容 | 影响 | 优先级 |
|---|---|---|---|---|---|---|---|
| 工具注册 | V | `ToolRegistry:35`；`register/extend/subset/schemas` | 注册表 + 去重 | `tests/test_tools.py:398,404` | — | — | — |
| 工具发现 | V | `ToolRegistry.schemas()` → `_tool_specs():500` | 每次请求带 schema；source 可收窄 | `tests/test_agent_loop.py:416`；`test_tools.py:425` | 无动态按需发现（全量 schema 都发） | 工具多时 token 成本高 | P2 |
| 参数校验 | V | `ToolExecutor.run:131` pydantic 校验 | 非法参数回结果不抛异常 | `tests/test_tools.py:78,85`；`test_stages.py:151` | — | — | — |
| 工具调用 | V | `ToolExecutor.run:131` | handler(ctx,args) | `tests/test_tools.py:94` | — | — | — |
| 权限检查 | V | `Policy.check`（`core/policy/permission.py:108`） | allow/deny/ask；无 approver fail-closed | `tests/test_policy.py` 8 项；`test_agent_loop.py:274,289` | — | — | — |
| 执行结果标准化 | V | `ToolOutcome` / `ActionResult` 五态 | 文本 + value + action + images/widgets | `tests/test_tools.py`；`test_mock_world.py` | — | — | — |
| 超时与取消 | V | `_guard`；`CancelToken` | 工具超时 + 取消优先 | `tests/test_tools.py:236,312` | — | — | — |
| 工具失败处理 | V | `_execute` 归一错误；drift 防重复 | 异常变结果；三次同错提醒 | `tests/test_tools.py:328`；`tests/test_drift.py` 10 项 | 无自动替代工具选择 | 依赖模型改方法 | P2 |
| 工具组合使用 | V | `run_batch` + step 循环 | 同批并发 + 跨步连续 | `tests/test_tools.py:345,377` | — | — | — |
| 执行前/后拦截 | I | `ToolExecutor._pre_execute:199` / `_post_execute:264` | 支持改参、拒绝、屏蔽、替换 | `tests/test_stages.py` 7 项 | **生产代码无任何 handler 注册**（只有测试） | 插口通了但没人用 | P1 |

---

## 5. Session / Memory

| 能力名称 | 状态 | 代码位置 | 实现情况 | 验收证据 | 缺失内容 | 影响 | 优先级 |
|---|---|---|---|---|---|---|---|
| 会话持久化 | V | `JsonlStore`；`SessionLog.append:134` / `flush:155` | append-only JSONL，seq 连续 | `tests/test_session.py:40,49,77,94,111` | — | — | — |
| 会话恢复 | V | `SessionLog.load:106`；`repair.py` | 重载后 surface 一致；半开 turn 修复 | `tests/test_session.py:60`；`test_recovery.py` | — | — | — |
| 上下文构建 | V | `ContextBuilder.build:148` | 纯函数 + 显式 dropped_seqs | `tests/test_runtime_extras.py`；`test_context_budget.py` | — | — | — |
| 上下文压缩 | V | `Compactor` + `context/trimmed` | 两种遮蔽都记账 | `tests/test_compaction.py` 11 项 | — | — | — |
| 跨会话记忆 | V | `MemoryStore`（`agent/memory/store.py`）；`memory_write` 工具 | JSONL 追加，进程重启仍在 | `tests/test_extensions.py` 22 项 | — | — | — |
| 记忆检索 | V | `MemoryStore.search:85`（词重叠打分）；`memory_search` 工具 | 关键词检索 | `tests/test_extensions.py` | 无语义检索 | 换种说法就找不到 | P2 |
| 记忆更新 | M | `build_memory_tools:132` 只暴露 write/search | 无 update / forget / 删除工具 | 无 | 记错的事实无法纠正或删除 | 错误记忆会反复污染 prompt | P1 |
| 数据一致性 | V | seq 连续校验；未知事件 fail-closed；surface replace 区间校验 | 撕裂尾部截断、中间损坏拒绝 | `tests/test_session.py:94,111,134,178` | — | — | — |

---

## 6. Policy / Security

| 能力名称 | 状态 | 代码位置 | 实现情况 | 验收证据 | 缺失内容 | 影响 | 优先级 |
|---|---|---|---|---|---|---|---|
| 风险等级 | V | `DangerLevel`（core/policy/permission.py）；`ToolDefinition.danger` | 读/写/破坏三级 | `tests/test_policy.py`；`test_tools.py:143` | — | — | — |
| 操作审批 | V | `Policy.check` → `ToolExecutor._ask:329` | ask 走 Approver，支持 UI 审批 | `tests/test_tools.py:125,134`；`test_product.py:54` | — | — | — |
| 敏感操作拦截 | V | `home_lock_unlock` always_confirm；mobile sensitive 模块 | 开锁每次确认 | `tests/test_mobile_sensitive.py` 16 项；`test_home_*.py` | — | — | — |
| 未授权操作阻止 | V | 无 approver → deny；read-only 模式；路径监狱 | fail-closed | `tests/test_agent_loop.py:289`；`tests/test_tools.py:112,118` | — | — | — |
| 人工接管 | P | `CancelToken` + `/cancel` + `/steer` + approval UI | 能停、能插话、能审批 | `tests/test_inbound.py:105`；`test_api_ui.py` | 无"暂停并把控制权交还给人再恢复"的完整流程 | 接管只能靠取消重来 | P1 |
| 失败后安全停止 | V | `_drive` 异常收尾；`_execute` 错误归一；approver 异常 deny | 所有路径落 turn/end | `tests/test_agent_loop.py:355`；`test_tools.py:328` | — | — | — |
| 审批结果记录 | V | `approval_asked` / `approval_decided` 事件 | 落盘 + 顺序校验 | `tests/test_product.py:73-78`；`test_approval_memory.py` 6 项 | — | — | — |

---

## 7. World（逐世界）

### 7.1 Mobile

| 能力名称 | 状态 | 代码位置 | 证据 | 说明 |
|---|---|---|---|---|
| 能力声明 / Provider / Tool | V | `mobile/caps.py:124` `MobileStore` Protocol；`build_mobile_tools:1505`；`fake.py:646` | `tests/test_mobile_wiring.py` 15 项；`test_mobile_caps.py` 93 项 | M0 只读三件套 + 输入/滚动/启动等 |
| 环境状态读取 | V | `adb.py::observe`；`dump.py`；`fake.py` | `tests/test_mobile_dump.py` 13 项 | 现场抓层级，不读缓存 |
| 真实操作 | P | `adb.py` 真机命令；`test_mobile_adb.py` 83 项多为 mock | `tests/test_mobile_adb.py` | **真实 adb 设备未验证**（`test_esp32_light.py` 明确 skipif） |
| 执行结果验证 | V | `mobile/verify.py`；`caps.py::_action_outcome:1234` | `tests/test_mobile_verify.py` 69 项 | 三轴判定（送达/位移/达成） |
| 异常处理 | V | `ActionStatus` 五态 | `tests/test_mobile_*.py` 大量 | — |
| Fake 与真实一致性 | P | `fake.py` vs `adb.py` | `test_mobile_wiring.py` | 行为契约一致，真实设备行为 UNKNOWN |

### 7.2 Home

| 能力名称 | 状态 | 代码位置 | 证据 | 说明 |
|---|---|---|---|---|
| 能力声明 / Provider / Tool | V | `home/caps.py:44` `HomeStore`；`build_home_tools:184`；`mock.py:157`；`mqtt.py:83`；`ha.py:69` | `tests/test_mock_world.py` 12 项；`test_home_mqtt.py` 9 项 | mock / MQTT / HA 三实现 |
| 环境状态读取 | V | `HomeStore.observe` | `tests/test_home_ha.py` 12 项（假 transport） | — |
| 真实操作 | P | `HaHomeStore` / `MqttHomeStore`；`test_home_ha_live.py` 标 `pytest.mark.live` | live 测试在无 token 时 skip | **真机/真 HA 未验证** |
| 执行结果验证 | V | `home/caps.py::act:192`（可达/已达成/MISMATCH） | `tests/test_mock_world.py:240` | — |
| Fake 与真实一致性 | P | mock vs mqtt vs ha | 单测验证映射逻辑 | 真实实体 id 口径只有 live 测试覆盖，**默认不进 CI** |

### 7.3 Web / Music / News

| World | 能力声明 | Provider | Tool | 状态读取 | 真实操作 | 结果验证 | 证据 |
|---|---|---|---|---|---|---|---|
| Web | V `web/seam.py:38,57` | V `providers/http.py` | V `tools.py:80` | V fetch/search | P 真网 UNKNOWN | V 截断/错误 | `test_web_seam.py`, `test_web_http_provider.py`, `test_web_fetch_tool.py` |
| Music | V `music/seam.py:71` | V `kugou.py`/`fake.py` | V `tools.py:155` | V 窗口标题 | P 真播放器 UNKNOWN | V | `test_music.py` 31 项 |
| News | V `news/seam.py:56` | V `rss.py`/`fake.py` | V `tools.py:143` | V RSS | P 真源 UNKNOWN | V | `test_news.py` 38 项 |
| Computer | U | `app/worlds/computer/` 只有 `__init__.py` | 由 builtin shell + `core/execution/local.py` 承担 | V（文件/shell） | V（本地执行） | P | `tests/test_tools.py`；**无 world 级契约** |

### 7.4 跨 World 能力

| 能力名称 | 状态 | 代码位置 | 缺失内容 | 影响 | 优先级 |
|---|---|---|---|---|---|
| World 能力发现 | P | `WorldGroup`（`runtime.py:103`）；`/worlds`（`api.py:344`） | 只能列/开关工具组，无语义能力协商 | 模型看不到"这个 world 能解决什么类型问题" | P2 |
| 多 World 任务规划 | M | 全仓 grep `cross.world`/`multi.world`/`orchestrat` 无命中 | 无跨 world 规划器 | 复杂任务要自己拆 | P1 |
| 任务分发 | M | 同上 | 无 | — | P1 |
| 执行状态跟踪 | P | `todo` + `goal` + projection | 单会话线性，非跨 world | — | P2 |
| 事件协调 | P | `TypedEventBus` 广播 | 无跨 world 事件总线契约 | — | P2 |
| 跨 World 结果汇总 | M | grep `aggregate`/`synthesize` 无命中 | 无 | 多 world 结果靠模型自己读 | P1 |
| 失败恢复 | P | `DriftDetector` + 模型重试 | 无跨 world 补偿事务 | — | P2 |

---

## 8. 判定口径说明

- **VERIFIED 的例子**：`test_cancel_mid_stream_persists_partial_message` 直接验证了取消后半截消息落盘。
- **IMPLEMENTED 的例子**：三个 waterfall stage 有调用点、有测试，但生产代码没有 handler 注册。
- **PARTIAL 的例子**：暂停/恢复只有"重启续接"，没有"挂起原地恢复"。
- **MISSING 的例子**：`def pause` 在 Agent Runtime 中完全不存在；memory 无 update/forget。
- **UNKNOWN 的例子**：真实 adb 设备、真实 HA、桌面端完整装配路径。
