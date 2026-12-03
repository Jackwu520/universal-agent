# TODO

> 当前阶段与下一步。一次只推进一个阶段，不提前实现后续模块。

- 最后更新：2026-12-02（Phase 12 完成）

## 当前阻塞（等待用户）

- [x] 接入真实 LLM（2026-12-02 完成，opencode go 网关 + deepseek-v4.1-flash）
- [ ] 用户决定 D005（是否 git init）
- [ ] 用户决定 `_reference/deepseek-harness/` 空壳残留如何处理
- [x] 用户确认架构：用户说"直接写代码"，已按其指示推进

## Phase 0：源码分析与架构映射

- [x] 读取真实源码（非文档猜测）
- [x] 找到入口链
- [x] 找到 Agent Runtime（agent + agent-loop）
- [x] 找到 Agent Loop 核心循环
- [x] 找到 LLM 调用
- [x] 找到 Tool 系统
- [x] 找到 Context / Session / Memory
- [x] 区分核心与外围
- [x] 建立架构映射（DESIGNED 状态）
- [x] 建立 5 个长期状态文件
- [ ] **用户确认**（唯一剩余项）

## Phase 1：最小可运行 Agent（IMPLEMENTED, TESTED）

- [x] `agent/llm.py`：LLM Protocol + MockLLM + Message/ToolCall/LLMResponse
- [x] `agent/core.py`：Agent.run() 最小循环
- [x] `main.py` 演示纯对话；运行成功 ✓
- [x] `tests/test_agent.py::test_pure_chat` 通过 ✓

## Phase 2：Tool Runtime（IMPLEMENTED, TESTED）

- [x] `agent/tools.py`：ToolDefinition / ToolRegistry / ToolExecutor / ToolResult
- [x] Tool result 回到 Agent → 继续推理（真正的 ReAct 闭环）
- [x] 统一 execute 入口：未知工具/异常都变成 is_error 结果，不炸穿循环
- [x] 测试：天气工具、计算工具、未知工具、多轮会话 4 项全部通过 ✓

## Phase 3：Context（IMPLEMENTED, TESTED）

- [x] `agent/context.py`：Context（视图快照）+ ContextBuilder.build()
- [x] Session 不再存 system；system 与运行时提示由 builder 注入视图
- [x] 新增 `tests/test_context.py` 6 项测试（含"build 不改 Session"这条关键约束）
- [x] 原有 5 项测试适配后全部通过；合计 11/11 ✓
- [x] `main.py` 打印 Session 记录 vs Context 视图，肉眼可见区别

## 用户质疑后的补充核实（2026-12-02，VERIFIED）

- [x] 核实前缀缓存：request/header + startsSeries + 隐式 KV cache（无显式 cache_control）
- [x] 核实 compaction：packages/compaction/ 5 子包 + surface replace 遮蔽
- [x] 核实 token 预算：llm/token-meter，4 chars/token 启发式，副作用驱动压缩
- [x] 写入 ARCHITECTURE.md 第 7 节 + LEARNING_LOG.md（明确"以第 7 节为准"）
- [ ] 待用户决定是否调整学习顺序，把这三项提前

## 完整工程版路线图（D011 已定：不省略任何工程机制）

- [x] Phase 4：Session 事件日志 + derive_messages + replace 遮蔽（`agent/session.py`，25/25 通过）
- [x] Phase 5：request/header + canonicalHeader + series + 前缀指纹（`agent/request.py`，43/43 通过）
- [x] Phase 6：token-meter（估算 + usage 锚点 + 增量重定价，`agent/token_meter.py`，59/59 通过）
- [x] Phase 7：compaction 触发器（预算解析 → 区间选择 → 工具配对保护 → 四事件事务 → 工具输出裁剪，`agent/compaction.py`，88/88 通过）
- [x] Phase 8：真实 LLM 接入（`agent/llm_openai.py`，30 个离线测试 + 真实网关联调，118/118 通过）
- [x] Phase 8.5：usage 记账口径抽象（D018，openai/anthropic 双 schema，`UA_LLM_USAGE_SCHEMA`）
- [ ] 延后项：turn-usage（按 turn 聚合用量）——需要 turn/step 边界事件，与 turn/step 分离一起做
- [ ] 延后项：compaction 的 overflow 触发（`agent/request-error` → 重试）、model switch 触发、image offload
- [ ] 之后：tool waterfall 流水线（pre/post-execute）→ Memory → Extension(MCP) → World Adapter

## Phase 9：tool waterfall 流水线（IMPLEMENTED, TESTED）

- [x] `agent/waterfall.py`：洋葱链（不调 `next()` 即否决；`next()` 单次）
- [x] `pre-execute`：allow / deny / ask / cancel；审批 seam 四种 outcome；无通道降级拒绝
- [x] 独立 guard 层：策略放行之后检查；guard 抛异常 fail-closed
- [x] `execute` 包装：超时（线程不可杀，已标注限制）、异常归一
- [x] `post-execute`：accept 改写 / block 打回；禁止洗白失败结果
- [x] 并发门：只认 `is_concurrency_safe(...) is True`；独占即屏障；结果按模型序
- [x] 测试 37 条（waterfall 5 + pipeline 32）；`main.py` 第 ⑦ 段演示

## Phase 10：Memory（IMPLEMENTED, TESTED）

- [x] `agent/memory.py`：MemoryTier(T0~T3) / MemoryRecord / MemorySource / MemoryManager
- [x] Markdown 解析：`## 小节` + `- key: value` + 内联元数据（tier/scope/expires），围栏代码块跳过
- [x] 作用域链合并（从宽泛到具体，同 key 后者覆盖）
- [x] 8KB 预算：整条截断、一刀切、从尾部丢、记账 omitted
- [x] 指纹变更检测（只算内容不算措辞）+ baseline / update 双事件
- [x] 压缩保护：`protected` 事件 + 区间遇保护回退切点
- [x] 投影取代：`supersedes` 让视图只保留最新一份记忆
- [x] `context.py`：runtime_notes 从"system 之后"改到"末尾"（前缀缓存）
- [x] 测试 30 条；`main.py` 第 ⑧ 段演示

## Phase 11：Turn / Step 生命周期（IMPLEMENTED, TESTED）

- [x] `agent/turn.py`：TurnEndKind 六取值 + TurnEnd + TurnUsage + TurnTruncated
- [x] Session 四事件：turn/start、step/start、step/end、turn/end（都不带 message）
- [x] `core.run()` 的 try/finally：保证 turn/end 无条件收尾、step/start 与 step/end 配对
- [x] max-tokens 粘性：每步都检查 finish_reason，后续 step 不能降级
- [x] max_steps 用尽：记 `max-steps` 并抛 TurnTruncated（不再返回假答案）
- [x] 按轮聚合用量：`Session.turn_usage()` + turn/end 的 `turn_usage` 载荷
- [x] `next_turn()` 从日志推导；`dangling_turn()` 检测未收尾轮次
- [x] 测试 26 条；`main.py` 第 ⑨ 段、`real_run.py` 第 [6] 段演示

## Phase 12：会话持久化（IMPLEMENTED, TESTED, VERIFIED）

- [x] JSONL 追加写：每事件一行 UTF-8，`ensure_ascii=False`（日志要能被人读）
- [x] 惰性物化：`create()` 不写盘，第一次 append 才写 header 行
- [x] 每事件 fsync + 写失败回滚（truncate 回写入前长度）
- [x] torn tail：最后一行无换行 → 丢弃并物理截断（不报错）
- [x] 完整行损坏 / seq 断号 / 版本不符 → 拒绝解释（fail-closed）
- [x] payload 编解码：`codec.py` 一处做，`$t` 标签，tuple 与对象都能往返
- [x] 未知事件类型：未标 ignorable 拒绝；标了保留 raw 并原样写回
- [x] 启动恢复：`Session.restore()` 重建 + **重算 surface_generation**
- [x] 崩溃修复：`repair.py` 补 tool/result（区分已开始/未开始）+ step/end + turn/end{interrupted}
- [x] 跨进程单写者：`session.lock`（msvcrt / flock）
- [x] request_key 随会话持久化；恢复后 header 记 `reason=resume`
- [x] 测试 45 条；`real_run.py --resume` 真实验证"落盘 → 重启 → 续聊 → 缓存仍命中"

**下一阶段动手前必须先定的事**：Phase 13 的同步 vs 异步（见下）。

## Phase 13：异步化决策（需先做方案对比）

- [ ] 同步 vs 异步：影响中断真实性、流式、inbox 是否可做
- [ ] 若异步：`asyncio.to_thread(urllib)` 还是引入 httpx（新依赖）
- [ ] cancel / AbortSignal 等价物 + `aborted` 触发路径
- [ ] Inbox：next-turn / next-step 双队列 + 失败时 returnClaims

## 后续阶段（仅方向，不提前动手）

World Adapter（Home/Mobile/IoT）←→ Extension(MCP/Plugin)
→ 设备接入时补齐 Memory T2/T3 + 权限域隔离

> 已按依赖顺序完成：Session 地基 → request/series → token-meter → compaction。
> 压缩之所以能"不删日志只遮蔽"，正是因为前面三层都在。顺序不能打乱。

## 纪律提醒

- 无测试不算完成；无状态更新不算完成。
- 存在多个合理方案时先问用户，不给"先做了再说"。
- 一次一个模块，不顺手重构无关代码。
- 状态只能按 PLANNED → DESIGNED → IMPLEMENTED → TESTED → VERIFIED 前进。
