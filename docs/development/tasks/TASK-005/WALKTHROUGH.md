# WALKTHROUGH — TASK-005

> 给"没跟过这条线的人"看：这个开关是什么、怎么打开、怎么验证、坏在哪里。

## 1. 一句话

模型装不下那么长的对话。以前我们只在**字符数**超预算时压缩历史；现在如果部署方
**声明了模型窗口**（token），Agent 会在**发请求之前**先估算一次，估到快满了就先压一次——
不用等网关回一个 400 才发现装不下。本任务把这条通路接到了**真实启动**上。

## 2. 怎么打开

只要一个环境变量（`.env` 或机器级配置）：

```dotenv
UA_LLM_CONTEXT_WINDOW=128k
```

- **不写 = 0 = 关闭**：行为与加这个功能之前完全一样（`estimate` 一次都不调用）。
- 写了之后有两件事同时发生（注意，是**两件**）：
  1. `max_prompt_chars`（字符预算）会被夹到不超过窗口 —— 这是原来就有的行为；
  2. 每个 turn 的第一次发请求前，估算 token；超过 `窗口 × 0.9` 就强制压缩一次再发。
     这是本任务新接通的部分。

## 3. 数据怎么流

```
UA_LLM_CONTEXT_WINDOW
   → Settings.context_window                      (platform/configuration/config.py:104)
   → AgentConfig.context_window_tokens            (bootstrap/application.py:974，本任务新增这一行)
   → TokenMeter(context_window=...)               (agent_loop/loop.py:257 / :343)
   → _drive 里的 presend 分支                     (agent_loop/loop.py:647)
```

三层各管一段，**没有第二条路**：

- `Settings` 只知道"这台机器配了多大窗口"；
- `AgentConfig` 是"这一轮 Agent 用多大窗口"；
- `TokenMeter` 只负责算压力/估算，不持有配置。

`Agent` **不**自己去读 `Settings`——那会让最内层的 `agent/runtime` 依赖最外层的 `platform`，
`tests/architecture/test_layering.py` 会直接红。

## 4. 关键类

| 位置 | 作用 | 本任务 |
|---|---|---|
| `Runtime._turn_deps()`（`application.py:914`） | 造"这一轮"的执行器/服务袋/配置。常驻 Agent 每次换参数都走它，所以"怎么造"只有一处 | 加了 `context_window_tokens=self.settings.context_window` |
| `Agent.rebind()`（`loop.py:299`） | 换掉每轮参数（bus、executor、config、services） | 在 `config is not None` 时一并重建 `_meter` |
| `AgentConfig`（`loop.py:148`） | 运行期配置的冻结快照（dataclass） | 字段 TASK-004 已有，本次只是接上了值 |
| `TokenMeter`（`contracts/meter.py`） | 记账 + 发前估算 | 未改 |

## 5. 为什么 `rebind` 要重建 meter（本任务的第二个修复）

常驻 Agent 在请求之间会 `rebind`。旧代码里 `_compactor`、`_context` 跟着 config 换，
`_meter` 不换——于是"配置里窗口从 0 改成 4000"之后，meter 手里还是没有窗口：

- `estimate()` 照样能算（它是纯函数）；
- 但 `snapshot().context_pressure` 永远是 `None`，因为除数是 `None`；
- 一旦将来把判定改成"读 meter 的窗口"，功能就会**静默失效**：配置写着开、行为是关。

所以现在 `config` 换了，meter 一起换。**代价说清楚**：meter 的累计量（调用次数、输入/
输出 token）会从这个请求重新累计。当前没人在读这些累计值（`snapshot()` 全仓无调用方），
所以先这样；将来要出账单，必须改成"保留累计量、只换窗口"，并同时处理
`context_pressure` 的过期问题（它是 `record()` 时算好写进快照的）。

## 6. 怎么自己验证

```bash
cd "E:/ua-wt/task-005"

# 1. 新用例
PYTHONPATH="E:/ua-wt/task-005/src" "E:/industry-agent/.venv/Scripts/python.exe" \
  -m pytest tests/integration/test_window_wiring.py -o addopts="" -q -p no:cacheprovider
# 期望：5 passed

# 2. 默认行为没变（禁区回归）
PYTHONPATH="E:/ua-wt/task-005/src" "E:/industry-agent/.venv/Scripts/python.exe" \
  -m pytest tests/integration/test_presend_compaction.py tests/integration/test_context_budget.py \
           tests/integration/test_compaction.py -o addopts="" -q -p no:cacheprovider
# 期望：30 passed

# 3. 没有新增反向依赖
PYTHONPATH="E:/ua-wt/task-005/src" "E:/industry-agent/.venv/Scripts/python.exe" \
  -m pytest tests/architecture -o addopts="" -q -p no:cacheprovider
# 期望：45 passed

# 4. 静态检查
PYTHONPATH="E:/ua-wt/task-005/src" "E:/industry-agent/.venv/Scripts/python.exe" -m ruff check src tests
PYTHONPATH="E:/ua-wt/task-005/src" "E:/industry-agent/.venv/Scripts/python.exe" -m mypy
# 期望：All checks passed!  /  Success: no issues found in 200 source files
```

跑之前先确认导入的是本工作树：

```bash
PYTHONPATH="E:/ua-wt/task-005/src" "E:/industry-agent/.venv/Scripts/python.exe" \
  -c "import universal_agent.agent.runtime.agent_loop.loop as m; print(m.__file__)"
# 期望：E:\ua-wt\task-005\src\universal_agent\agent\runtime\agent_loop\loop.py
```

想手工看效果（不必跑测试）：在临时工作区写 `UA_LLM_CONTEXT_WINDOW=4000`，启动一个会话喂
几十轮问答，然后看日志——会出现一行
`prompt estimated at N tokens > 90% of window 4000, compacting before send`，紧接着一条
`compaction` 事件，而请求里旧历史已经换成了 `【上下文已压缩】`。

## 7. 怎么扩展

- **想让"提前压"更早/更晚**：改 `_PRESEND_COMPACT_RATIO`（`loop.py:120`）。这是发前阈值，
  与字符口径的 `compact_at` 是两套，不要混。
- **想按请求给不同窗口**（比如用户在 UI 里选"小模型"）：`Runtime.agent(config=AgentConfig(...))`
  已经支持显式传 `config`，`_turn_deps` 的 `config or AgentConfig(...)` 会尊重它；但要注意
  那样也会绕开 `Settings` 的其它字段，需要显式填全。
- **想按 provider 校准估算系数**：改 `_CHARS_PER_TOKEN`（`meter.py:29`），归 P3。
- **想改 meter 重建策略**：见 `DESIGN.md` §3.1 的方案 B（保留累计量），注意 `context_pressure`
  是"record 时算好的快照字段"，只换窗口不重算会得到更隐蔽的错误。

## 8. 当前限制（诚实清单）

1. **只用字符启发式估 token**：没有 tokenizer（不引依赖），系数偏保守。真实精度归 P3。
2. **图片不计入估算**：带图的首轮请求会被低估，第二轮起靠锚点补上（TASK-004 遗留）。
3. **每 turn 最多强制压一次**：同 turn 内第二步又被工具结果撑爆，只能靠 400 兜底。
4. **`rebind` 会清累计量**：见 §5；当前无消费者。
5. **窗口是"部署事实"，不是"请求参数"**：`rebind_agent` 从 `settings` 取，不接受按请求覆盖。
6. **没在"窗口 4000 + 预算被夹到 4000"的组合下跑行为用例**：那组合下字符压缩与 token 压缩
   会同时具备触发条件，压了也分不清是谁压的，所以只做了字段级验证（`TEST_REPORT.md` §6.5）。
7. **全仓 `pytest tests` 未跑完**（工具中断），已用 unit 全量 + integration 全量 +
   `e2e/test_turn_budget.py` 覆盖改动路径。见 `TEST_REPORT.md` §4 的 NOT_RUN。
