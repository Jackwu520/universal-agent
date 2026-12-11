# 验收测试计划（按阶段的可执行标准）

> 快照 2026-12-11。配套 `IMPLEMENTATION_ROADMAP.md` 的阶段 P0-1 → P1-5。
> 每条标准都写清：**怎么跑 / 通过条件 / 不通过的现象**。
> 本计划不执行任何真实设备或有副作用的任务。

---

## 0. 通用门槛（每个阶段都必须过）

| 检查 | 命令 / 方法 | 通过条件 |
|---|---|---|
| 静态检查 | `python scripts/check.py` | ruff + mypy + pytest 全绿 |
| 分层守门 | `tests/test_layering.py` | 无反向 import，**不新增白名单** |
| 事实不变量 | `test_compaction.py::assert_no_silent_loss` 类断言 | 模型视野消失的每个 seq 都有事件解释 |
| 无回归 | 全量 pytest | 用例数只增不减，历史断言不放宽 |
| 真实设备 | 不执行 | live 测试仍默认跳过；不得为了验收连真设备 |

---

## A1 · 外部事件落盘（对应 P0-1 / G1）

**测试位置建议**：`tests/test_inbound.py` 新增，或 `tests/test_external_events.py`。

| 编号 | 场景 | 输入 / 步骤 | 通过条件 |
|---|---|---|---|
| A1-1 | 落盘 | `POST /events` 灌 `{"world":"home","type":"motion","payload":{...}}` | 日志中出现 `external/event` 事件，payload 无损 |
| A1-2 | 重启存活 | 灌事件 → close → 重新 `SessionLog.load` | 事件仍在；未消费状态可区分 |
| A1-3 | 不唤醒 | 空闲 agent 收到非唤醒类事件 | `fake.calls == 0`；`Agent.status == IDLE` |
| A1-4 | 唤醒路由 | 两个 session，指定其中一个 | 只有目标 session 起 turn |
| A1-5 | 下一步可见 | 事件在 step 之间到达 | 下一步请求里能看到该消息 |
| A1-6 | 无世界名渗透 | `grep -ri "home\|mobile\|iot" core/session agent/runtime` | 结果为空（路由按 session_id，不按 world 名） |

**不通过的现象**：重启后事件消失；注入被当成新 user turn 唤醒 agent；
核心代码里出现具体 world 名字。

---

## A2 · 暂停与原地恢复（对应 P0-2 / G2）

**测试位置建议**：`tests/test_pause_resume.py`。

| 编号 | 场景 | 通过条件 |
|---|---|---|
| A2-1 | 暂停点 | 第 2 步 pause → 写 `agent/paused` 事件 + checkpoint；`Agent.status == PAUSED` |
| A2-2 | checkpoint 内容 | 含当前 step、边界 seq、在途工具三分类（未启动 / 无结果 / 有结果） |
| A2-3 | 崩溃恢复 | pause 后重启进程 → `SessionLog.load` 能读出 checkpoint |
| A2-4 | 原地续跑 | resume → 只执行剩余步骤；已完成的 tool_call 不重复下发 |
| A2-5 | 幂等 | 连续 resume 两次，第二次不产生新事件 |
| A2-6 | 取消优先级 | pause 期间收到 cancel → 收尾为 ABORTED，不被 resume 复活 |

**不通过的现象**：resume 后从 turn 开头重跑；工具副作用执行两次；pause 状态只在内存里。

---

## A3 · 跨 World 编排（对应 P0-3 / G3）

**测试位置建议**：`tests/test_cross_world.py`（ Fake provider，不碰真设备）。

| 编号 | 场景 | 通过条件 |
|---|---|---|
| A3-1 | 能力发现 | `/worlds` 返回每个 world 的能力声明（读/写/前置观察） |
| A3-2 | 三 world 任务 | web 查资料 + 本地写文件 + news 摘要，一个 turn 完成 |
| A3-3 | 状态跟踪 | 三个子任务的状态都能从 `todo/update` + `tool/*` 投影出来 |
| A3-4 | 结果汇总 | 生成一条汇总事件，包含三路结果摘要 |
| A3-5 | 部分失败 | 其中一路失败 → 明确标记"部分完成"，不说"全部完成" |
| A3-6 | 无跨 world import | `test_worlds_do_not_import_each_other` 仍绿 |

**不通过的现象**：只有 last tool result 留在上下文；失败被静默吞掉；为了编排让 world import 彼此。

---

## A4 · 记忆更新与遗忘（对应 P1-1 / G5）

| 编号 | 场景 | 通过条件 |
|---|---|---|
| A4-1 | 更新 | `memory_write(id=X)` → `memory_update(id=X, text=新)` → search 只返回新版本 |
| A4-2 | 遗忘 | `memory_forget(id=X)` → 重启后不再进 system |
| A4-3 | 事件化 | update / forget 都落盘，重启后状态一致 |
| A4-4 | 冲突 | 更新不存在的 id → 返回明确错误，不新建 |

---

## A5 · 生产 stage handler（对应 P1-2 / G6）

| 编号 | 场景 | 通过条件 |
|---|---|---|
| A5-1 | 有监听者 | `runtime.create()` 后 `bus.listener_count("tools/pre-execute") >= 1` |
| A5-2 | 路径改写 | 生产 handler 改写 path → policy 判定的是改写后的路径（日志可查） |
| A5-3 | 审计 | `tools/post-execute` 监听者存在且产出可查询的审计事件 |
| A5-4 | 零 step | `agent/pre-step` 真实 handler 能拒绝一步，行为与 `test_stages.py` 一致 |
| A5-5 | 无测试依赖 | 注释掉测试里的假 handler，生产行为不变 |

---

## A6 · token 估算与超时（对应 P1-3 / G7 / G10）

| 编号 | 场景 | 通过条件 |
|---|---|---|
| A6-1 | 事前压缩 | 构造超预算历史 → 在发请求**之前**触发压缩，无 CONTEXT_OVERFLOW |
| A6-2 | 溢出重试 | 强制 400 → `force=True` 压缩 → 重发成功（专门集成测试） |
| A6-3 | 请求超时 | 假 adapter 卡住 → 到时限被收尾，写 turn/end{error} |
| A6-4 | turn 超时 | 多步任务超过总时限 → BLOCKED/ERROR，resident 槽位释放 |
| A6-5 | 取消优先 | 超时与取消同时发生 → 按取消处理 |

---

## A7 · 真实设备契约回放（对应 P1-4 / G4）

**原则**：用**真实抓取的 JSON fixture** 在 CI 里回放，不连真设备。

| 编号 | 场景 | 通过条件 |
|---|---|---|
| A7-1 | HA fixture | 真实实体 id 形状、brightness 0-255、`unavailable` 写法都能正确映射 |
| A7-2 | 服务调用后状态 | fixture 中 "200 但状态没变" → `ActionStatus.MISMATCH` |
| A7-3 | LLM fixture | 真网关抓的 usage / SSE 分帧 / sticky header 能正确折叠 |
| A7-4 | 状态表 | 每个 world 文档都有"已验证 / 未验证"清单 |
| A7-5 | live 诚实性 | 无 token 时 `pytest -m live` 仍 skip，不是假通过 |

---

## A8 · 并发隔离与人工接管（对应 P1-5 / G8 / G9）

| 编号 | 场景 | 通过条件 |
|---|---|---|
| A8-1 | 双进程竞争 | 两个进程同 session 并发 → 只有一个跑，另一个等待或明确拒绝 |
| A8-2 | resident 安全 | 淘汰只发生在空闲会话，正在跑的不会被踢 |
| A8-3 | turn-stopping | goal 未完成时策略能阻止 COMPLETED |
| A8-4 | 接管闭环 | pause → 人改 todo → resume → 新计划生效，旧副作用不重演 |
| A8-5 | 授权记忆 | 跨 turn 不复用授权（`test_approval_memory.py` 保持绿） |

---

## 验收记录模板（未来填写）

| 阶段 | 日期 | 执行命令 | 结果 | 证据路径 | 备注 |
|---|---|---|---|---|---|
| A1 | — | — | — | — | 尚未实施 |
| A2 | — | — | — | — | 尚未实施 |
| A3 | — | — | — | — | 尚未实施 |
| A4 | — | — | — | — | 尚未实施 |
| A5 | — | — | — | — | 尚未实施 |
| A6 | — | — | — | — | 尚未实施 |
| A7 | — | — | — | — | 尚未实施 |
| A8 | — | — | — | — | 尚未实施 |

**注意**：本表为空是诚实的——它表示这些能力**尚未实施**，不是"忘了填"。
