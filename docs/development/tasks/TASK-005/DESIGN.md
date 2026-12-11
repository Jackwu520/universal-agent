# DESIGN — TASK-005

> 目标：让"发前估算 + 提前压缩"在**真实启动**里可达，并修掉 `rebind` 的 meter 残留。
> 原则：只加**一条**数据通路（`Settings → AgentConfig → TokenMeter`），不新增公开 API，
> 不新增依赖，不改任何阈值语义。

## 1. 结构：谁拥有窗口这个事实

```
.env  UA_LLM_CONTEXT_WINDOW
  │
  ▼
Settings.context_window           ← 唯一的"配置事实"（config.py:104，已存在）
  │  （同时参与 _clamp_budget，把 max_prompt_chars 夹到不超过窗口）
  ▼
AgentConfig.context_window_tokens ← 唯一的"运行时事实"（loop.py:163，TASK-004 已加）
  │
  ├──► TokenMeter(context_window=...)   ← 只用来算压力/发前估算
  └──► _drive 的 presend 分支（loop.py:647，`window > 0` 才进）
```

**为什么不让 `Agent` 直接读 `Settings`**：`agent/runtime` 是最内层，`platform` 是最外层，
`tests/architecture/test_layering.py` 用 `RANK` 机器强制这个方向。让 `Agent` 读 `Settings`
会造出一条 `agent → platform` 的逆流边，为了省一个参数而破掉分层不划算。
也有第二个理由：`Agent` 是"同一个 Core + 不同装配"的产物，子代理、测试、未来的移动端
Runtime 都可能给出不同于 `Settings` 的窗口；把窗口固化成一条参数，装配处才有决定权。

## 2. 类与函数

### 2.1 `Runtime._turn_deps()`（`application.py:914`，MODIFY 一处）

```python
cfg = config or AgentConfig(
    max_steps=...,
    max_chars=self.settings.max_prompt_chars,
    compact_at=self.settings.compact_at,
    compact_keep=self.settings.compact_keep,
    context_window_tokens=self.settings.context_window,   # ← 新增（:974）
)
```

- 只出现在 `config or AgentConfig(...)` 的 else 侧：调用方显式传了 `config` 时**不覆盖**
  （`rebind_agent` 就走这条，见 §2.3）。
- `0 = 未声明`，与 `Settings.context_window` 默认值同义，也与 `AgentConfig` 默认值同义：
  三处默认都是 0，所以"没配"在整条链上是同一个值，不会出现"配置端关、运行端开"。

### 2.2 `Agent.__init__`（`loop.py:257`，未改）

`TokenMeter(context_window=self._config.context_window_tokens or None)`。
`or None` 是既有写法：`TokenMeter` 用 `if not self._context_window` 判断"没有窗口"，
0 与 None 等价，这里把 0 归一化掉只是让类型更诚实。

### 2.3 `Agent.rebind()`（`loop.py:299`，MODIFY 一处）

在 `if config is not None:` 块末尾加：

```python
self._meter = TokenMeter(context_window=config.context_window_tokens or None)
```

**为什么放在这个块里**：`rebind` 的语义是"换这一轮的参数"。`_compactor`、`_context` 已经是
"配置变了就重建派生对象"的模式，meter 此前被漏掉了——它不是"会话级累计账本"，而是
"当前配置下的压力表"。漏掉的后果不是报错，而是**配置写着 4000、行为却是关的**：
`_meter` 仍持有 `context_window=None`，`estimate()` 照样算，`_pressure` 返回 None，
但真正的判定用的是 `self._config.context_window_tokens`（`loop.py:647`），所以发前检查
**会**进；真正坏的是 `snapshot().context_pressure` 的除数，以及任何将来基于 meter 的判定。
反过来说，如果哪天判定改成读 meter 的窗口，不重建就是**功能静默失效**。这一次一并修掉。

## 3. 取舍（本轮最重要的三条）

### 3.1 接受"累计量随 rebind 归零"

`TokenMeter` 同时装两样东西：**累计记账**（calls / input_tokens / output_tokens /
cache_*）与**窗口相关的压力**（`context_pressure`、`estimate` 的锚点 `last_prompt_tokens`）。
重建实例会把累计量清零。取舍如下：

| 方案 | 后果 | 结论 |
|---|---|---|
| A. 重建 meter | 累计量从这一轮重新累计 | **采纳** |
| B. 只换窗口（加 `TokenMeter.rebind_window()`） | 累计量保留，但 `meter.py` 多一个公开方法，且 `context_pressure` 是"sticky"字段：上一次 record 已经用旧窗口算好存进快照，换窗口后它仍是旧值，直到下一次 record | 否决 |
| C. 什么都不做（TASK-004 现状） | 配置与行为不一致 | 否决（这就是 N7） |

选 A 的依据：**当前没有任何消费者读累计量**——全仓 `TokenMeter.snapshot()` 无调用方，
`record()` 的唯一调用点是 `loop.py:750`，读它的只有 `estimate()`（只读
`last_prompt_tokens` 一个字段，且"旧轮次的真实 prompt tokens 当锚点"在换配置后本来就该
重新校准）。代价是"将来要出账单时得改回来"，所以注释里写明了：那时必须改成"保留累计量、
只换窗口"，并同时处理 `context_pressure` 的 sticky 问题。

方案 B 的隐藏坑值得记一笔：`MeterSnapshot` 是不可变快照，`context_pressure` 在 `record()`
时算好写入。只换 `_context_window` 而不重算快照，会得到"窗口是 4000、压力还是按旧窗口算的
数"——**比不重建更难查**，因为字段看起来是对的。

### 3.2 测试为什么用 `Settings(...)` 直连而不是 `Settings.load()`

`Settings.load` 会调 `_clamp_budget(budget, window)`，把 `max_prompt_chars` 夹到
`min(160_000, window)`。窗口取 4000 时，`max_chars` 变成 4000 → 字符压缩阈值 2400 字符。
40 组问答的历史（约 7.2k 字符）**先**撞字符阈值，于是"压了没有"这件事同时有两个合法原因，
行为断言就失去了归因能力。

所以：
- **行为用例**（§13.1/2/3/4）用 `Settings(context_window=4000)` 直连：`max_chars` 保持
  160_000（阈值 96_000 字符），历史远不够触发字符压缩 → 压缩只可能来自发前检查。
- **端口到端口用例**（`test_env_window_setting_reaches_the_agent_config`）走
  `Settings.load(env={"UA_LLM_CONTEXT_WINDOW": "4k"})`，但**不跑 turn**，只断言
  `settings.context_window == 4000` 与 `agent._config.context_window_tokens == 4000`。
  这条覆盖了 `.env` 解析、`_size` 校验、`_clamp_budget` 与装配，不掺行为归因问题。

这不是"绕过真实路径"，而是**把两种验证分开**：一条证明值从环境变量一路到 Agent，
另一条证明到位后的行为。两者合起来比一条"既能又不确定是谁干的"用例强。

### 3.3 不为负数加校验

`UA_LLM_CONTEXT_WINDOW=-5` 在 `config.py:_size()` 里已经 `value <= 0 → ConfigError`，
加载期就拒绝。`Settings(context_window=-5)`（直接构造）不校验，但**所有** `Settings` 字段
都是这样（`max_prompt_chars`、`max_steps` 亦然），这是"`Settings` 是加载结果而不是校验器"
的既有分工。在本任务里补一个字段级校验会引出"为什么只校验这一个"的新不一致，
且 `AgentConfig.context_window_tokens` 侧也没有校验（`-5 > 0` 为假 → 等于关闭，fail-safe）。
结论：不加，记在此处。

## 4. 接口与数据结构

无新增公开类型。窗口是 `int`，`0` 是哨兵值（"未声明"），不是"窗口为 0"。
`int` 而不是 `int | None`：`AgentConfig` 是 dataclass，已有字段全是 `int/bool/float`，
引入 `None` 会让 `AgentConfig(...) == AgentConfig(...)` 的语义依赖两个"空"值，而 0 已经在
`Settings` 里承担了"未声明"的含义（`config.py:102` 的注释就写着 `0 = 未声明`）。

## 5. 调用流程（含 rebind 的时序）

```
启动 / 每条请求
  Runtime.agent(log)          ── config=None → _turn_deps 造 cfg（含窗口）
    └─ Agent.__init__ → _compactor_for(cfg), TokenMeter(cfg.window or None)

请求 2..n（常驻 Agent）
  Runtime.rebind_agent(agent, log)
    └─ _turn_deps(config=None) → cfg（含**当前**settings 的窗口）
    └─ Agent.rebind(executor=..., bus=..., config=cfg, services=...)
         ├─ self._config = cfg
         ├─ self._compactor = _compactor_for(cfg)
         ├─ self._context = ContextBuilder(max_chars=cfg.max_chars)   （未注入时）
         └─ self._meter = TokenMeter(cfg.window or None)              ← 本任务新增

每个 step
  _messages → (window>0) estimate → 超 0.9×window 则 force 压 → 重建 messages → build_request
```

注意 `rebind_agent` 的 `max_steps` 来自请求、窗口来自 `self.settings`：窗口是**部署事实**
（这台机器用的模型有多大），不是"这一轮用户点的耐心"。同一台机器上不同请求给不同窗口，
会让"同一个会话的两次请求按不同窗口判断"，那没有意义。

## 6. 异常与安全

- 无新增异常路径。估算异常仍由 `loop.py:654` 的 fail-open 兜住（吞异常 + warning + 照发）。
- `rebind` 已有"运行中拒绝"（`if self._running: raise AgentError`），重建 meter 不改变它：
  meter 只在 step 之间被读，而 rebind 只能在 turn 之外发生。
- 不涉及设备、网络、真实 LLM。

## 7. 测试设计（5 项，映射见 `TEST_REPORT.md` §3）

| # | 用例 | 钉住的不变量 |
|---|---|---|
| 1 | `test_settings_window_reaches_the_agent_config` | 字段 == 4000 **且** 行为按 4000（发前压缩真的发生了） |
| 2 | `test_env_window_setting_reaches_the_agent_config` | `.env → Settings.load → AgentConfig` 端口一致 |
| 3 | `test_default_settings_keeps_presend_off` | 0 时 `estimate` 零调用、零压缩事件、一次对话调用 |
| 4 | `test_rebind_switches_the_window_for_following_turns` | 0 时压力为 None、不压；rebind 后压力有数值、出现发前压缩 |
| 5 | `test_rebind_updates_derived_objects_together` | `config` / `max_chars` / `compactor` / `context` / `meter` 一起换 |

## 8. 回滚

删 `application.py:974` 一行、`loop.py:343` 一行、新测试文件与六份文档即可；
`AgentConfig.context_window_tokens` 保留（默认 0 无副作用）。
