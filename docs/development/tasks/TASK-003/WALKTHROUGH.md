# WALKTHROUGH — TASK-003

## 1. 一句话

当 `turn-stopping` 策略说"停"时，turn 收尾的错误码从 `UNKNOWN` 换成 `TURN_STOPPED`，
于是"有人按规则叫停""步数预算用尽""钩子写崩了"三件事在日志里能被程序分开。

## 2. 它是怎么工作的

一次 turn 的每一步，主循环 `Agent._drive()` 都会问一次决策链：

```
模型产出 → _turn_stop_gate()  ← turn-stopping handler 在这里投票
             ├ CONTINUE：照常走
             ├ NUDGE   ：把提醒塞进下一步的 system，继续
             └ STOP    ：以 BLOCKED 收尾，error.code = "TURN_STOPPED"
```

- **没有工具调用**时，STOP 立即收工（`loop.py:741`）。
- **有工具调用**时，先把这一批工具跑完再收工（`loop.py:771-781`）——因为丢掉这批会在日志里
  留下没有结果的 `assistant.tool_calls`，下次请求会被网关判成协议错误。

如果一步都没人投票，且步数撞上 `max_steps`，走的是另一条收尾（`loop.py:783-795`），
`error.code` 仍是 `"UNKNOWN"`。这就是本任务要保住的那条区分线。

## 3. 目录与关键位置

| 位置 | 作用 |
|---|---|
| `src/universal_agent/agent/kernel/exceptions/errors.py:67-71` | 错误码闭集新增 `TURN_STOPPED` |
| `src/universal_agent/agent/runtime/agent_loop/loop.py:748` | 无工具调用的 STOP 收尾 |
| `src/universal_agent/agent/runtime/agent_loop/loop.py:780` | 有工具调用的 STOP 收尾 |
| `src/universal_agent/agent/runtime/agent_loop/loop.py:791` | 预算耗尽收尾（**未改**，仍是 `UNKNOWN`） |
| `tests/unit/test_turn_stopping.py:179 / :234 / :245` | 三条码值断言 / 新守护用例 |

## 4. 怎么验证

```bash
cd "E:/ua-wt/task-003"
PYTHONPATH="E:/ua-wt/task-003/src" "E:/industry-agent/.venv/Scripts/python.exe" \
  -m pytest tests/unit/test_turn_stopping.py tests/integration/test_agent_loop.py \
  -o addopts="" -q -p no:cacheprovider
```

期望 `22 passed`。想单独看归因是否分开，跑：

```bash
PYTHONPATH="E:/ua-wt/task-003/src" "E:/industry-agent/.venv/Scripts/python.exe" \
  -m pytest tests/unit/test_turn_stopping.py -o addopts="" -q -k "stop or budget"
```

`-k "stop or budget"` 会命中 STOP 两条（码值 `TURN_STOPPED`）与预算一条（码值 `UNKNOWN`），
任何一条红都说明归因又混回去了。

## 5. 怎么扩展

- 新增一个错误码：先走决策流程（用户批准 + `docs/development/decisions/DEC-xxx`），
  再在 `ErrorCode` 对应分节加成员，成员值必须等于成员名。
- 想让"预算用尽"也独立成码：`DEC-001` §6.2 已把这件事留给 P1-03，届时同时改
  `loop.py:791` 与本任务的守护用例（那条用例会红——这正是它存在的意义）。
- 下游 UI 若要区分三种收尾：读 `turn/end` 事件的 `error.code`，不要解析 `message`。

## 6. 当前限制

- 只区分了"谁叫停"，没有区分"STOP 发生在有/无工具调用时"——两者码值相同，
  因为对下游而言下一步动作都是"看策略为什么叫停"。
- 生产装配层目前没有注册任何 `turn-stopping` handler，所以新码在现有会话里不会出现；
  它只在接了策略之后才有观测价值。
- `TURN_STOPPED` 不会自动重试：它是正常判定，`retryable` 概念不适用。
