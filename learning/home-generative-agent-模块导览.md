# home-generative-agent 模块导览

> 写给 IoT + Agent 实战路线的阅读地图。
> 基准目录：`C:/Users/admin/Desktop/industry-agent/home-generative-agent-main/custom_components/home_generative_agent`
> 统计口径：167 个 `.py`（不含 tests），约 96,000 行。本文不是代码讲解，是**导航**：告诉你每个模块解决什么问题、关键函数在哪、以及你现阶段该不该读。

---

## 0. 先说结论：这个项目是什么

一句话：**它是 Home Assistant 的一个 custom integration，把 LangGraph Agent 装进 HA，用 HA 的实体/服务/事件作为"世界接口"。**

它同时做了四件超出普通 Chatbot 的事：

1. **Agent 决策**：LangGraph 状态图，工具检索 → 调用 → 门禁 → 上下文压缩
2. **世界建模**：把 HA 全状态做成确定性快照，既给 LLM 看也给规则引擎看
3. **事件驱动**：Sentinel 订阅 `EVENT_STATE_CHANGED`，确定性规则先把关，LLM 只做建议
4. **人在回路**：敏感动作 PIN 确认、异常告警可点按钮批准/忽略，全程审计

对照你的路线，它覆盖的是 **第三到第六阶段**（HA → Agent 控 HA → 事件驱动 Agent → Agent Home 主项目），**不覆盖第一阶段 MQTT**。它直接站在 HA 的肩膀上，底层的 Broker、Topic、QoS 这些问题在这里被 HA 抽象掉了。

---

## 1. 全局地图

```
custom_components/home_generative_agent/
├── __init__.py            装配中枢：注册平台、服务、模型、store、checkpointer
├── conversation.py        入口：用户话语 → LangGraph → 流式回复
├── config_flow.py         UI 配置 + subentry 注册
├── const.py               常量仓库（94 KB）
├── http.py                人脸录入端点
├── stt.py / tts.py        Assist 语音管线
├── sensor.py / image.py   状态传感器 / 摄像头最后事件图
├── repairs.py             embedding 模型变更后的重建索引修复
│
├── agent/                 ★ 决策层：LangGraph 图 + 工具
├── core/                  基础设施：模型回退、缓存、向量库、视频分析
├── snapshot/              ★ 世界状态层：HA 全状态 → 确定性快照
├── sentinel/              ★ 事件驱动层：异常检测 + 规则发现 + 执行门禁
├── flows/                 配置层：各类 subentry 向导
├── explain/               LLM 生成"给人看"的异常解释
├── audit/                 审计记录持久化
├── notify/                告警按钮动作处理（人在回路）
└── brand/ translations/ www/   资产与本地化
```

---

## 2. 顶层入口层

### `__init__.py`（262 KB）—— 装配中枢

不要从头读。用 Grep 找这几个函数：

- `async_setup`：注册前端卡和 HTTP 视图
- `async_setup_entry`：构造 `entry.runtime_data = HGAData(...)`，里面装着 chat/VLM/summarization/embedding 模型、向量 store、checkpointer、Sentinel、notifier、explainer、audit_store
- `async_forward_entry_setups(entry, PLATFORMS)`：挂载 `conversation / stt / tts / image / sensor` 五个平台
- `_register_services` / `_register_entry_service`：注册 20+ 个 `hga.*` 服务，如 `enroll_person`、`trigger_sentinel_discovery`、`approve_rule_proposal`、`sentinel_set_autonomy_level`、`run_network_audit`

**它解决什么问题**：把十几个子系统在 HA 启动时按依赖顺序接起来。这是"系统装配"的范本，不是业务逻辑。

### `conversation.py`（148 KB）—— 对话入口

关键链路：

```
_async_handle_message
  → _async_handle_message_active      # STT 幻觉过滤、初始化 LLM APIs、收集工具
  → workflow.compile(store=..., checkpointer=...)
  → _async_run_astream                # astream_events(version="v2")
  → _stream_langgraph_to_ha           # 转成 HA ChatLog delta
  → _async_finish_reply
```

**它解决什么问题**：LangGraph 的事件流和 Home Assistant 对话 UI 协议之间的桥接。你以后自己做 Agent 接入任何 UI，都会遇到这层"协议翻译"。

### `const.py`（94 KB）

纯常量：`DOMAIN`、配置版本、`SUBENTRY_TYPE_*`、`CONF_*`、各家模型默认值、Sentinel 阈值、PIN 常量。**查的时候用 Grep，别通读。**

### 其他顶层文件

| 文件 | 职责 |
|---|---|
| `config_flow.py` | `HomeGenerativeAgentConfigFlow` + `OptionsFlow`；`async_get_supported_subentry_types`（L1115）把各 subentry 类型映射到 Flow 类 |
| `http.py` | `EnrollPersonView`：`POST /api/home_generative_agent/enroll`，仅管理员，multipart 图片 → `PersonGalleryDAO.enroll_from_image` |
| `stt.py` | `HGASttEntity.async_process_audio_stream`：音频流 → `/audio/transcriptions` → 文本 |
| `tts.py` | `HGATtsEntity`：按句合成、边生成边播，首句即可发声 |
| `sensor.py` | `SentinelHealthSensor`、`ToolIndexSensor`、每摄像头 `RecognizedPeopleSensor` |
| `image.py` | 每摄像头 `LastEventImage` |
| `repairs.py` | `ReembedStoreFlow`：embedding 模型变更后的重建索引 |

---

## 3. `agent/` —— 决策层（16 个文件）

这是整个项目最贴近你已有知识的一层：你熟悉 LangGraph / Tool Calling，这里就是它们在真实系统里的工程化形态。

### `graph.py`（217 KB）—— 状态图核心

关键定义：

- `State(MessagesState)`：承载 `summary` / `selected_tools` / `tool_routing_map` / `action_rounds` / `turn_memories`
- `workflow`（约 L5376）：`START → retrieve_tools → agent → action → tool_loop_guard → summarize_and_remove_messages → END`
- `_call_tools`（约 L4994）：`tool_routing_map` 防越权、`asyncio.gather` 并发、单工具 30s 超时
- `_run_ha_tool`（约 L711）：把工具调用转成 `ha_llm_api.async_call_tool(llm.ToolInput)`，真正打到 HA 实体
- `_should_continue` / `_after_tools`：决定继续工具轮、超轮截断（3 轮上限），还是 PIN 拒绝提前收尾

**它解决什么问题**：把"LLM 想做什么"变成"被约束的、可观测的、有上限的工具执行"。注意 `tool_loop_guard`——防止 Agent 无限调用工具，这是你写自己 Agent 时一定会遇到的问题。

### `tools.py`（103 KB）—— 工具定义

用 `@tool` 定义约 12 个自研工具：`add_automation`、`confirm_sensitive_action`、`alarm_control`、`get_entity_history`、`audit_home_security`、`analyze_image` 等。

注册发生在 `conversation._async_get_all_tools`，检索由 `graph._retrieve_tools` 完成（向量召回 + 安全/PIN 工具强注入 + 关键词兜底）。

**它解决什么问题**：Agent 的"手"。注意工具不是全量塞给模型的——先做 RAG 检索，只绑定相关的几个。这是上下文成本与准确性的权衡。

### `helpers.py`（135 KB）—— 规范化边界

`format_tool`、`tool_index_key`、`register_pending_action`、`start_pin_turn`、`pin_digits`、`matches_critical_rule`、`intent_service_calls`。

**它解决什么问题**：模型输出是自由文本/JSON，HA 要的是严格的服务调用。这一层做转换、归一化、PIN 状态登记。

### 其余文件

| 文件 | 职责 |
|---|---|
| `indirect_pin.py` | 堵住"运行脚本/场景"绕过 PIN 的间接路径；`tool_origin`、`runs_critical_action`、`_scene_is_critical` |
| `pin_messages.py` | PIN 流程的本地化文案；`pin_msg`、`describe_pending_action` |
| `automation_pin.py` | `find_critical_automation_calls`：审查 LLM 写出的自动化步骤 |
| `automation_targets.py` | 校验自动化里的实体/服务是否真实存在，给替换建议；`find_missing_automation_targets` |
| `rule_entities.py` | 把 critical 规则从 ID 扩展到 device_class、友好名、继电器与组；`expand_critical_rules` |
| `template_actions.py` | 解析模板实体动作与状态变化触发链；`Reactor`、`DerivedEntities` |
| `critical_push.py` | `apply_critical_push`：安全告警升为 Critical 推送 |
| `camera_activity.py` | 相机事件聚合 |
| `on_off_direction.py` | `wrong_direction_refusal`：防"开/关"方向搞反 |
| `rag_embedding_text.py` | Jinja 清洗，生成工具检索文本 |
| `token_counter.py` | token 计数 |
| `tool_failure.py` | `ToolFailure`：表示"已执行但被拒绝" |

---

## 4. `core/` —— 基础设施层（39 个文件）

这一层不直接做业务决策，管的是"让 Agent 能稳定跑"。按职责分组看：

| 分组 | 关键文件 | 作用 |
|---|---|---|
| 模型调用 | `fallback.py` | `FallbackChatModel` / `FallbackVLM` / `FallbackEmbeddings` + `CircuitBreaker`：多供应商重试、熔断、预算超时 |
| 提示工程 | `prompt_cache.py` | `build_system_message` 拆稳定块/易变块；`adapt_system_message_for_model` 只给 Anthropic 加 `cache_control` 断点 |
| 向量记忆 | `embedding_record.py` | `EmbeddingFingerprint` 记录建库模型 digest；`EmbeddingFallbackGate`、`_async_reembed` 治理模型漂移 |
| 向量存储 | `caption_store.py`、`embedding_store.py`、`memories.py`、`person_gallery.py`、`db_utils.py`、`migrations.py` | pgvector 上的各类持久化 |
| 视觉感知 | `video_analyzer.py` | `VideoAnalyzer`：取帧 → VLM 描述 → 人脸比对 → 新颖度/冷却 → 通知 |
| 事件录像 | `event_recording.py` | `download_recording` / `extract_frames` / `thin_frames` |
| 配置解析 | `subentry_resolver.py` | `resolve_model_provider_configs` / `resolve_feature_configs` / `resolve_fallback_chains` |
| 安全守卫 | `llm_api_guard.py`、`face_guard.py`、`database_guard.py`、`provider_stall.py`、`pipeline_guard.py`、`notify_cooldown.py`、`stop_latch.py`、`retired_model_guard.py` | 失效熔断与限流 |
| 工具函数 | `utils.py` | `hash_pin` / `verify_pin`、URL 校验、GPU 门控、`extract_final` |
| SDK 兼容 | `anthropic_client.py`、`openai_client.py`、`openai_endpoint.py`、`http_types.py` | 各厂 SDK 差异抹平 |

**调用关系**：`agent → core` 为主。反向只有两处：`core/llm_api_guard` 引用 `agent/helpers.active_llm_api_ids`，`core/video_analyzer` 引用 `agent/tools.analyze_image`。

---

## 5. `snapshot/` —— 世界状态层 ★

这是**你最该认真看的一层**——它正好回答你反复问的"Agent 怎么感知世界"。

### `builder.py`

`async_build_full_state_snapshot` 是总入口，聚合 entities / camera_activity / derived / network，最后 `validate_snapshot`。

### `schema.py`

`FullStateSnapshot`、`SNAPSHOT_SCHEMA_VERSION=2`、`entity_last_heard`。**确定性、可校验**是关键词——LLM 拿到的是结构化事实，不是随手拼的字符串。

### `discovery_reducer.py`

`reduce_snapshot_for_discovery`：六阶段压缩，`_TOKEN_BUDGET_CHARS=20000`（约 5k tokens）。直观呈现"上下文成本 vs 信号密度"的权衡。

### `network.py`

`AdapterResult` + `merge_adapter_results` + `ha_native_adapter`。注释明确："never scans the network"——只从 HA 已摄入的数据推理，用 `capabilities` / `sources` 声明能力来源，缺失就不猜。

### 其他

`derived.py`（`derive_context`：日夜/在家人员/各区最近活动）、`router.py`（`device_tracker` → `NetworkClient`）、`radio.py`（Zigbee/Z-Wave/Matter/Bluetooth 入网状态，不输出 IEEE/MAC）、`eero.py`、`upnp.py`、`camera_activity.py`。

**它给谁用**：既是 LLM 上下文（`sentinel/discovery_engine.py` 调 builder + reducer 后 `json.dumps` 进提示词），也是确定性规则的事实源（`sentinel/engine.py`、`baseline.py`、`__init__.py` 的规则预演、`audit/store.py`）。这个"一份事实，两个消费者"的设计，是它最值得学的地方。

---

## 6. `sentinel/` —— 事件驱动层 ★

这是你第五阶段"事件驱动 Agent"的现成答案。核心设计：**LLM 只建议，不执行。**

### `engine.py`（165 KB）—— 主编排

- `start()`：订阅 `EVENT_STATE_CHANGED`
- `_on_state_changed()`：`_anomaly_type_for_state()` 映射实体类型 → `enqueue(TriggerRecord)`
- `trigger_scheduler.py`：有界队列（10 条 / 5s 合并 / 30s TTL / 单飞）
- `_run_loop()`：事件优先，否则 300s 轮询
- `_run_once()`：建快照 → `_evaluate_gated_rules()`（能力门控 + `rule.evaluate(snapshot)`）→ 合并动态/基线发现 → `_correlator.correlate()` → `_dispatch_item()`（抑制 → 执行 → 通知 → 审计）

### 规则体系

- `rules/`：约 35 个静态规则，各实现 `StaticRule.evaluate()`
- `dynamic_rules.py`：`evaluate_dynamic_rules()` 按 `template_id` 分派 `_eval_*`（低电量、移动、状态时长），**确定性求值**
- `baseline.py`：`SentinelBaselineUpdater` 写滚动/小时/DOW 均值；`evaluate_baseline_deviation()` 统计异常
- `discovery_engine.py`：`_run_once()` 用精简快照 + LLM 提候选 → `DISCOVERY_OUTPUT_SCHEMA` 校验 → `_filter_novel_candidates()` 去重 → `_store.async_append()` **只存草稿**
- `discovery_semantic.py`：确定性语义键 + 候选清洗 + 证据回填
- `proposal_templates.py`：候选归一化为 `NormalizedRule`（template_id / params / suggested_actions），失败给 `reason_code`

### LLM 的角色（有代码证据）

`docs/sentinel.md` 明写："The LLM never mutates findings or executes actions"。

- `triage.py` 的 `TriageDecision.decision` 只有 `notify / suppress / error` 三种
- `engine.py` 约 L2783-2799：只在 suppress 时丢弃通知
- `engine.py` 约 L2899-2911：执行策略在模型调用前由 `evaluate_canary()` 决定
- `_auto_execute_finding()`（约 L3442）只调 `finding.actions`；`suggested_actions` 仅为建议
- `discovery_engine.py` 约 L295 标 "advisory only"，约 L704 仅落库，用户批准后才注册规则

**这正是你问过的那个问题**："Agent 判断设备异常后该怎么办？"——它的答案是把决策权拆开：确定性规则判异常，LLM 做解释和候选发现，人批准后才变成可执行规则。

### 其他

`execution.py`（动作策略门控）、`suppression.py`（冷却/静音）、`owed.py`（欠账告警）、`autonomy.py`（自主等级）、`triage.py`、`correlator.py`、`network_audit.py`、`network_inventory.py`、`auth_inventory.py`、`pseudonymizer.py`、`redaction.py`、`power_units.py`、`hvac_context.py`、`*_enrichment.py`（历史时间戳补全）、`notifier.py`（`async_notify`：推送 + 动作按钮 + 分区路由 + 摘要）、`notifier_messages.py`。

### `audit/` 与 `notify/`

- `audit/models.py`：`AuditRecord` 冻结数据类，含 snapshot_ref / finding / notification / user_response / action_outcome
- `audit/store.py`：`AuditStore.async_append_finding()`（15s 批量）、`async_update_response()` 回填按钮响应
- `notify/actions.py`：`ActionHandler.handle_action()` 处理 execute / handoff / dismiss / trust；`_outcome_for_execute()` 调 `conversation.process` 让 Agent 执行，敏感动作 blocked，回写审计

---

## 7. `flows/` —— 配置层

HA 的 `ConfigEntry` 是一个集成实例；`ConfigSubentryFlow` 是实例内的二级向导，可以独立增删改配置对象。

| 文件 | 职责 |
|---|---|
| `feature_subentry_flow.py` | `FeatureSubentryFlow`：`FEATURE_DEFS`（conversation / camera_image_analysis / conversation_summary / embedding / sentinel_model）→ 选 provider → 选 model |
| `sentinel_subentry_flow.py` | Basic / Advanced 两档，自治等级、PIN 提级、静默时段、实体排除、网络审计阈值 |
| `model_provider_subentry_flow.py` | ollama / openai_compatible / openai / gemini / anthropic 的 key / URL 校验 |
| `pgvector_db_subentry_flow.py` | 数据库连接配置（注意实际建库子条目由 feature flow 的 `async_step_database` 完成） |
| `stt_provider_subentry_flow.py` / `tts_provider_subentry_flow.py` | 语音转写 / 合成参数 |
| `openai_compatible_endpoint.py` | 共享凭据助手，供 STT/TTS 复用 |
| `localization.py` | 带回退的共享翻译 |

**它解决什么问题**：让 provider、功能、STT/TTS、Sentinel、数据库各自增删并触发 reload，而不是塞进一个巨型 options flow。

---

## 8. `explain/` —— 解释层

`explain/llm_explain.py` 的 `LLMExplainer.async_explain(finding)` 用 LLM 为异常生成**非权威、仅展示用**的解释，交给 `sentinel/notifier.py` 推送给用户，不参与规则判定。

`prompts.py` 约束 220 字符 / 2 句、禁止虚构、不得颠倒 `deviation_direction`；`discovery_prompts.py` 让 LLM 提规则候选（advisory only）。隐私边界：`redact_network_identifiers`、`_redact_person_names`。

---

## 9. 两条完整调用链

### 链路 A：用户说话 → 设备动作 → 反馈

```
assist_pipeline
 → stt.py          HGASttEntity.async_process_audio_stream      音频 → 文本
 → conversation.py _async_handle_message_active                 过滤/初始化/收集工具
 → workflow.compile(store=..., checkpointer=...)
 → agent/graph.py  retrieve_tools (_retrieve_tools)             向量召回工具
                   agent        (_call_model)                   模型决策
                   action       (_call_tools)                   并发执行工具
 → agent/graph.py  _run_ha_tool → ha_llm_api.async_call_tool    真正打到 HA 实体
 → ToolMessage 回流 agent，_should_continue 决定继续或结束
 → conversation.py _stream_langgraph_to_ha → ChatLog delta      前端逐字显示
 → tts.py          async_stream_tts_audio                       语音播报
```

### 链路 B：状态变化 → 异常 → 人在回路

```
EVENT_STATE_CHANGED
 → sentinel/engine.py  _on_state_changed → enqueue(TriggerRecord)
 → trigger_scheduler   有界队列、合并、单飞
 → snapshot/builder.py async_build_full_state_snapshot          世界状态快照
 → engine.py           _evaluate_gated_rules → 静态/动态/基线规则
 → engine.py           _correlator.correlate → _dispatch_item
 → suppression.py      冷却/静音
 → explain/llm_explain.py  async_explain                        生成解释（仅展示）
 → sentinel/notifier.py    async_notify                         手机推送 + 动作按钮
 → notify/actions.py       ActionHandler.handle_action          用户点按钮
 → audit/store.py          async_append_finding / update_response
```

---

## 10. 对照你的路线：什么时候读什么

| 你的阶段 | 该读这个项目的什么 | 不该读什么 |
|---|---|---|
| Day 1 MQTT | **什么都别读**。先装 Mosquitto、写 20 行跑通闭环 | 整个项目 |
| Day 2 设备状态建模 | `snapshot/schema.py` 看状态怎么结构化 | `agent/` 全部 |
| Day 3 Home Assistant | `docs/architecture.md` + `__init__.py` 的 `async_setup_entry` | `const.py` |
| Day 4 Agent 控 HA | `agent/graph.py` 的 `_run_ha_tool` + `tools.py` 的工具定义 | `sentinel/`、`flows/` |
| Day 5 事件驱动 Agent | `sentinel/engine.py` + `notify/actions.py` | `core/` 的守卫细节 |
| Day 6 Agent Home | `snapshot/builder.py` 的 `async_build_full_state_snapshot` | `brand/ translations/ www/` |
| Day 7+ ESP32 / Matter / 工业 | 这个项目帮不上了，换 OPC UA / Modbus 资料 | — |

**三条硬建议**：

1. **`const.py`、`CHANGELOG.md`、`TODOS.md`、`sentinel_plan.md` 现在都别读**。加起来近 90 万字节，全是常量和历史，读完不会让你更懂 Agent。
2. **不要默写**。这个项目 167 个文件 / 96,000 行，默完也不是你的。按上表每个阶段读 1–2 个文件，然后自己写薄版本。
3. **读的时候只问三个问题**：数据从哪来、到哪去、这一层为什么必须存在。答不上来就先跳过，不要顺着调用栈一路钻下去。

---

## 11. 一个值得记住的设计点

这个项目最值得你带走的不是 LangGraph 代码，而是这个分工：

> **LLM 负责理解和提议，确定性规则负责判定，人负责批准，系统负责审计。**

对照你 originally 画的链路：

```
LLM Agent → Tool → World Interface → Device → Feedback
```

它把中间这一层拆成了四块，而且明确不让 LLM 直接判定安全事件。你以后做工业 Agent，这个边界只会更重要——PLC 不会等你模型想清楚。
