# PROJECT_STATE

> 本项目的长期状态源。每次开始工作前先读本文件与 ARCHITECTURE.md / DECISIONS.md / TODO.md，再检查代码。不要凭记忆判断进度。

- 最后更新：2026-12-02 19:45
- 项目：参考 DeepSeek Harness 核心架构，用 Python 构建 Universal Agent
- 当前实现：Phase 1~12 已写、已跑、已测试（257/257）+ 已接真实 provider 联调（含崩溃恢复续聊）
- 学习策略已升级：**完整工程复刻**（D011，用户 2026-12-02 指示：Harness 工程机制不省略，每个知识点都要实现）
- 演进规则：**能力增加用扩展，职责变化用重写**（D012，用户已确认）

## 当前 Phase

**Phase 12 完成（会话持久化）→ 下一步 Phase 13（异步化决策）→ 之后 World Adapter**

已完成：Phase 0 源码分析（VERIFIED）、Phase 1 最小 Agent、Phase 2 Tool Runtime、
Phase 3 Context、Phase 4 Session 事件日志 + 投影、Phase 5 request header + series、
Phase 6 token-meter（估算 + usage 锚点 + 增量重定价）。
Phase 7 compaction（预算解析 + 区间选择 + 工具配对保护 + 四事件事务 + 工具输出裁剪）。
Phase 8 真实 LLM：OpenAI-compatible 适配器（wire 翻译 / usage 口径 / 重试 / 路由亲和头），
并已用真实网关验证工具往返、usage 锚点、前缀缓存命中、真实摘要器压缩。
Phase 9 工具流水线：waterfall 洋葱链（deny/ask/cancel）、审批 seam、独立 guard、
post-execute 改写/打回、超时包装、独占屏障 + 并发调度（fail-closed）。
Phase 10 记忆：四档模型（T0 规则 / T1 事实 / T2 画像 / T3 事件）+ 作用域链 +
Markdown 物化 + 8KB 预算截断 + 指纹变更检测 + 压缩保护（protected）+ 投影取代（supersedes）。
Phase 11 turn 生命周期：turn/step 边界事件 + 六种结束原因 + max-tokens 粘性 +
按轮聚合用量 + 截断抛 TurnTruncated + dangling_turn 崩溃检测。
Phase 12 会话持久化：纯 JSONL 追加日志（惰性物化 / 每事件 fsync / 写失败回滚 /
torn tail 丢弃 / seq 连续性 / 格式版本 / 文件锁）+ 事件编解码（`$t` 标签，
未知事件 fail-closed 且原样透传）+ 崩溃修复（补 tool/result / step/end /
turn/end{interrupted}，区分"可能已产生副作用"与"并未执行"）。

采用默认方案：另起最小骨架 / MockLLM / 同步 / 函数式 Tool 注册（见 DECISIONS.md，可推翻）。

## 状态总览

| 模块 | 状态 | 说明 |
|---|---|---|
| DeepSeek Harness 源码分析 | VERIFIED | 已读真实源码，文件路径与符号名已核实 |
| DeepSeek Harness → Universal Agent 映射 | DESIGNED（待确认） | 已提出，尚未经用户确认 |
| LLM 接口 + MockLLM | IMPLEMENTED, TESTED | `agent/llm.py` |
| Tool 注册表 + 执行器 | IMPLEMENTED, TESTED | `agent/tools.py` |
| Agent Loop + Session（list） | IMPLEMENTED, TESTED | `agent/core.py` |
| main.py 演示 | IMPLEMENTED | `main.py`，运行输出符合预期 |
| 单元测试 | TESTED | `tests/test_agent.py` 5 项 + `tests/test_context.py` 6 项 = 11/11 通过 |
| Context builder（独立） | IMPLEMENTED, TESTED | `agent/context.py`，6 个新测试通过 |
| Session 事件日志 + 投影 + replace 遮蔽 | IMPLEMENTED, TESTED | `agent/session.py`，14 个新测试通过（含嵌套压缩） |
| request header + series + 前缀指纹 | IMPLEMENTED, TESTED | `agent/request.py` + Session 扩展，18 个新测试通过 |
| token-meter（估算 + 锚点 + 增量） | IMPLEMENTED, TESTED | `agent/token_meter.py`，16 个新测试通过 |
| 真实 LLM provider（openai-compatible） | VERIFIED | `agent/llm_openai.py` + `real_run.py`，实测网关 200 |
| usage 口径抽象（openai / anthropic） | IMPLEMENTED, TESTED | D018：`UA_LLM_USAGE_SCHEMA`，9 条新测试 |
| Tool Pipeline（pre/execute/post + 审批 + 并发） | IMPLEMENTED, TESTED | `agent/tool_pipeline.py`，37 条新测试（含 waterfall） |
| Memory T0/T1（文件型，只读） | IMPLEMENTED, TESTED | `agent/memory.py`，30 条测试；未接真实设备 |
| Memory T2/T3（画像 / 设备事件） | PLANNED | 只定义枚举，未实现（等设备接入） |
| Memory 权限域隔离 | PLANNED | scope 链已支持覆盖，隔离未做 |
| Turn/Step 生命周期 + 结束原因 | IMPLEMENTED, TESTED | `agent/turn.py` + Session 四事件，26 条新测试 |
| 按轮聚合用量（turn-usage） | IMPLEMENTED, TESTED | `Session.turn_usage()`，写入 turn/end 的 `turn_usage` |
| 会话持久化（落盘 / 恢复） | IMPLEMENTED, TESTED, VERIFIED | `agent/persistence.py` + `agent/codec.py`，45 条测试；真实网关验证恢复后续聊 200 |
| 崩溃修复（悬空轮次 / 未结算工具） | IMPLEMENTED, TESTED, VERIFIED | `agent/repair.py`；真实 provider 验证"补合成结果后不被 400 拒绝" |
| 跨进程单写者文件锁 | IMPLEMENTED, TESTED | `_FileLock`（msvcrt / flock）；advisory，NFS 与多登录会话下有局限 |
| 中断 / Inbox 排队 / 流式 | PLANNED | Phase 13，需先决定是否异步化 |
| 流式输出 / structured output / overflow 触发 | PLANNED | 明确延后，见 ARCHITECTURE 3.1 |
| compaction 触发器 + 区间选择 + 工具配对 | IMPLEMENTED, TESTED | `agent/compaction.py`，29 个新测试通过 |
| 压缩的 overflow/model-switch 触发 | PLANNED | 需要 request-error 钩子与真实 provider |
| 持久化 / Memory / MCP / Adapter | PLANNED | 未开始 |

状态定义：PLANNED → DESIGNED → IMPLEMENTED → TESTED → VERIFIED。未测试不得称完成。

## 已完成任务

1. 定位真实源码位置（用户提供的 `deepseek-harness-master/`）
2. 分析入口：`apps/cli/src/bin.ts` → `profile-boot.ts` → `app-boot/src/index.ts`
3. 分析 Agent Runtime：`packages/core/agent`（Agent 句柄/注册表）+ `packages/core/agent-loop`（驱动器）
4. 分析 Agent Loop：`agent-loop/src/agent.ts` 的 `ReactLoopAgent.kick()/turn()/step()`
5. 分析 LLM 调用：`packages/llm/llm` 的 `LlmAdapter.stream()` + `llm-deepseek/src/adapter.ts`
6. 分析 Tool 系统：`packages/core/tools` 的注册表 + `pipeline.ts`/`batch.ts` 执行流水线
7. 分析 Context/Session/Memory：Session 是 append-only 日志；Context 是注入视图；Memory 无内置模块
8. 区分核心模块与外围模块
9. 建立架构映射（见 ARCHITECTURE.md）
10. 建立 5 个长期状态文件

## 未完成任务

- 用户确认架构映射
- 4 个待决策技术选择（见 DECISIONS.md 与 TODO.md）
- Phase 1 及之后的所有实现

## 测试状态

- 命令 `python main.py`：成功，输出完整调用链（纯对话 / 天气工具 / 计算工具 / 会话历史）✓
- 命令 `python -m unittest discover -s tests -v`：257/257 通过 ✓（agent 5 + context 7 + session 14 + request 18 + token_meter 16 + compaction 29 + llm_openai 30 + waterfall 5 + tool_pipeline 32 + memory 30 + turn 26 + persistence 45）
- 命令 `python real_run.py`：真实网关 200 ✓（工具往返 + usage 锚点 usage/1055 + header 仅 1 条）
- 命令 `python real_run.py --cache`：cached_tokens=768 命中 ✓（input 从 802 降到 121）
- 命令 `python real_run.py --compact`：真实摘要器压缩 ✓（遮蔽 [0,13]，摘要 118 字，surface_generation=1，下一请求 cache_read=3072）
- 命令 `python real_run.py --resume`：落盘 13 条事件 / 2533 字节 → 关会话 → 重开 → 续聊 ✓
  （header 序列 initial→resume；request_key 沿用；新 meter 锚点类型 usage=502；第二轮 cache_read=384，
  说明恢复后的历史仍能命中前缀缓存）
- 崩溃恢复真实验证 ✓：手工造"有 tool/call 无 tool/result 无 turn/end"的日志 →
  `store.open()` 补合成结果 → 用真实 provider 继续对话返回 200，且模型自己判断
  "100/4 是只读幂等，可重试"并算出 25.0（说明提示文案被正确理解，不是被无视）
- Harness 源码分析通过三条独立探索线交叉核对，文件/符号可直接查阅验证。

## 当前架构

已实现 15 个模块并可真实运行：llm / llm_openai / tools / context / session / request /
token_meter / compaction / memory / turn / waterfall / tool_pipeline / codec / persistence / repair，
由 core.Agent 串成一条 Loop，可选挂到磁盘日志上。
详见 ARCHITECTURE.md 第三节（3.1 真实 provider、3.2 工具流水线、3.3 记忆、3.4 turn 生命周期、3.5 持久化）。

## 下一步

1. 用户抄写 Phase 12 代码（重点：`_write_bytes` 的回滚、`repair._scan` 的三种清空时机、
   `view_generation` 的重算）
2. Phase 13：异步化决策（先定同步 vs async，再决定中断 / inbox / 流式怎么做）
3. 之后：World Adapter 或 Extension(MCP)（用户明确要求先把智能体做完）

## Phase 8 已知边界（诚实标注）

- Beam 模型（`beam-contributor`）在本地区被 403 RegionError 拒绝；当前默认 `deepseek-v4.1-flash`。
  切模型只需改 `.env` 的 `UA_LLM_MODEL`。
- 非流式；`reasoning_content` 只统计 token 不透传正文；`tool_choice` 固定 auto。
- usage 目前支持 `openai` / `anthropic` 两套记账口径；新 provider 需加一条分支 + 测试。

## Phase 10 已知边界（诚实标注）

- 记忆**只读**：模型不写记忆。Phase 10 没有文件工具，"模型自写"物理上做不到；
  等 `write_file` 就位后，写记忆就是普通文件写入，不需要专门 API。
- **单作用域**：只有 `workspace:default`。scope 是字段不是路径，接设备时加值即可。
- **无检索**：全文注入，靠 8KB 预算兜住。真正的按需检索（T3）未做。
- T2 归纳、T3 聚合、权限域隔离、`.local` 叠加层：全部未做。
- 缓存命中率是观测值（实测 0~3072 波动），计量不依赖它。

## Phase 11 已知边界（诚实标注）

- **只有日志语义，没有真正的取消**：`aborted` 枚举值存在但没有触发路径——
  cancel 需要检查点或 AbortSignal，那是 Phase 13 的事（同步阻塞下只能做到 step 之间）。
- **`blocked` 没有实现路径**：pre-step 目前只有压缩，它不会拒绝；dsh 是权限插件会拒。
- **`run()` 可能抛 `TurnTruncated`**：调用方必须显式处理，不能当返回值用。
- `max_steps` 是我们的保护，dsh 没有这个上限；所以 `max-steps` 这个取值是我们独有的。
- turn-usage 只统计 assistant 消息携带的 usage；provider 不报 usage 时 token 为 0，
  但 steps 仍然准确（"发了几次请求"和"报了多少 token"是两件事）。

## Phase 12 已知边界（诚实标注）

- **一次只能有一个写入者**：文件锁是 advisory（`msvcrt.locking` / `flock`），
  只约束"遵守同一套锁的进程"。POSIX 的 flock 在 NFSv3 上不可靠；
  Windows 的 msvcrt 区域锁按登录会话隔离。**没有实现只读打开**：
  `open()` 一律拿写锁，想只看日志请直接读文件。
- **没有压缩、没有多代格式并存**：dsh 用 `session.vN.jsonl` 支持多版本共存与迁移，
  我们只有 `format_version=1` 一种，版本不符直接拒绝（不迁移）。
- **没有删除 / 清理**：日志会一直堆积，和 dsh 一样"nothing deletes session files"。
- **没有 fork / checkpoint**：dsh 的 `buildForkSeed`、`session-checkpoint-policy` 未做。
- **`interrupted` 只由恢复路径产生**：运行时的 `abort` 仍然没有触发路径（Phase 13）。
- **崩溃修复不做"结果补偿"**：只是告诉模型"结果未知"，不会替它重放那个工具。
  真正安全的重放需要工具自己声明幂等性，那是工具契约层面的事。
- 恢复后**前缀缓存可能还有效**（实测 cache_read=384），但这是观测值不是保证：
  只要 header/system/工具集任何一处变了，前缀立刻作废。

## 环境备注

- 工作区根目录不是 Git 仓库；是否 `git init` 需用户决定。
- `_reference/deepseek-harness/` 是上一轮被中断的克隆残留（仅含 `.git`），未使用，待用户决定清理。
