# 验收标准（PHASE 0-F）

> 快照 2026-12-11 · 每条标准写清：怎么跑 / 通过条件 / 不通过的现象。
> 本文件汇总 A1–A8 与通用门槛，是判断"任务完成"的唯一口径。

---

## 0. 通用门槛（每个阶段都必须过）

| 检查 | 命令 / 方法 | 通过条件 | 不通过的现象 |
|---|---|---|---|
| 静态检查 | `python scripts/check.py` | ruff + mypy + pytest 全绿 | 任一红 |
| 分层守门 | `pytest tests/test_layering.py` | 无反向 import，**不新增白名单** | 出现新 ALLOWED 条目或反向依赖 |
| 事实不变量 | `assert_no_silent_loss` 类断言 | 视野消失的每个 seq 有事件解释 | 有 seq 无声消失 |
| 无回归 | 全量 pytest | 用例数只增不减，历史断言不放宽 | 用例减少或断言被弱化 |
| 真实设备 | 不执行 | live 测试仍默认跳过 | 为验收连了真设备 |
| 文档同步 | test_docs_layout / test_arch_diagram | 新增模块已写进两份文档 | 测试指名道姓报缺 |

---

## A1 · 外部事件落盘（P5-01 / G1）

| 编号 | 场景 | 通过条件 | 不通过现象 |
|---|---|---|---|
| A1-1 | 落盘 | `POST /events` 灌事件 → 日志出现 `external/event`，payload 无损 | 只在内存 |
| A1-2 | 重启存活 | close → 重新 `SessionLog.load` → 事件仍在，未消费状态可区分 | 重启后消失 |
| A1-3 | 不唤醒 | 空闲 agent 收非唤醒事件 → `fake.calls==0`，status IDLE | 凭空起 turn |
| A1-4 | 唤醒路由 | 两个 session，指定其一 → 只有目标起 turn | 广播唤醒 |
| A1-5 | 下一步可见 | step 间到达 → 下一步请求能看到 | 事件丢失 |
| A1-6 | 无世界名渗透 | `grep -ri "home\|mobile\|iot" core/session agent/runtime` → 空 | 核心出现 world 名 |

---

## A2 · 暂停 / 原地恢复（P5-02 / G2）

| 编号 | 场景 | 通过条件 |
|---|---|---|
| A2-1 | 暂停点 | 第 2 步 pause → `agent/paused` 事件 + checkpoint，status PAUSED |
| A2-2 | checkpoint 内容 | 含当前 step、边界 seq、在途工具三分类（未启动/无结果/有结果） |
| A2-3 | 崩溃恢复 | pause 后重启 → `SessionLog.load` 读出 checkpoint |
| A2-4 | 原地续跑 | resume → 只执行剩余步骤，已完成 tool_call 不重复下发 |
| A2-5 | 幂等 | 连续 resume 两次，第二次不产生新事件 |
| A2-6 | 取消优先 | pause 期间 cancel → ABORTED，不被 resume 复活 |

**不通过现象**：resume 从 turn 开头重跑；工具副作用执行两次；pause 状态只在内存。

---

## A3 · 跨 World 编排（P4-01/02 / G3）

| 编号 | 场景 | 通过条件 |
|---|---|---|
| A3-1 | 能力发现 | `/worlds` 返回每个 world 的能力声明（读/写/前置观察） |
| A3-2 | 三 world 任务 | web 查资料 + 本地写文件 + news 摘要，一个 turn 完成 |
| A3-3 | 状态跟踪 | 三个子任务状态都能从 `todo/update` + `tool/*` 投影出 |
| A3-4 | 结果汇总 | 生成一条汇总事件，含三路结果摘要 |
| A3-5 | 部分失败 | 一路失败 → 明确"部分完成"，不说"全部完成" |
| A3-6 | 无跨 world import | `test_worlds_do_not_import_each_other` 仍绿 |

**不通过现象**：只有 last tool result 留上下文；失败被静默吞；为编排让 world import 彼此。

---

## A4 · 记忆更新与遗忘（P1-04 / G5）

| 编号 | 场景 | 通过条件 |
|---|---|---|
| A4-1 | 更新 | write(id=X) → update(id=X, 新文本) → search 只返回新版本 |
| A4-2 | 遗忘 | forget(id=X) → 重启后不再进 system |
| A4-3 | 事件化 | update/forget 都落盘，重启状态一致 |
| A4-4 | 冲突 | 更新不存在 id → 明确错误，不新建 |

---

## A5 · 生产 stage handler（P1-05 / G6）

| 编号 | 场景 | 通过条件 |
|---|---|---|
| A5-1 | 有监听者 | `Runtime.create()` 后 `bus.listener_count("tools/pre-execute") >= 1` |
| A5-2 | 路径改写 | 生产 handler 改写 path → policy 判改写后的值（日志可查） |
| A5-3 | 审计 | `tools/post-execute` 监听者存在且产出可查审计事件 |
| A5-4 | 零 step | `agent/pre-step` 真实 handler 能拒绝一步，行为与 test_stages 一致 |
| A5-5 | 无测试依赖 | 注释掉测试假 handler，生产行为不变 |

---

## A6 · token 估算与超时（P1-02/03 / G7/G10）

| 编号 | 场景 | 通过条件 |
|---|---|---|
| A6-1 | 事前压缩 | 构造超预算历史 → 发请求**前**压缩，无 CONTEXT_OVERFLOW |
| A6-2 | 溢出重试 | 强制 400 → force 压缩 → 重发成功（专门集成测试） |
| A6-3 | 请求超时 | 假 adapter 卡住 → 到时限收尾，写 `turn/end{error}` |
| A6-4 | turn 超时 | 多步超总时限 → BLOCKED/ERROR，resident 释放 |
| A6-5 | 取消优先 | 超时与取消同时发生 → 按取消处理 |

---

## A7 · 真实设备契约回放（P3-01 / G4）

| 编号 | 场景 | 通过条件 |
|---|---|---|
| A7-1 | HA fixture | 真实实体 id 形状、brightness 0-255、unavailable 写法正确映射 |
| A7-2 | 服务调用后状态 | "200 但状态没变" → `ActionStatus.MISMATCH` |
| A7-3 | LLM fixture | 真网关 usage/SSE 分帧/sticky header 正确折叠 |
| A7-4 | 状态表 | 每个 world 文档都有"已验证/未验证"清单 |
| A7-5 | live 诚实性 | 无 token 时 `pytest -m live` 仍 skip，不假通过 |

---

## A8 · 并发隔离与人工接管（P5-03 / G8/G9）

| 编号 | 场景 | 通过条件 |
|---|---|---|
| A8-1 | 双进程竞争 | 两个进程同 session 并发 → 只有一个跑 |
| A8-2 | resident 安全 | 淘汰只发生在空闲会话，正在跑的不被踢 |
| A8-3 | turn-stopping | goal 未完成时策略能阻止 COMPLETED |
| A8-4 | 接管闭环 | pause → 人改 todo → resume → 新计划生效，旧副作用不重演 |
| A8-5 | 授权记忆 | 跨 turn 不复用授权（test_approval_memory 保持绿） |

---

## 阶段完成判定

一个任务只有在以下**全部**成立时才算完成：

1. 对应 A 编号全部通过（或明确标注未实施及原因）。
2. 通用门槛全绿。
3. 关键回归 R1–R10 无回退。
4. `CHANGE_MANAGEMENT/IMPLEMENTATION_STATUS.md` 已更新为真实状态。
5. 若涉及架构调整，DECISION_LOG 中已获批准。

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

**空表是诚实的**：表示这些能力尚未实施，不是"忘了填"。
