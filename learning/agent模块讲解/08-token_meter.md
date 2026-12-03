# 08 · token_meter.py —— 计量器：锚点 + 增量

> 文件：`agent/token_meter.py`（约 246 行，依赖 `llm.py` 的 `Message`/`TokenUsage` + `request.py` 的 `RequestHeader` + `session.py` 的 `Session`）
> Harness 原型：`packages/llm/token-meter`（estimate.ts / surface-fold.ts / measurement anchor / index.ts measure()）

## 一句话定位

回答一个问题：**"下一次请求大概多大？"**——这是 Phase 7 压缩触发（上下文占用超阈值就先压缩）的门禁依据。它是 session 投影逻辑的"计价克隆" + 一条来自 provider 的真实锚点。

## 一、核心难题：为什么不能只用一种数字？

| 方案 | 问题 |
|---|---|
| 纯启发式（4 字符 = 1 token） | **会漂**。中文、JSON schema 被系统性低估，误差累计到几万 token 时"还剩多少窗口"完全失真 |
| 纯 provider usage | **会滞后**。usage 是上一次请求的**事后**结果；压缩刚发生、视图刚变小时，手上没有任何新数字，压力显示卡在压缩前 |
| **混合（Harness 解法）** | `total = max(0, 真实锚点 + 有符号增量)`——压缩一发生 surface 立刻变小，delta 为负，total 跟着降，**不用等下次请求回报** |

打个比方：**锚点是上个月电表读数（真实），增量是你家这个月新添电器的估算功率（实时）**。单独哪个都不准，加起来才既不漂也不滞后。

## 二、启发式计价规则（对应 Harness `estimate.ts`）

```python
CHARS_PER_TOKEN = 4      # 固定文本密度：4 字符 ≈ 1 token（与 Harness 完全一致）
BLOCK_OVERHEAD = 4       # 每个内容块的 JSON 结构开销
ROLE_OVERHEAD = 4        # 每条消息的角色字段开销

def _ceil_div(value, divisor=CHARS_PER_TOKEN):
    return -(-value // divisor)      # 向上取整除法：宁可高估不可低估
```

三条公式：

| 计价对象 | 公式 |
|---|---|
| 普通消息 | `ceil(len(文本)/4) + 4`（文本块）；每个 tool_call 再加 `ceil(len(name)/4) + ceil(len(参数JSON)/4) + 4`；最后 `+ ROLE_OVERHEAD` |
| system 消息 | `ceil(len(text)/4) + ROLE_OVERHEAD`——**没有块开销**，因为 system 被适配器序列化成纯字符串，不是类型化内容块 |
| 工具 schema | 整个 tools 列表序列化成 JSON，`ceil(len/4) + 4` |

**代入例子**：assistant 消息 `content="北京今天晴"`（6 字），带一个 tool_call（name 11 字符，参数 JSON 16 字符）：

```
文本块：  ceil(6/4)  + 4 = 2 + 4 = 6
工具块：  ceil(11/4) + ceil(16/4) + 4 = 3 + 4 + 4 = 11
角色开销：+4
合计：    21 token
```

三个细节都有理由：
1. **向上取整**——估算压力时高估是安全方向（早触发压缩），低估是危险方向（窗口爆了才发现）；
2. **块/角色开销**——消息在请求里是 JSON 数组，结构字节也要花钱；
3. **4 chars/token 对中文是低估**（一个汉字通常就是 1 token）——这正是后面必须配锚点机制的原因之一。

## 三、节点表的增量折叠（对应 `surface-fold.ts`）

```python
def _fold_event(self, ev):
    if ev.kind == "request/header":
        self._header = ev.payload["header"]
        return
    tokens = estimate_message(ev.message)

    # 锚点在"提交 assistant 节点之前"建立（见第四节）
    if ev.kind == "assistant/message" and ev.surface_op is None:
        ...快照锚点...

    # 放置节点：replace 时删除区间节点、在区间起点插入替代节点
    if ev.surface_op is not None:
        start, end = ev.surface_op.start_seq, ev.surface_op.end_seq
        kept = [n for n in self._nodes if not (start <= n.seq <= end)]   # 删区间
        kept.insert(起点位置, MeterNode(ev.seq, tokens))                  # 插摘要
        self._nodes = kept
    else:
        self._nodes.append(MeterNode(seq=ev.seq, tokens=tokens))
```

这和 `Session._header_fold` 是**同款模式**：`_sync()` 只折新增事件（`self._consumed` 记进度），`MeterNode(seq, tokens)` 列表就是"表层价格表"。

特别注意 replace 分支：它把 `derive_messages()` 的投影规则**在价格维度上复刻了一遍**——区间节点删除、摘要节点插在起点。投影变一次，价格表同步变一次，两边永远一致。

## 四、锚点机制详解（核心）

### 4.1 锚点怎么建立（`_fold_event` 第 159-165 行）

```python
tokens = estimate_message(ev.message)      # 先算这条 assistant 的启发式价

if ev.kind == "assistant/message" and ev.surface_op is None:
    self._anchor_nodes = tuple(self._nodes)          # ① 快照"当前"表面
    self._anchor_header = self._header               # ② 快照当时的配置
    self._anchor_assistant_tokens = tokens           # ③ 记下 assistant 自身价
    self._anchor_usage = (ev.payload or {}).get("usage")  # ④ 记下 provider 账单

# ——注意：节点是在这之后才 append 进 _nodes 的——
```

**关键时序：快照发生在 assistant 节点入表之前。** 因为 provider 报的 usage 度量的是"产生这条 assistant 的那次请求"——那次请求包含：配置 + 到 assistant 为止的所有消息 + assistant 的输出。所以锚点口径：

```
锚点总量 = sum(锚点时的表面节点) + assistant 自身启发式价
```

正好和 usage 的口径对齐（输入 + 输出）。每次新的 assistant 事件折进来，锚点整体**覆盖更新**——锚点自动永远是"最近一次 assistant"，不需要额外管理。

### 4.2 一个公式和三个角色

```
total_tokens = max(0, baseline + delta)
```

| 角色 | 是什么 | 从哪来 | 性格 |
|---|---|---|---|
| `baseline` | **锚点**：上一次请求的"账单" | provider 真实 usage | 真实但**过时** |
| `delta` | **增量**：锚点时刻到现在表面变了多少 | 启发式，**有符号**（可正可负） | 实时但**会漂** |
| `total` | 两者相加 | —— | 既真实又实时 |

### 4.3 measure() 判定链

![measure() 判定链](assets/08-measure判定链.svg)

对应代码（第 184-224 行）：

```python
def measure(self, session, request_header=None):
    self._sync(session)
    header = request_header or self._header
    surface_tokens = sum(node.tokens for node in self._nodes)

    anchor_available = (
        self._anchor_nodes is not None
        and _headers_equal(self._anchor_header, header)   # 信任规则 1：配置没变
    )
    if not anchor_available:
        # 没有可信锚点 → 整份上下文全按启发式估，delta 记 0
        baseline_tokens = estimate_tools_tokens(header) + surface_tokens
        return TokenMeasurement(baseline_kind="estimated", ..., total_tokens=baseline_tokens)

    anchor_surface = sum(node.tokens for node in self._anchor_nodes) + self._anchor_assistant_tokens
    estimated_anchor = estimate_tools_tokens(header) + anchor_surface

    # 信任规则 2：账单必须不小于启发式对同一请求的估价
    if usage is not None and usage.total() >= estimated_anchor:
        baseline_kind, baseline_tokens = "usage", usage.total()          # 真实锚点
    else:
        baseline_kind, baseline_tokens = "estimated", estimated_anchor   # 退回启发式

    delta = surface_tokens - anchor_surface              # 有符号！
    return TokenMeasurement(..., total_tokens=max(0, baseline_tokens + delta))
```

### 4.4 数字推演（三个时刻）

![锚点+增量的数字推演](assets/08-锚点增量推演.svg)

| 时刻 | 发生了什么 | surface | delta | total |
|---|---|---|---|---|
| A 锚点建立 | assistant(seq3) 折叠，快照表面 38 + assistant 30 = 68；usage=200 ≥ 118 → baseline=200 | 68（锚点口径） | —— | —— |
| B 涨新消息 | 工具结果 25 + 新用户消息 15 | 108 | 108−68 = **+40** | 200+40 = **240** |
| C 压缩遮蔽 | replace 遮蔽 [0..3]，摘要估 35 | 75 | 75−68 = **+7** | 200+7 = **207** |

时刻 C 就是"解决 usage 滞后"的魔法：**压缩本身不发请求、没有任何新 usage，但 total 从 240 立刻降到 207**。如果只用纯 usage，数字会停在 240 不动直到下次请求——门禁就会在该压缩的时候不压缩。

## 五、两条信任规则为什么这么设计？

**规则 1：`_headers_equal(anchor_header, header)`——配置变了锚点作废。**
usage 是"那个配置下的那次请求"的账单。工具集换了、模型换了，账单和当前请求就不是一回事，拿它当基数是张冠李戴。与 `request.py` 的 series 思想同源：**事实只在同一信封（envelope）内可比较**。

**规则 2：`usage.total() >= estimated_anchor`——账单太小就弃用。**
锚点和增量必须是**同一把尺子**量出来的：增量全按启发式量，锚点也必须"不低于启发式对同一请求的估价"。若账单 100 而启发式估 118，说明启发式这把尺子偏大，往 100 上加"启发式尺子的增量"，两种刻度混用，total 会系统性偏低甚至被 `max(0,…)` 削成 0——所以宁可整体退回启发式口径。

**最后的 `max(0, …)`**：纯防御，连续负 delta（连续压缩）把 total 推成负数时夹到 0，物理上下限。

## 六、接线：usage 怎么进账本的？

三个文件的配合（本轮更新完成）：

1. **`llm.py`**：新增 `TokenUsage`（input/cacheRead/cacheWrite/output，`total()` = 四者之和）；`LLMResponse.usage: TokenUsage | None`（mock 没有，为 None）；
2. **`session.py`**：`append_assistant` 把 usage 写进事件 payload——**"用量是事实，必须可回放"**，计量器从日志折算锚点，不需要任何额外状态源；
3. **`core.py`**：Agent 持有 `meter`，两个消费语义：
   - `last_measurement`（每 step 请求前自动测）：**发请求前的压力**——Phase 7 门禁依据；
   - `measure_context()`（手动调）：**此刻的压力**——观察/调试用。

这和"模型可见即已记录"是同一条哲学：**可测量的即可记录，可记录的即可折算**。

```
Session 账本（唯一存储）
   ├─ derive_messages()      → 模型视图        ← 投影
   ├─ fold_request_header()  → 请求配方        ← 增量折叠
   └─ tokenMeter.measure()   → token 快照      ← 同款思想：回放计价
```

## 七、诚实裁剪（docstring 标注）

- 无 image/file 内容块 → route-pricing 视觉定价、image offload 投影未实现；
- 无 system/message 事件（system 由 ContextBuilder 注入）→ breakdown 的 system 部分改为对传入的 system_prompt 计价；
- turn-usage（按 turn 聚合用量）需要 turn/step 边界事件，等 turn/step 分离阶段再做；
- MockLLM 不上报 usage → mock 场景 `baseline_kind` 永远是 `"estimated"`，只有接真模型才出现 `"usage"` 锚点。

## 八、关联模块

| 模块 | 关系 |
|---|---|
| [01-llm.md](01-llm.md) | `TokenUsage` 定义用量；`LLMResponse.usage` 是锚点数据的源头 |
| [03-session.md](03-session.md) | `append_assistant` 把 usage 写进 payload；replace 遮蔽 → meter 的 replace 分支同步删节点插摘要 |
| [04-request.md](04-request.md) | `_headers_equal` 复用 `header_equals`；锚点只在同一 envelope 内可用（series 思想的再现） |
| [06-core.md](06-core.md) | `Agent.meter` 每 step 测量；`last_measurement` 是 Phase 7 压缩门禁的依据 |
| `tests/` | meter 的折叠/锚点/信任规则应有对应测试守住 |
