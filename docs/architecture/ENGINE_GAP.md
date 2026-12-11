# 引擎内核差距审计

> 对照对象：DeepSeek Harness 的**引擎内核**三层域 —— `core` / `llm` / `context`，
> 共 **26 个包 / 205 个源文件 / 39,536 行**（占 dsh 全仓 5%）。
> 我们这边对应的是 `core/` 6 包 + `agent/tools` + `agent/runtime`，共 **57 个文件 / 8,736 行**。
> 规模差 4.5 倍 —— 这个倍数不重要，重要的是下面哪一行的状态是红的。
>
> 快照 2026-12-10。**本文件是一份体检报告，不是长期文档**：每修完一条就把那一行划掉，
> 全部修完后它应该被删掉，而不是被维护。能力视图见
> [`ARCHITECTURE.html`](ARCHITECTURE.html)，dsh 全景见 [`DSH_ARCHITECTURE.html`](DSH_ARCHITECTURE.html)。

---

## 0. 判定口径

不要用"dsh 有、我们没有"当结论。26 个包里有一半是 **DeepSeek 官方 API 的线路活**
（账号、key、pi-ai 双实现、插件清单），跟"引擎形状"无关。所以每个包只判四种状态：

| 判定 | 含义 | 要不要动 |
|---|---|---|
| **骨架缺失** | 我们这边连对应概念都没有 | 看它是否改变了能力，不是就 ⏭️ |
| **有件没接线** | 类型/函数写好了，但生产代码从不调用 | **最该修**，零件已经在仓库里躺着 |
| **有实现但不合规** | 跑得通，但违反了自己文档里写的约束 | 修，通常是 bug |
| **有意不同** | 我们主动做的另一个选择 | 不抄，但要写清理由 |

**方法**：先用 `docs/architecture/research/DSH_ENGINEERING/` 逐包读 dsh 的源码级设计，
再逐个到我们代码里找对应物。找到之后**必须再查一次调用点** —— 这一步抓出了本次
最严重的两个问题，两个都是"代码在、但没人用"。

---

## 1. 26 包逐个对照

行数栏：dsh 的包行数 → 我们对应物的行数。

### 1.1 `core` 域（10 包 / 16,268 行）

| dsh 包 | dsh 行 | 我们的对应物 | 我们行 | 判定 |
|---|---:|---|---:|---|
| `dsh-tools` | 4,537 | `agent/tools/{executor,registry,types,spill,stages}.py` + `builtin/` | 2,161 | 🟡 三个 stage 已接（见 §2.2）；`tools/execute` 仍未接 |
| `dsh-session` | 3,863 | `core/session/`（events/surface/projection/store/log/repair） | 1,727 | 🟡 surface replace 做对了；缺 4 个派生状态（见 §3.4） |
| `dsh-agent-loop` | 2,397 | `agent/runtime/agent.py` | 895 | 🟡 `agent/pre-step` 有了（turn 可零 step）；仍缺 turn-stopping、max-tokens 粘性 |
| `dsh-agent` | 1,846 | `agent.py` + `inbox.py` | 980 | 🟡 followup/steer 有；缺 `inject`（不唤醒的注入）、`agent/status`、`whenIdle` |
| `dsh-tool-registry-ptc` | 1,819 | 无 | 0 | ❌ PTC 完全没有（见 §5.1） |
| `dsh-system-prompt` | 1,133 | `agent/runtime/prompt.py` + `agents_md.py` | 290 | 🟡 **有意简化**：不做 section 增量入院，但每次变化都会落一条 `system/message`（见 §2.1） |
| `dsh-scope` | 486 | 无 | 0 | ❌ 没有分域注册原语（见 §3.3） |
| `dsh-agent-default-model` | 113 | `core/llm/registry.py` | — | ✅ 够用 |
| `dsh-agent-tool-presentation` | 54 | 无（上游已废弃） | 0 | ⏭️ 不抄 |
| `dsh-tool-registry-native` | 20 | `registry.py` 本身就是 native | — | ✅ |

### 1.2 `llm` 域（9 包 / 18,398 行）

| dsh 包 | dsh 行 | 我们的对应物 | 我们行 | 判定 |
|---|---:|---|---:|---|
| `dsh-llm` | 4,273 | `core/llm/{types,fold,adapter,registry}` | 551 | ✅ **七种 chunk 齐了**、终结 chunk 归一化也对了 |
| `dsh-llm-deepseek` | 5,175 | `core/llm/openai_compat.py` | 588 | 🟡 一个通用 OpenAI 兼容适配器服务所有 provider（见 §4.3） |
| `dsh-llm-pi-ai` | 5,978 | 无 | 0 | ⏭️ 它是 DeepSeek 适配器的设计验证孪生体，我们没有这个问题 |
| `dsh-token-meter` | 1,627 | `core/llm/meter.py` | 47 | 🔴 只能事后记账，不能事前估算（见 §3.2） |
| `dsh-llm-retry` | 334 | `core/llm/retry.py` | 73 | 🟡 重试有且落盘（`llm/retry` 事件）；但它硬编码在 loop 里，不是挂在钩子上的策略 |
| `dsh-deepseek-llm-api-extensions` | 308 | 无 | 0 | ❌ 共 55 行就能补的扩展点（见 §5.4） |
| `dsh-llm-deepseek-account` | 272 | 无 | 0 | ⏭️ 我们是 API key 模式 |
| `dsh-llm-deepseek-api-key` | 198 | `registry.py` 读环境变量 | — | ✅ |
| `dsh-plugin-package-inventory-deepseek` | 233 | 无 | 0 | ⏭️ 那是给插件市场用的 |

### 1.3 `context` 域（7 包 / 4,870 行）

这一域我们几乎是空的，但它**最便宜**：全部是"往上下文里加一段有时效的事实"，
没有一个包需要改 loop 的结构。

| dsh 包 | dsh 行 | 我们的对应物 | 判定 |
|---|---:|---|---|
| `dsh-agent-instructions` | 2,240 | `agent/runtime/agents_md.py`（123 行） | ✅ 补上了核心：层级 + 预算 + 每轮重读（见 §2.4） |
| `dsh-session-reference` | 1,053 | 无 | ❌ 跨会话引用（"上次那个会话说了什么"） |
| `dsh-file-reference-local` | 523 | 无 | ❌ `@file` 的解析与模糊索引 |
| `dsh-time-context` | 497 | **塞在 system prompt 里** | 🟡 只到日期，不再每分钟变；per-step 时间仍未做（见 §2.1） |
| `dsh-tmux-context` | 272 | 无 | ⏭️ 我们不做 tmux |
| `dsh-harness-dev-context` | 173 | 无 | ⏭️ dsh 自指用的 |
| `dsh-file-reference` | 112 | 无 | ❌ `@file` 的语法契约（与上面 523 行那个是一对） |

---

## 2. 四个 P0：不是"少了功能"，是"事实层破了"

> **已全部修复**（2026-12-10）。逐条改动与验证方式见 §7。下面保留的是**当时的诊断**，
> 不要按它去读代码——它描述的是修之前的样子。

### 2.1 System prompt 从不入日志，而且每一步重建 ✅

这是本次审计里最重的一条，两个独立的问题咬在一起。

**问题 A：`system_message()` 有定义，零调用。**

```python
# core/session/log.py:158
def system_message(self, text: str) -> SessionEvent:
```

全仓库 `grep` 结果：**`src/` 和 `tests/` 里一次都没调用过**。

于是 `system/message` 事件（`events.py:54` 里声明为 surface 事件）永远不存在。
系统提示是在请求装配时临时拼出来的：

```python
# agent/runtime/agent.py:679
def _messages(self, spec: CallSpec) -> list[Message]:
    return self._context.build(self._system(spec), self._log.surface())
```

后果是 dsh 那条最重要的不变量在我们这里**对 system 不成立**：
`deriveMessages()` 重放出来的消息，比模型当初实际看到的**少了一整条 system**。
事后想回答"这一步模型到底被告知了什么规则"——日志里没有答案。

**问题 B：`now` 精确到分钟，每一步都变。**

```python
# agent/runtime/agent.py:689
now=self._clock.now().strftime("%Y-%m-%d %H:%M %Z"),
```

`prompt.py` 自己的文档第三段写着：

> 它必须**确定性**：同样的状态必须产出同样的字符串，否则 provider 的前缀缓存永远打不中，
> 每一轮都在按全价重算输入 token。

而 `%H:%M` 让这句话每分钟就假一次。dsh 把时间放进 `dsh-time-context`
（497 行，**per-step 的 durable context**），正是为了不污染 system 前缀。

**这两件事必须一起修**，因为它们共用同一个出口：给 system/上下文一个**能被记录的位置**。
拆成两步做，第一步改完会发现没有地方记。

### 2.2 拦截链只存在于测试里：`waterfall` 零调用 🟡

`core/kernel/events.py` 写得相当好，三档派发语义区分得清清楚楚：

| 档位 | 语义 | 生产调用次数 |
|---|---|---:|
| `emit` | 隔离，副本型监听者 | 13 |
| `serial` | 不隔离，串行钩子 | **0** |
| `waterfall` | 决策链，每个 handler 可改写值 | **0** |

`waterfall` 只在 `tests/test_kernel_events.py:78,92` 被调用过两次。
也就是说整个决策链能力**是一个被测试覆盖、但没有任何生产代码使用的零件**。

代价很具体：dsh 的七个关键 stage，当时**一个插口都没有**。现在前三个接上了：

| dsh 的 stage | 它用来干什么 | 修之前 | 现在 |
|---|---|---|---|
| `tools/pre-execute` | 权限、沙箱、hooks 在这里改写入参 | 无（`Policy` 只能放行/拒绝，不能改参） | ✅ `executor._pre_execute` |
| `tools/execute` | 环绕 dispatch：超时、重试、指标 | 无（超时写在 `ToolDefinition.timeout_s`，不可插拔） | ❌ 仍未接 |
| `tools/post-execute` | 接受 / 屏蔽 / 替换结果 / 加 context | 无 | ✅ `executor._post_execute` |
| `agent/pre-step` | **拒绝这一步进入**（turn 可以有零个 step） | 无 | ✅ `agent._enter_step` |
| `agent/turn-stopping` | 自然停止前的最后检查点 | 无 → 所以只能靠 `max_steps` | ❌ 仍未接 |
| `agent/request-error` | 重试策略的挂载点 | 无（重试硬编码进 `stream_with_retry`） | ❌ 仍未接 |
| `llm/stream` | 流式拦截 | 无 | ❌ 仍未接 |

**这条比"缺某个功能"严重**：它意味着我们所有扩展（MCP、Skill、world、子代理）
只能通过直接调 Python 对象来生效，没有一条统一的、可组合的、能拒绝的缝。
`agent/extensions/mcp.py` 有 677 行，它是靠"注册工具"生效的——一旦需要
"在工具执行前改一下参数"，现在的架构没有位置放。

### 2.3 预算裁剪静默进行，和压缩是两条路 ✅

`agent/runtime/context.py:120` 在超预算时**直接丢掉最早的整组消息**：

```python
while total > budget and len(units) > self._min_units:
    removed = units.pop(0)
```

然后往 system 里补一句"更早的 N 组消息已省略"（`context.py:132`）。

三件事同时发生了，但没有一件被记录：

1. 模型看到的历史与日志不一致 → **事实层破了**（同 §2.1）
2. 被省略的消息里可能有工具调用对，被整组丢掉是对的；但也可能是关键指令
3. 补的那句话进了 system → **又改了一次前缀** → 缓存再次失效

而真正做了记账的压缩（`compaction` 事件 + `surface.replace` 区间）在
`agent.py:345`，它是**另一条路**。于是同一个会话里有两套"让上下文变短"的机制：
一套可回放，一套不可回放。

dsh 只有一条：任何"让模型少看到东西"的动作，都必须是一条**追加的 surface 事件**。

### 2.4 没有任何 AGENTS.md 加载器 ✅

dsh 为这件事写了 2,240 行（`dsh-agent-instructions`），我们 **0 行**，
`grep "AGENTS.md|CLAUDE.md"` 在 `src/` 下无任何命中。

这不是"少一个便利功能"。现在模型要知道项目约定，只能靠：
- 用户每轮在对话里重复
- 或者它自己 `read_file` 去翻——而翻不翻得中全看它猜得准不准

`prompt.py` 里 `IDENTITY` 和 `RULES` 是写死的通用规则，一个字节都不认识当前项目。
这也是"审计不了代码"那个老问题的另一半：**模型和我们看的是同一份目录，但它没有
那份目录的说明书**。

---

## 3. 三个 P1

### 3.1 四个钩子缺位（pre-step / turn-stopping / inject / status）

`inbox.py` 做出了 next-turn / next-step 两条队列，语义分得很清楚，这已经比大多数实现好。
缺的是 dsh 的第三种：

| 方法 | 唤醒驱动 | 落地时机 |
|---|---|---|
| `followup` | 是 | 下一个 turn |
| `steer` | 是 | 下一个 step |
| **`inject`** | **否** | 下一个**已被接纳**的 step，作为 user 消息 |

`inject` 不唤醒是有意义的：它让"顺便告诉你一件事"不会把空闲的 agent 叫醒开始干活。
我们现在只能用 `steer` 模拟，代价是可能凭空启动一轮。

`agent/status`（running/idle）缺失的后果是观测层答不出"这个 agent 现在在忙吗"——
`jobs.py` 有任务级状态，但 agent 级没有。

### 3.2 TokenMeter 只能事后记账

47 行 vs 1,627 行。我们现在只有：

```python
def record(self, usage: Usage) -> None   # 累加
def _pressure(self, usage) -> float      # 用**已发生**的 usage 算压力
```

缺的是"请求还没发，先估一下多大"。直接后果在 `agent.py:430`：

```python
if exc.code == ErrorCode.CONTEXT_OVERFLOW and not overflow_retried:
```

**压缩是被 400 错误触发的。** 也就是说：先付一次注定失败的请求钱，再压。
dsh 用启发式估算 + usage 锚点校正，在发出去之前就该知道要压了。

### 3.3 没有 Scope，子代理能力集靠 tuple 透传

`core/scope` 486 行，我们 0。现在的做法是 `task.py:111` 传一个
`capabilities: tuple[str, ...]`。

差别在"能力集什么时候确定"：
- 传 tuple：调用方在**调用那一刻**决定
- scope：在 agent **创建窗口**里由创建者组装，创建完就固定，子代理不继承

后者能保证"这个子代理能做什么"是一次性确定的事实，而不是每层调用各自的判断。
现在只有一个子代理入口（`task`），还不会出事；等出现第二、第三个入口时，
"某个工具为什么这个子代理能用"就会变成需要读三个文件才能回答的问题。

---

## 4. 三个 P2

### 4.1 PTC：把工具变成 SDK

`dsh-tool-registry-ptc` 1,819 行 + `ptc-runtime` 4,890 行 = 6,709 行。
收益是 schema 成本从 O(n) 降到 O(1)、循环在程序里做、中间结果不进上下文。

代价是它需要一个 JS/Node 沙箱——这正是我们还没有的东西。
**建议：等 §2.2 的 `tools/execute` 钩子做完再考虑**，因为 PTC 的子调用要复用同一条流水线。

### 4.2 `prepareCall` + `request/header`

dsh 把"选适配器"和"发请求"拆成两段，理由是 `request/header` 要记 `adapterDefaults`
（从具体适配器物化出来的有效字段），而不是调用方猜的值。

我们现在 `adapter_for(spec.provider)`（`agent.py:407`）在 dispatch 前一刻取，
没有 header 事件。所以"这次请求到底用了什么 temperature / max_tokens"查不到。
和 §2.1 是同一类问题：**关于请求的事实没有落盘**。

### 4.3 请求不深冻结

`LlmRequest(StrictModel)` 可变（`StrictModel` 只设了 `extra="forbid"`，没有 `frozen=True`）。
dsh 的做法是 loop 构建的请求到达适配器时已 `deep-freeze`，**只有取消信号是活的**。

现在适配器（`openai_compat.py`）如果原地改了 request，日志和实际发出的请求就会分叉，
而且不会有任何报错。

---

## 5. 有意不同：这几条不要抄

| 项 | dsh | 我们 | 为什么保持 |
|---|---|---|---|
| `max_steps` | **明确不做**，交给 `agent/turn-stopping` 策略插件 | 内置，默认 24 | 在没有 §2.2 的钩子之前，这是唯一的防死循环。钩子做完后可以把它降级成"默认策略" |
| 并发 | 屏障 + 滚动池（最多 10 个） | 全或无：全部 `concurrency_safe` 才并行 | fail-closed。猜错的代价是数据竞争，而数据竞争在日志里看起来像"模型自己改坏了文件" |
| `usage_schema` | 不存在这个概念（每个适配器自己知道） | 部署级开关 `UA_LLM_USAGE_SCHEMA` | 我们只有一个通用 OpenAI 兼容适配器服务多家 provider，减法的位置在适配器里（`openai_compat.py:204`）已经对；剩下的只是这个开关的位置，可以下沉到 provider 配置 |
| `tools/post-execute` 的 `additionalContexts` | 在 `tool/result` **之后**注入 user 消息 | 无 | 等有了 post-execute 再说，顺序约束记在 §2.2 |

---

## 6. 补齐顺序

按"修完之后，下一个修复会变容易"排序，不按行数排。

| # | 做什么 | 为什么排这里 | 面 | 状态 |
|---|---|---|---|---|
| **1** | §2.1 system prompt 入院 + 时间挪出去 | 它同时修掉"事实层破了"和"缓存永远打不中"。而且它是 §2.3 的前置：没有 system 的落点，预算裁剪也没地方记账 | 小 | ✅ |
| **2** | §2.3 预算裁剪改成追加遮蔽事件 | 做完 1 之后只剩这一条不可回放的路径，收掉它，"模型可见⟺已记录"就完整了 | 小 | ✅ |
| **3** | §2.2 `waterfall` 接进调用图（先接 `pre-execute` / `post-execute` / `pre-step`） | 零件和测试都在，接的是调用点。接完才能把权限、沙箱、重试、MCP 都改成挂上去 | 中 | ✅ |
| **4** | §2.4 AGENTS.md 加载器 | 独立性最强，不依赖前三条，可以并行做。收益马上能感觉到 | 中 | ✅ |
| **5** | §3.1 `inject` + `agent/status` + `turn-stopping` | 有了 3 的钩子之后，这三件事都是"挂一个 handler" | 小 | ⬜ |
| **6** | §3.2 TokenMeter 事前估算 | 压缩从"等 400"变成"发之前就知道" | 中 | ⬜ |
| **7** | §3.3 Scope / §4.2 header / §4.3 冻结 / §5.4 API 扩展点 | 收尾项，各自独立 | 小 | ⬜ |
| **8** | §4.1 PTC | 需要在 3 之后，且需要沙箱 | 大 | ⬜ |

**一句话**：前四条做完，引擎内核就从"零件齐全但没有骨架"变成"骨架齐全"。
§2.1 和 §2.3 特别值得先做，因为它们不是加功能，是**修补一个已经破了的不变量**——
而这个不变量正是这套架构最值钱的地方。第 1–4 条已于 2026-12-10 完成，见 §7。

---

## 7. 这一轮改了什么（2026-12-10）

四条都做完，**没有一条是"加功能"**——它们都是把已经写在文档里的话变成代码事实。

### 7.1 system 入院：从"临时拼"变成"一条事件"

`Agent._admit_system` 在每次组装 context 之前比较文本，**变了才**写一条
`system/message`；`fold_surface_nodes` 里 system 是**单例、固定在队首、不受
`shadowed` 影响**（否则压缩会把规则一起遮掉）。`log.last_system_text()` 让续接
会话时不会白写一条一模一样的。

时间降到日期（`%Y-%m-%d`）：一天一变是可接受的代价，"现在几点"属于 per-step 上下文。
**代价要说清**：`dsh-time-context` 那种"每步刷新时间但不污染前缀"我们还没有。

验证：`tests/test_agent_loop.py::test_system_prompt_is_admitted_once_per_session`
（两轮文本相同只入院一次）、`::test_request_and_log_agree_on_the_system_prompt`
（模型看到的 system 与日志逐字相等）。

### 7.2 裁剪记账：`ContextBuilder` 从装配器变成纯函数

`build(nodes)` 不再 pop、不再往 system 补"已省略"，而是返回 `BuiltContext`
（`messages` + `dropped_seqs` / `dropped_units` / `dropped_chars`）。`Agent` 拿到
报告后写一条 `context/trimmed`（`DeveloperMessage` + `SurfaceReplace`），**然后重新折一次**。
于是"模型为什么没看到更早的内容"在日志里有确切答案，而且重放同一条日志永远得到
同一份请求。

验证：`tests/test_compaction.py::assert_no_silent_loss` —— 从视野里消失的每一个
seq，必须被某条 `surface.replace` 覆盖。这个 helper 以前过不了，现在成了不变量。

### 7.3 三个 stage 进调用图

顺序是契约：`tools/pre-execute → policy → approval → body → 输出校验 →
tools/post-execute → 落盘`。

- `pre-execute` 在**权限之前**：沙箱改出来的路径必须由策略重新判定，否则钩子就有了绕过策略的能力；
- `post-execute` 在**落盘之前**：屏蔽与替换要发生在内容进日志之前；
- 改写的参数落进 `tool/result.arguments`（只在改写过时写），于是"模型说了什么"与"实际跑了什么"都能回答；
- `agent/pre-step` 拒绝时 **`step/start` 不写、`steps=0`、LLM 一次不调**——turn 可以有零个 step 了。

验证：`tests/test_stages.py`（7 项）。其中包括两条容易写错的：钩子改出的非法参数
不许直达工具实现；`post-execute` 崩了不许把已经发生的副作用报成失败。

### 7.4 AGENTS.md

`agent/runtime/agents_md.py`：从 cwd 往上逐级找 `AGENTS.md` / `CLAUDE.md`，
同一层 `AGENTS.md` 优先；**越近的排在越后面**（越具体）；总预算不够时把外层**整份**
丢掉并写一句"省略了哪些"——砍到一半的约定比没有更误导；`observe()` 每轮开头重读，
于是用户改完下一轮就生效，而一步之内 system 不会自己变。

验证：`tests/test_agents_md.py`（10 项），最后一项是端到端——它必须真的出现在
`fake.requests[0].messages[0]` 里，而不只是被 import 过。

### 7.5 还欠什么

- `tools/execute` / `agent/turn-stopping` / `agent/request-error` / `llm/stream` 仍未接（§2.2 表里标 ❌）；
- 没有任何**生产** handler 注册在上面三个 stage 上——插口通了，插件还没写。
  这是有意的：先把缝留出来，等第一个真实需求（沙箱、MCP 改参）再写，避免先造一个形状错的协议；
- §3 的三个 P1 全部未动。
