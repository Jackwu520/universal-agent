# DECISIONS

> 重要技术选择的记录。没有用户的决定，不得擅自改变架构。
> 每条格式：问题 → 候选方案 → 优缺点 → DeepSeek Harness 的做法 → 我的推荐 → 我的决定 → 最终方案

- 最后更新：2026-12-01

## 决策状态总览

| # | 问题 | 状态 |
|---|---|---|
| D001 | 项目起点：剥离 HGA 还是另起骨架 | 默认采用 B（另起骨架），用户未显式确认 |
| D002 | LLM 接入方式 | 默认采用 C（mock 接口），用户未显式确认 |
| D003 | async 还是 sync | 默认采用 A（同步），用户未显式确认 |
| D004 | Tool 表示：函数注册还是 class | 默认采用 A（函数式注册），用户未显式确认 |

> 说明：2026-12-01 用户说"你直接写代码就是的，我照着抄"，故按我的推荐默认方案实现。
> 这四项属于"我的决定"栏由我暂定，用户可随时推翻；推翻后按本文件格式补记。
| D005 | 是否初始化 Git 仓库 | 待决定 |
| D006 | Memory 是否独立模块 | 待讨论（Phase 4+） |
| D007 | Event Bus | 延后 |
| D008 | Pydantic vs dataclass | 待讨论 |
| D009 | Context 组织方式 | 已实现 ContextBuilder（Phase 3），可演进 |
| D010 | Tool Result 数据结构 | 已实现统一 ToolResult（Phase 2），可演进 |
| D011 | 学习策略：省略式教学 vs 完整工程复刻 | **已决定：完整工程复刻**（2026-12-02 用户明确指示） |
| D012 | 代码演进规则：一次写完整 vs 渐进 | **已决定：渐进演进**（用户 2026-12-02 确认） |
| D013 | request header 的组成与 series 重置条件 | **已实现**（Phase 5），设计见下 |
| D014 | token 计量模型：纯估算 / 纯 usage / 锚点+增量 | **已实现**（Phase 6，按 Harness 混合模型） |

---

## D012：代码演进规则

- **问题**：LLM/Core 等文件是一次性写完整，还是后面慢慢加？
- **候选方案**：A. 一次性按 Harness 全量写完整；B. 渐进演进（能力增加用扩展，职责变化用整块重写）。
- **我的推荐**：B。理由：接口形状取决于需求（没有 token-meter 就不知道 usage 要什么字段）；一次写完整等于抄复杂度而不理解；测试是演进的安全网。
- **用户决定**：B（"可以"）。
- **最终方案**：**能力增加用扩展，职责变化用重写；每次重写保持全部测试绿，且不改变对上层暴露的接口。**

## D013：request header 设计

- **问题**：前缀缓存需要"请求构造条件可重建"，header 里放什么？什么情况重置 series？
- **候选方案**：A. header 只放 model；B. header 放 config + 工具 schema（Harness 做法），system 归消息；C. header 连 system 一起放。
- **DeepSeek Harness 的做法**：`EpochHeader = { config, adapterDefaults?, tools? }`，源码显式 `system?: never`；`canonicalHeader()` 把空工具列表变省略字段；`headerEquals()` 工具按顺序比较；`buildRequest()` 按 initial/resume/change/series 四种 reason 追加。
- **我们的决定**：B。system 不进 header，但额外记 `request/context.system_prompt_hash`——因为我们的 system 由 ContextBuilder 注入消息头部（Harness 是写进日志的 system/message），改 system 会改字节头，必须重置 series。
- **series 重置条件**：header 变 / system 指纹变 / surface_generation 变（压缩遮蔽）/ resume。同 Turn 内多 step 不重置。
- **最终方案**：`agent/request.py` + `Session.append_request_header/append_request_context/request_header()`。

---

## D011：学习策略——Harness 工程机制不再省略

- **问题**：此前为教学效率省略了 Harness 的前缀缓存、compaction、token-meter 等工程机制，只保留最小骨架。用户指出：这些工程实现不能省略，每个知识点都要完整学习并有代码实现。
- **候选方案**：
  - A. 维持省略式教学：进度快，但知识不完整（用户已否决）。
  - B. 完整工程复刻：每个 Harness 工程机制都作为正式 Phase 实现（request header/series、token-meter、compaction 全套、tool waterfall 流水线等），按依赖顺序逐个落地。
- **DeepSeek Harness 的做法**：这些机制在源码中真实存在（见 ARCHITECTURE.md 第 7 节）。
- **我的推荐**：B，但按依赖顺序分 Phase 实现，而不是一次性堆完。
- **用户决定**：B（2026-12-02 明确指示）。
- **最终方案**：B。实现顺序：Phase 4 Session 事件日志+投影（已完成）→ Phase 5 request header + 前缀缓存 → Phase 6 token-meter → Phase 7 compaction 触发器（basic + tool-result-pruner）→ 之后按原路线。

---

## D001：项目起点

- **问题**：以工作区已有的 `home-generative-agent-main`（LangGraph + HA，垂直绑定 Home）为素材剥离 Core，还是另起一个最小 Python 骨架、把 HGA/Harness 都当参考？
- **候选方案**：
  - A. 从 HGA 剥离：已有可运行代码，但深度绑定 Home Assistant + LangGraph + pgvector，剥离成本高，且"先理解后抽象"的目标容易被现有复杂度干扰。
  - B. 另起最小骨架：从零写，每行都理解；缺点是没有"真实可运行项目改造"的过程感。
  - C. 混合：从零写 Core，把 HGA 当作 World Adapter 的参照样本，后期模仿它的 adapter 思路。
- **DeepSeek Harness 的做法**：不适用（这是我们的项目组织问题）。
- **我的推荐**：B 或 C。理由：你的首要目标是理解 Agent Runtime，而 HGA 的核心价值在 Home 适配层，不在通用 Core。从零写 Core 更符合"先理解再抽象"。
- **我的决定**：待用户决定。
- **最终方案**：待定。

## D002：LLM 接入方式

- **问题**：第一阶段用哪种 LLM 接入？
- **候选方案**：
  - A. OpenAI-compatible API（需 API key，网络）
  - B. Ollama 本地（需本地服务）
  - C. 抽象接口 + mock 实现（无需任何外部服务，可离线测试循环逻辑）
- **DeepSeek Harness 的做法**：`LlmAdapter` 抽象 + 具体 provider（DeepSeek 适配器走 `/messages` SSE）。接口与实现分离。
- **我的推荐**：C 作为第一阶段，先定义一个最小 `LLM` 接口 + 一个确定性 mock，把 Agent Loop/Tool 逻辑跑通；确认接口稳定后再接真实 provider。理由：你的环境（Ollama/API/Docker）我尚未询问，mock 能立刻进入"写→跑→测→解释"闭环。
- **我的决定**：待用户决定。
- **最终方案**：待定。

## D003：async 还是 sync

- **问题**：Agent Loop 用同步还是 asyncio？
- **候选方案**：A. 同步（简单、易理解）；B. asyncio（并发工具调用、流式、I/O 密集）
- **DeepSeek Harness 的做法**：TypeScript 天然异步，`for await` 消费 LLM 流，工具用滚动池并发（默认上限 10）。
- **我的推荐**：A（第一阶段同步）。理由：教学优先，同步代码最容易看懂循环与工具结果回流；streaming/并发是后期增强项，不应污染第一阶段的 Core。
- **我的决定**：待用户决定。
- **最终方案**：待定。

## D004：Tool 表示

- **问题**：Tool 用函数注册还是 class？
- **候选方案**：A. 函数 + 装饰器/注册表（最接近 Harness 的 `defineTool`）；B. class 继承（每工具一个类）；C. dataclass descriptor + execute 函数
- **DeepSeek Harness 的做法**：`defineTool({...})` 返回 `ToolDefinition`（含 schema、execute、output、guidance），注册到 `ToolsService`。本质是基于 descriptor 的函数式定义，不是类继承。
- **我的推荐**：A。理由：贴近 Harness，且工具数量会很多，函数式定义最轻。
- **我的决定**：待用户决定。
- **最终方案**：待定。

## D005：是否初始化 Git 仓库

- **问题**：工作区根目录 `E:/industry-agent` 不是 Git 仓库，是否 `git init`？
- **候选方案**：A. 在根目录初始化（状态文件与所有项目一起版本化）；B. 待 Universal-Agent 子目录确定后再初始化；C. 暂不用 Git
- **DeepSeek Harness 的做法**：不适用。
- **我的推荐**：B。理由：根目录含大量第三方参考源码（64MB zip、解压目录、HGA、MQTT），初始化后仓库会很杂乱；等我们的项目目录确定再 init 更干净。但你的闭环流程要求 commit，所以需要你定。
- **我的决定**：待用户决定。
- **最终方案**：待定。

---

> 其余决策项在到达对应阶段时，按同样格式补充：先给方案与推荐，再由用户决定，不得先斩后奏。

## D014：token 计量模型

- **问题**：上下文压力怎么算？纯启发式估算、纯 provider usage、还是混合？
- **候选方案**：A. 纯启发式（简单，但中文/schema 系统性低估，会漂）；B. 纯 usage（真实，但压缩后滞后一个请求）；C. 锚点 + 增量（Harness 做法）。
- **DeepSeek Harness 的做法**：`estimate.ts` 固定密度（4 字符/token、块开销 4、角色开销 4）；`measure()` 用最近一次成功调用的 usage 当 baseline，只对锚点之后 surface 的有符号变化做估算；usage 小于完整启发式价格时拒绝当锚点。
- **我的推荐**：C。理由：A 会漂，B 会在压缩后显示滞后，C 兼顾真实性与实时性。
- **用户决定**：按 D011 的"完整工程复刻"直接实施（未单独反对）。
- **最终方案**：`agent/token_meter.py` 实现 C；usage 随 assistant 事件入日志以保证可回放；`measure()` 纯读；明确延后 route 图像定价、image offload、turn-usage。

## D015：压缩事务的形状与切点规则

- **问题**：压缩摘要应该写成一条事件（带 surface_op），还是拆成"记录 + 替换"两条？切点怎么选才不会破坏工具调用？
- **候选方案**：
  A. 单事件：一条 compaction/summary 同时记录摘要和 surface_op（我们 Phase 4 的做法）
  B. 双事件：compaction/summary 只记录，紧跟一条 user/message 承载 surface_op（Harness 做法）
  C. 不走事件，直接在 `derive_messages()` 里按规则跳过旧消息
- **DeepSeek Harness 的做法**：B。`commitCompactionBody()` 先 append `compaction/summary`（含 shadowedRange/shadowedSeqs/shadowedTokenCount/provider/model/usage），紧接着 append 一条带 `surfaceOp: {op:'replace'}` 的 `user/message`，然后 `compaction/end` 释放锁。切点由 `selectCompactableRange()` 决定：从尾部按 retainTokens 累加，再回退到 `toolPairingBalancedBefore()` 为真的位置。
- **我的推荐**：B。理由：A 把"审计事实"和"模型视图"压成一条，无法分别查询"这次压缩发生了什么"和"模型看到了什么"；C 违反 append-only 的可回放承诺（视图规则藏在代码里而不是日志里）。
- **用户决定**：按 D011（完整工程复刻）实施 B，并保留 `append_summary_with_replace()` 作为兼容封装（内部仍写完整四事件）。
- **最终方案**：`agent/session.py` 提供 append_compaction_start/summary/replace/end；`agent/compaction.py` 的 `Compactor.compact()` 串起事务。三条硬约束由测试守住：
  1. `compaction/summary` 无 surface_op、无 message（不进视图）；
  2. 区间两端必须是工具配对平衡切点（否则拆坏 tool_call/result 对）；
  3. 摘要必须比被遮蔽内容小，否则抛错并写 `compaction/end(error)`（防压缩死循环）。
- **副作用（已知）**：摘要的固定框架（preamble + 标签）约 40+ token，因此压缩短区间必然亏本——这是正确行为，也是 Harness 用 80%/16% 比例的目的。


## D016：真实 provider 选型与密钥管理

- **问题**：Phase 8 要接真实 LLM，用哪个 provider、怎么放 key、怎么选模型？
- **候选方案**：
  A. 本地 Ollama（无 key、可离线，但要装运行时、吞吐低、与用户的 Go 额度无关）
  B. 用户提供的 OpenCode Go 网关（OpenAI-compatible `/chat/completions`）
  C. 官方 SDK（`openai` / `httpx`，需要新增依赖）
- **实测事实**（2026-12-02，同一 key）：
  - `beam-contributor`（用户点名的 Beam 免费模型）→ **403 RegionError**：`This model is not available in your country`
  - `iceman-contributor-free` → 400：需在控制台开启"允许训练数据的付费端点"
  - `deepseek-v4.1-flash` → 200，支持 tools，1M 上下文，$0.15/M input
  - 网关要求 `x-opencode-session`，缺失返回 400 `MissingSessionID`
  - 默认 `Python-urllib` UA 被 Cloudflare 拦（HTTP 403 / error 1010）
- **我的推荐**：B，但把"模型"做成配置项而不是写死。
- **用户决定**：用户指定该网关并要求"选这个模型测试 beam"；Beam 被区域拒绝后，我按其"测试真实链路"的目标改用同协议的 `deepseek-v4.1-flash`，并保留一行配置即可切回。
- **最终方案**：
  - 零新增依赖，标准库 `urllib` 实现传输；传输函数可注入，测试离线。
  - key 写 `.env`（`UA_LLM_*`），`.env` 与探测产物加入 `.gitignore`；进程环境优先于文件。
  - `OpenAIConfig.from_env()` 缺任一必填项直接报错，不给 key 编默认值。
- **代价（已知）**：非流式；`reasoning_content` 只计数不透传；地区限制导致 Beam 系列不可用。

## D017：LLM seam 增加 request_key（路由亲和）

- **问题**：会话黏性路由头应该由谁提供？这关系到前缀缓存能否真正命中。
- **候选方案**：
  A. 适配器内部自造 UUID（实例级；重启/多实例后不黏，语义漂移）
  B. Agent 生成、随 `chat()` 传入（一次会话一个稳定值，可重放）
  C. 把会话 id 写进 system prompt（污染字节前缀，反而破坏缓存）
- **DeepSeek Harness 的做法**：`LlmAdapter.stream(request)` 接收请求上下文，路由/粘性由 adapter 层处理；
  前缀复用由 `request/header` + series 判定。两者是不同层的问题。
- **我的推荐**：B。理由：会话身份属于 Agent，传输细节属于适配器；C 是自毁缓存。
- **用户决定**：按 D012"能力增加用扩展"直接实施（未反对）。
- **最终方案**：
  - `LLM.chat(messages, tools, request_key=None)`；`Agent` 用 `uuid4().hex[:16]` 生成一个稳定值。
  - 适配器只在 `session_header` 配置了的时候发送它（默认不发送，避免给别的 provider 塞无意义头）。
  - `MockLLM` 接受并记录 `last_request_key`，可断言"同一 Agent 的所有请求同一 key"。
- **验证**：`tests/test_llm_openai.py::test_tool_roundtrip_and_request_key` 断言一次工具往返的两次 HTTP
  请求带同一个 key；实测第二轮 `cached_tokens=768`（长前缀 + 3s 间隔）。


## D018：usage 记账口径抽象（openai / anthropic 双 schema）

- **问题**：`_map_usage` 里写死的 `input = prompt − cached − cache_write` 只对 OpenAI 语义成立。
  接 Anthropic 风格 provider（或转卖 Claude 的网关）会算出 0/负数，消耗全错。
- **候选方案**：
  A. 现在就抽象：`usage_schema` 配置 + 两个映射函数，测试锁住"同一笔调用两种口径结果相同"
  B. 等接第二个 provider 再改（YAGNI）
  C. 用启发式猜：看有没有 `prompt_tokens_details` 决定是否做减法（隐式、不可控）
- **DeepSeek Harness 的做法**：`llm-deepseek/src/translate.ts` 用**逐 provider 的字段映射表**
  （`input_tokens→inputTokens`、`cache_read_input_tokens→cacheReadTokens` …），
  不同 adapter 各自实现一份，而不是一个通用公式。
- **我的推荐**：A。理由：用户已在换 provider（Beam→deepseek），换 provider 是常态；
  C 看似省事，但字段可能同时存在，猜错就是静默算错账。
- **用户决定**：用户选 A（"可以先抽象，弄完我再开始阶段9"）。
- **最终方案**：
  - `OpenAIConfig.usage_schema`（`openai` 默认 / `anthropic`），来自 `UA_LLM_USAGE_SCHEMA`；
    在 `__post_init__` 校验，未知值直接 `LLMError`（配置期失败，而不是运行期静默）。
  - `_map_usage(usage, schema)` 分派到 `_map_usage_openai` / `_map_usage_anthropic`；
    wire 格式与记账口径是两个独立维度（OpenAI wire 转卖 Claude 时会错位）。
  - 不变量：`total()` 必须等于 provider 的"输入总量 + 输出"，两条路径都成立。
- **验证**：`TestUsageSchema` 9 条：同一笔调用双口径结果相等、anthropic 不减法、
  全缓存时 input=0 属正常、cache_creation 计数、未知 schema 双向拒绝、`from_env` 读取与默认值。


## D019：工具流水线的形状（waterfall + guards + 审批）

- **问题**：把权限、审批、超时、结果改写加在哪一层？加在 Agent 循环里，还是包在工具调用外面？
- **候选方案**：
  A. Agent 循环里写 if/else（最快，但策略与循环耦合，加一种策略改一次循环）
  B. 责任链（一个 handler 处理完返回，下游看不到）
  C. waterfall 洋葱链 + 独立 guard 层 + 审批 seam（Harness 做法）
- **DeepSeek Harness 的做法**：`pipeline.ts` 三阶段（prepare/dispatch/complete），
  `ctx.waterfall('tools/pre-execute')` 产出 `PreToolDecision`，之后 `checkGuards()`，
  `ask` 交给 `approval.request()`；`post-execute` 产出 `PostToolDecision`
  （accept/block）；`batch.ts` 用"独占屏障 + 滚动并发池"调度。
- **我的推荐**：C。理由：B 无法实现"包裹"（超时/计时/改写都需要前后都插一脚），
  A 会让每加一条策略就动一次主循环，且策略顺序不可控。
- **用户决定**：用户说"可以"（同意进入 Phase 9）。
- **最终方案**：
  - `agent/waterfall.py`：`run_waterfall(stages, context, terminal)`；不调 `next()` = 否决；
    `next()` 只能调一次（双调用会执行两遍工具）。
  - `agent/tool_pipeline.py`：`ToolPipeline.prepare/dispatch/complete` + `run_batch`。
  - 顺序固定：**策略 → 审批 → guard**。guard 是硬约束，必须在插件放行之后检查。
  - `ask` 无审批通道 → deny（安全默认值），四种 outcome 都映射成结构化拒绝码。
  - `post.accept` 不允许同时替换 content/value，也不允许用 value 洗白失败结果。
  - 并发 fail-closed：只认 `is_concurrency_safe(...) is True`；异常/未声明/False 一律独占。
  - Agent 默认构造一条"无策略"管线，行为与 Phase 2 完全一致（118 个旧测试全绿）。
- **代价（已知）**：Python 线程不可杀，超时只能"先返回"；无 AbortSignal、
  scope 分层 guard、toolStep、嵌套 PTC。


## D020：记忆的形态（文件 + 结构化记录，只读）

- **问题**：记忆存在哪、谁写、怎么进上下文？
- **候选方案**：
  A. 文件型：读 `AGENTS.md`/`MEMORY.md`，注入成消息（复刻 dsh `agent-instructions`）
  B. 工具型：`memory_write`/`memory_search` 两个工具，模型自主读写（复刻 memory MCP）
  C. 摘要沉淀：把压缩摘要持久化，新会话注入
- **DeepSeek Harness 的做法**：两条路分开。静态的 `agent-instructions` 在
  `packages/context/`（读 AGENTS.md/CLAUDE.md → 基线消息 + delta 事件）；
  动态的走 MCP，在 `packages/mcp/`，框架只桥接不负责存储。
- **WorkBuddy 的做法**（用户追问）：三层——服务端自动档案（只读注入）、
  `conversation_search`（检索历史）、本地 `MEMORY.md` + `.workbuddy/memory/日日志`。
  写入不靠专门 API，就是普通文件写入，靠"什么时候该记什么"的规则约束。
- **我的推荐**：A 现在做，B 留给 Extension。理由：记忆"进上下文"是框架职责，
  记忆"可被检索"是扩展职责；先做 B 会让 Extension 阶段没东西可做，
  也会提前实现一套只有 MCP 才需要的东西。
- **用户决定**：选 A（文件型）+ 结构化记录（不是纯 Markdown 直读）。
- **最终方案**：
  - `MemoryRecord(tier, scope, key, value, source, section, expires_at)` 是系统模型；
    Markdown 只是它的一种物化格式。`## 小节` + `- key: value` + `<!-- k:v -->` 元数据。
  - 文件约定：`AGENTS.md`(T0) + `MEMORY.md`(T1)，都在工作区根。
  - 只读：模型不写记忆。Phase 10 没有文件工具，"模型自写"物理上做不到；
    等 `write_file` 就位后，"写记忆"就是普通文件写入（WorkBuddy 同款），
    不需要 `memory_write`。
- **代价（已知）**：无检索（全文吃预算，靠 8KB 上限兜住）；单作用域；
  模型不会主动记（依赖人编辑文件）。

## D021：记忆的两条硬约束（压缩保护 + 投影取代）

- **问题**：记忆注入后，会不会被其他机制悄悄吃掉或重复？
- **发现两个会静默出错的地方**：
  1. **压缩会吞掉基线**。基线是日志第一条，而 `select_compactable_range`
     正是从最老的开始选。不保护的话，第一次压缩就把它遮了——
     而且**不报错**，表现是"模型突然忘了用户是谁"，看起来像模型变笨。
  2. **旧基线留在视图里**。更新是追加式的，日志里会同时躺着新旧两份基线。
     模型可能把两套规则叠起来执行。
- **候选方案**：
  A. 给事件加 `protected` 标记，压缩跳过；投影层加"同 key 只留最后一条"
  B. 用 `surface_op`（区间遮蔽）表达更新——**不可行**：update 追加在尾部，
     要遮的是头部那条，中间隔着正常对话，区间会连对话一起吞掉
  C. 压缩时把基线"重新注入"一遍——治标不治本，且每压一次就多一份记忆
- **最终方案**：A。
  - `SessionEvent.protected`：压缩选区间时跳过头部保护区；区间内若夹着
    protected 事件，切点回退到它之前（宁可少压，不能吞记忆）。
  - `SessionEvent.supersedes`：同 key 的事件投影时只保留最后一条。
    memory/update 同时 `surface_generation += 1`（视图确实被改写，series 必须重置）。
- **用户决定**：用户提出"要分层、分档分类"（设备接入视角），
  并确认"结构化记录 + 只做 T0/T1"。两条约束是实现细节，按 D012 直接加。
- **验证**：`TestCompactionProtection` 两条（基线不被遮、中间 update 封顶区间）；
  `TestSync` 三条（取代后视图只剩一份、surface_generation +1、基线在最前）。

## D022：结束原因的承载方式（事件 + 异常，而非字符串）

- **问题**：max_steps 用尽、输出被截断、被取消——这些"没干完"的状态该由什么承载？
- **原状（有缺陷）**：`return "达到最大步数，停止（防止无限循环）。"`
  返回值是 str，和模型正常回答没有区别；日志里也没有任何事件。
- **候选方案**：
  A. 保持字符串返回，只在日志里加标记
  B. 返回一个结果对象（`RunResult(content, end, usage)`），改变 run() 签名
  C. 正常完成返回 str，异常结束抛异常；结束原因一律写日志事件
- **DeepSeek Harness 的做法**：`turn/end {turn, reason}`，`reason` 是 union
  （completed / max-tokens / blocked / aborted / interrupted / error）。
  它不抛异常——因为它是长驻进程，`kick()` 把失败收在驱动程序边界上，
  `turn/end` 就是唯一的权威记录。而且它**没有 max steps**。
- **我的推荐**：C。理由：A 会让调用方继续忽略（现在的 bug 就是这么来的）；
  B 是全局签名变更，所有调用方和 212 个测试都要改，收益却只是"多一个字段"；
  C 只在"会被静默当成答案"的那一种结束上抛异常，其余走日志——
  精准打击，改动局部。
- **用户决定**：选 C（"记 reason，并抛异常"）。
- **最终方案**：
  - `TurnEndKind` 六种 + `TurnEnd(kind, reason, failure, detail)`，`to_payload()` 省 None 字段。
  - `completed` 返回 str；`max-tokens` 仍返回 str 但日志里是 `ok=False`；
    `max-steps` 记日志后抛 `TurnTruncated(turn, max_steps, content)`；
    `error` 记日志后原异常继续传播；`aborted` 留到 Phase 13。
  - `max-tokens` **粘性**：`sticky_merge()` 保证后续 step 不能把它降级成 completed。
- **代价（已知）**：`run()` 现在可能抛 `TurnTruncated`，调用方要显式处理；
  `blocked` 还没有触发路径（pre-step 只有压缩，不会拒绝）。

## D023：turn/end 的用量键叫 turn_usage

- **问题**：整轮聚合用量放哪，叫什么？
- **踩到的坑**：第一版写成 `payload["usage"]`，和 `assistant/message` 的
  `payload["usage"]`（单次调用，TokenUsage 对象）同名。一条现成测试
  （`test_usage_recorded_in_log_is_replayable` 按 `"usage" in payload` 找事件）
  立刻从 1 变成 2，把整轮聚合当成了又一次调用。
- **候选方案**：
  A. 改名 `turn_usage`；
  B. 保留 `usage`，让所有消费方按 kind 过滤。
- **选 A**。理由：B 把"区分两种东西"的责任推给每一个消费者（重放、报表、审计、
  将来的持久化），漏一个就静默算错；A 只需要改一行。
  同名不同物是设计缺陷，不是命名洁癖。
- **推广**：`payload` 的键是全日志共享的命名空间，加键前先问"这个名字在别的事件里
  是不是已经是另一个东西"。

## D024：存储形态选纯 JSONL，每事件 fsync 并支持回滚

- **问题**：会话日志用什么物理格式？什么时候落盘？
- **核实到的 Harness 行为**：默认 zstd 分帧（每批一批帧 + fsync）；
  `compression: 'none'` 时是纯文本行；写失败**回滚文件长度**；
  `create()` 不写盘，第一次 append 才物化。
- **候选方案**：
  A. 纯 JSONL 单文件（每事件一行 + fsync）
  B. JSONL + zstd 帧（dsh 默认）
  C. SQLite
  D. 双写（JSONL 主 + SQLite 索引）
- **评估**：
  B 体积小 3~5 倍，但 Python 3.13 **没有** `compression.zstd`（3.14 才有），
  要引第三方库；且日志不可直接阅读，调试成本立刻上升。
  C 的 SQL 天然允许 UPDATE，append-only 语义要自己在应用层重新守一遍，
  遮蔽与 seq 校验也得再实现——等于把已经写对的东西再写一遍。
  D 多一份一致性负担。
- **用户决定**：A（纯 JSONL 单文件），fsync 选"每个事件都做"。
- **实现要点**：
  - `create()` 不碰磁盘；第一次 `append` 才写 header 行并 fsync。
  - `_write_bytes()` 失败 → `truncate` 回写入前长度。**报成功却丢了比报失败更糟**。
  - 先落盘成功才进内存（`Session._append`），所以写失败时内存与磁盘严格一致。
    这一条比 dsh 更严格——它是异步批写，只能在批次粒度上保证。
- **代价（已知）**：每事件 fsync 在慢盘上约 1~5ms；教学项目量级可忽略。
  真要提速，把 `SessionStore(fsync=False)` 传下去即可，回滚机制不变。

## D025：崩溃修复完整复刻，`interrupted` 加回 TurnEndKind

- **问题**：进程死在轮次中途，日志尾部怎么处理？
- **Phase 11 遗留缺陷**：`TurnEndKind` 里用 `max-steps` 顶了 dsh union 中
  `interrupted` 的位置。但"撞上步数上限"（进程活着、上下文完整）和
  "进程没了"（可能留下已执行未记录结果的工具）是两件不同的事，
  混成一个取值，恢复逻辑分不清"要不要按未知副作用处理"。
- **候选方案**：
  A. 完整复刻 dsh：补 tool/result（区分已开始/未开始）+ step/end + turn/end{interrupted}
  B. 只补 turn/end
  C. 丢弃未闭合的整轮
- **评估**：B 会在日志里留下悬空 tool_call，**恢复后第一次请求直接被 provider 400 拒绝**
  （我们已用真实网关验证过这条路径：补上之后 200，模型正确判断"100/4 是只读幂等，可重试"）。
  C 会抹掉真实发生过的副作用（可能已经发过邮件、下过单）。
- **用户决定**：A。
- **实现要点**：
  - `repair.py` 的 `_scan()` 跟踪 open_turn / open_step / pending calls；
    `step/end`、`turn/start`、`turn/end` 三个边界清空 pending（保守：相信边界事件）。
  - 两种未结算用**不同文案**：有 `tool/call` → "结果未知，只读或幂等才可重试，
    可能有副作用先核实外部状态"；没有 → "并未执行，可重试"。用同一句话会让模型重复下单。
  - 合成结果带 `payload.synthetic=True` + 错误码，**与真实工具结果可区分**：
    "工具失败了"和"我们不知道工具做了什么"是两件事，混在一起工具失败率就统计错了。
  - 修复是幂等的：第二次打开时日志已平衡，不会再补一遍。

## D026：codec 用 `$t` 类型标签，未知事件原样透传

- **问题**：`SessionEvent.payload` 里混着 `TokenUsage` / `RequestHeader` /
  `RequestContext` / `TurnEnd` / `tuple`，怎么保证"写出去什么样、读回来就什么样"？
- **候选方案**：
  A. 每个 kind 手写编解码函数
  B. 通用递归编解码 + `$t` 类型标签
- **评估**：A 的问题是"加一个字段要改两处"，漏一处的后果是那个字段静默消失
  （JSON 少一个 key，读取方拿到 None，不报错）——持久化最典型的 bug 就是写读不对称。
  B 的代价是日志里多几个 `$t` 标签，换来新增 payload 类型只改两个函数。
- **选 B**。
- **未知事件的规则**（对应 dsh `storage-contract.ts`）：
  - 不认识且未标 `ignorable` → **拒绝解释整个日志**。猜错的后果是重建出一个
    看似正常、实际错误的会话，比打不开更糟。
  - 标了 `ignorable` → 保留成 raw 事件，写回时**原样输出**，不丢弃。
    丢弃会让 seq 断号，而 seq 是遮蔽区间的地址，断号 = 压缩遮错位置。
- **实测守住的坑**：`shadowed_range` 必须保持 tuple。变 list 不会报错，
  直到某天用它当区间切消息才炸在不相干的地方。
