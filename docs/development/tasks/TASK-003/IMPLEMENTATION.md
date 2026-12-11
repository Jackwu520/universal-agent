# IMPLEMENTATION — TASK-003

## 1. 文件清单

| 文件 | 动作 | 内容 |
|---|---|---|
| `src/universal_agent/agent/kernel/exceptions/errors.py` | 修改（+6 行） | 新增 `# —— Agent Loop ——` 分节与 `TURN_STOPPED = "TURN_STOPPED"`，位于扩展分节与兜底 `UNKNOWN` 之间（`:67-71`） |
| `src/universal_agent/agent/runtime/agent_loop/loop.py` | 修改（2 行） | `:748`、`:780` 的 STOP 分支 `code` 改为 `str(ErrorCode.TURN_STOPPED)`；`:791` 预算分支未动 |
| `tests/unit/test_turn_stopping.py` | 修改（+34 行） | 新增 `ErrorCode` import；两个 STOP 用例各加 1 条码值断言；新增 `test_step_budget_exhaustion_stays_unknown`；模块 docstring 加第 5 条 |
| `docs/development/tasks/TASK-003/*.md` | 新增 6 份 | 交付物 |

删除文件：无。新增生产模块：无。

## 2. 关键实现

```python
# errors.py:67-71
    # —— Agent Loop ——
    # `turn-stopping` 策略主动结束 turn。它不是"出错了"，也不是"预算用尽"，
    # 而是"有人按规则叫停"——三种归因的下一步动作不同（改策略 / 加预算 / 查故障），
    # 压成 `UNKNOWN` 就只能靠 message 文本猜。
    TURN_STOPPED = "TURN_STOPPED"
```

`loop.py` 两处只有字面量变化，`if not calls:` / `_run_tools` / `_turn_stop_gate` 结构未改。

## 3. 与原设计的差异

无。逐条实现任务书 §4 的三项；未扩权。

## 4. 未完成事项

无。`max_steps` 是否独立成码按 `DEC-001` §6.2 留给 P1-03，不属于本任务缺口。

## 5. 配置依赖变化

无。无新增依赖、无配置项、无迁移。
