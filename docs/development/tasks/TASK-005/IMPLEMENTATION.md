# IMPLEMENTATION — TASK-005

## 1. 文件清单

| 文件 | 动作 | 行数变化 |
|---|---|---|
| `src/universal_agent/platform/bootstrap/application.py` | 修改 | +5 / -0（`_turn_deps` 里一处参数 + 注释） |
| `src/universal_agent/agent/runtime/agent_loop/loop.py` | 修改 | +10 / -1（`rebind` 重建 meter + 注释；`AgentConfig` 一处注释同步） |
| `tests/integration/test_window_wiring.py` | 新建 | 259 行，5 个用例 |
| `docs/development/tasks/TASK-005/*.md` | 新建 | 六份 |

write-set 之外**未触碰**任何文件（`git status` 只有上面 3 个代码/测试路径 + 本目录）。

## 2. 关键实现（原文）

### 2.1 `application.py:967-975`（`_turn_deps`）

```python
        cfg = config or AgentConfig(
            # 请求带了步数就按请求走。这是"通道耐心"而不是"机器能力"，
            # 所以只能由调用方定：同一个进程同时在服务终端和电话时，
            # 用一个全局值必然要委屈其中一头。
            max_steps=self.settings.max_steps if max_steps is None else max_steps,
            max_chars=self.settings.max_prompt_chars,
            compact_at=self.settings.compact_at,
            compact_keep=self.settings.compact_keep,
            # 模型窗口 token 数。`0`（默认）= **未声明**，此时发前估算整段跳过，
            # 压缩仍只由 `compact_at × max_chars` 的字符口径触发——行为与引入该字段前一致。
            # 接线方向只有这一条：`Settings.context_window` → `AgentConfig` → `TokenMeter`，
            # 让 `Agent` 自己去读 `Settings` 就会让 `agent/runtime` 反向依赖 `platform`。
            context_window_tokens=self.settings.context_window,
        )
```

### 2.2 `loop.py:330-343`（`Agent.rebind`）

```python
        if config is not None:
            self._config = config
            self._compactor = _compactor_for(config)
            if not self._context_injected:
                self._context = ContextBuilder(max_chars=config.max_chars)
            # 与 `_compactor` 同一个模式：换配置就换掉所有**由配置派生**的对象。
            # 不换的后果很具体：窗口从 0 改成 4000 之后，meter 仍按"没有窗口"算压力，
            # 发前检查于是永远不触发——配置写着 4000，行为却是关的。
            # 代价（取舍）：`MeterSnapshot` 的累计量（calls / tokens）从这一轮起重新累计。
            # 接受的依据是**当前没有任何消费者读这些累计值**（`snapshot()` 全仓无调用方），
            # 而且"拿旧窗口算新请求的压力"是错的，比丢一份没人读的计数严重得多。
            # 将来若要出账单，必须改成"保留累计量、只换窗口"（同时调整 `context_pressure`，
            # 它同样依赖窗口）。
            self._meter = TokenMeter(context_window=config.context_window_tokens or None)
```

## 3. 与原设计的差异

1. **多改了一处注释**（`loop.py:162`）：原文"生产装配未接此字段（另开任务）"在接线后成为
   假话，改为"生产装配见 `platform/bootstrap` 的 `_turn_deps`"。只改注释，无语义变化；
   不改会让下一任读者按错误前提排查。属 write-set 内文件。
2. **测试从 4 项做到 5 项**：任务书 §13 要求 ≥4，其中 §13.4 说"同一测试里"断言派生对象；
   本实现把 §13.4 放进 `test_rebind_switches_the_window_for_following_turns`（第 225 行起
   `test_rebind_updates_derived_objects_together` 是**另一个**用例，也做了同样的断言），
   两条并存：一条带 turn（证明行为不变），一条不跑 turn（证明对象确实被换）。没有删减断言。
3. **`Settings.load` 路径单独一个用例**（任务书没要求）：因为 `_clamp_budget` 会让"谁压的"
   不可归因（DESIGN §3.2），把它拆成一条不跑 turn 的端口一致性用例，比塞进行为用例更干净。
4. `rebind` 重建后**没有**额外重置 `_compact_resume_turn`。理由：那是"压缩冷却"的状态，
   与窗口无关且按 turn 计数自然过期；强行重置会让"刚压失败就换配置"变成一次额外摘要调用。
   如实记录：这是一处**看过但决定不动**的相邻状态。

## 4. 未完成事项

- **无**本任务范围内的未完成项。
- 明确不做的（任务书 §5 非目标）：`_clamp_budget` 逻辑、`Settings` 字段与默认值、
  `estimate()` 算法、`_PRESEND_COMPACT_RATIO`、`compaction/compact_at/compact_keep/max_chars`
  语义、P3 真实 provider 校准。以上均未触碰。

## 5. 配置依赖变化

- 无新增配置项。复用既有的 `Settings.context_window` / `UA_LLM_CONTEXT_WINDOW`。
- **行为变化点**（唯一一处）：`UA_LLM_CONTEXT_WINDOW` 现在同时打开"发前估算 + 提前压缩"。
  此前它只做 `max_prompt_chars` 夹取。对已声明该值的部署，这意味着：窗口内 90% 会被主动
  压一次（多一次摘要调用），换来"不再被 400 打回"。这正是 DEC-002 口径 A 的预期行为，
  但在升级说明里值得写一句：**声明了窗口的部署，升级后第一次长会话会看到一条
  `prompt estimated at ... compacting before send` 的 warning 与一次额外摘要调用。**
- 未声明窗口（默认 `0`）的部署：零变化（`estimate` 零调用，回归测试守）。

## 6. 回滚

删 `application.py:974` 与 `loop.py:343` 两行 + 新测试文件 + 本目录六份文档；
`AgentConfig.context_window_tokens` 字段保留（默认 0，无副作用）。
