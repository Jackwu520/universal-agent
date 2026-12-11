# 开发任务清单索引（PHASE 0-E）

> 快照 2026-12-11 · 本轮只规划不实施 · 每项任务独立交付、可单独验收、有回滚方案。
> 分阶段执行顺序：P0 → P1 → P2 → P3 → P4 → P5；**P1 不含任何 Control Plane 功能**。

---

## 1. 任务总表

| Task ID | 阶段 | 目标 | 依赖 | 需用户批准 | 验收文档 |
|---|---|---|---|---|---|
| `P0-01` | P0 | 总任务书与模块契约冻结（本轮已完成） | 无 | 否（已完成） | MASTER_PLAN / SYSTEM_DESIGN |
| `P1-01` | P1 | 完成判定策略可插拔（G8） | P0 | 否 | `P1_AGENT_CORE.md` A-1 |
| `P1-02` | P1 | 事前 token 估算 + 溢出重试测试（G7） | P0 | 否 | `P1_AGENT_CORE.md` A-2 |
| `P1-03` | P1 | turn/LLM 请求级超时（G10） | P1-02 | 否 | `P1_AGENT_CORE.md` A-3 |
| `P1-04` | P1 | 记忆更新与遗忘（G5） | P0 | 否 | `P1_AGENT_CORE.md` A-4 |
| `P1-05` | P1 | 生产 stage handler 接线（G6） | P0 | 否 | `P1_AGENT_CORE.md` A-5 |
| `P2-01` | P2 | Mobile Runtime 执行器骨架（独立进程） | P1-05 | **是** | `P2_MOBILE_WORLD.md` B-1 |
| `P2-02` | P2 | Open-AutoGLM Adapter（封装已有能力） | P2-01 | 否 | `P2_MOBILE_WORLD.md` B-2 |
| `P2-03` | P2 | Mobile Policy + Verify 闭环 | P2-01 | 否 | `P2_MOBILE_WORLD.md` B-3 |
| `P3-01` | P3 | 真机/真源契约回放（G4） | P0 | 否 | `P3_OTHER_WORLDS.md` C-1 |
| `P3-02` | P3 | Computer World 契约补齐 | P3-01 | 否 | `P3_OTHER_WORLDS.md` C-2 |
| `P4-01` | P4 | World 能力声明 + 发现（G3 前半） | P1 | 否 | `P4_CROSS_WORLD.md` D-1 |
| `P4-02` | P4 | 跨 World 分发 + 状态投影 + 汇总（G3 后半） | P4-01, P4-01 依赖外部事件落盘语义（P5-01 设计先行） | **是** | `P4_CROSS_WORLD.md` D-2 |
| `P5-01` | P5 | 外部事件落盘 + EventSource 契约（G1） | P0 | **是** | `P5_LONG_RUNNING.md` E-1 |
| `P5-02` | P5 | 暂停 / checkpoint / 原地恢复（G2） | P5-01 | **是** | `P5_LONG_RUNNING.md` E-2 |
| `P5-03` | P5 | 多进程会话锁外置（G9） | P5-01 | 是 | `P5_LONG_RUNNING.md` E-3 |
| `P5-04` | P5 | 产品化收尾（桌面 E2E、文档状态表） | P3, P4 | 否 | `P5_LONG_RUNNING.md` E-4 |

---

## 2. 依赖图（任务级）

```
P0-01(本轮)
   ├─ P1-01 G8完成判定 ← P1-03 超时
   ├─ P1-02 G7 token估算 ← P1-03
   ├─ P1-04 G5 记忆
   └─ P1-05 G6 stage handler
          └─ P2-01 Mobile Runtime骨架 [需批准] ← P2-02 Adapter ← P2-03 Policy/Verify
P3-01 真机契约回放 ← P3-02 Computer契约
P1-01 ─> P4-01 能力发现 ─> P4-02 跨World编排 [需批准] ← (P5-01 落盘语义)
P0-01 ─> P5-01 外部事件落盘 [需批准] ─> P5-02 pause/resume [需批准]
                                      └─> P5-03 多进程锁
P3 + P4 ─> P5-04 产品化收尾
```

---

## 3. 优先级边界（硬约束）

- **P1 只做 Agent Core 可靠性**：完成判定、Token 预算、LLM/Turn 超时、Memory 更新与遗忘、stage 接线。
- **禁止把以下放进 P1**：设备注册、账号/组织、统一策略下发、集中监控、外部事件持久化、pause/resume、跨 World 编排、Mobile Runtime。
- **P2 才碰 Mobile Runtime**，且必须是独立进程执行器，不是第二个 Universal Agent。
- **P4 才碰跨 World 协作**，不得引入第二 Planner。
- **P5 才碰长期运行**（外部事件落盘、pause/resume、多进程）。

---

## 4. 每项任务的统一结构

各阶段文件按以下字段描述每个任务：
`Task ID` · `目标` · `依赖任务` · `涉及模块` · `涉及文件` · `涉及类` · `涉及函数` · `需要新增的接口` · `允许的架构变化` · `不允许修改的范围` · `测试计划` · `验收标准` · `回滚方案`。

---

## 5. 用户批准门（必须暂停等待）

| 门 | 任务 | 原因 |
|---|---|---|
| GATE-1 | P2-01 | 新进程 + IPC + 专属环境，属扩大范围；涉及 K1-K6 硬约束 |
| GATE-2 | P4-02 | 新协调器 + 跨 World 状态；需确认不违反原则 4（唯一规划主体） |
| GATE-3 | P5-01 | 扩展 SessionEventType 闭集 + 新 HTTP 入口 |
| GATE-4 | P5-02 | 扩展事件闭集 + checkpoint + resume 语义 |
| GATE-5 | P5-03 | 外置锁改变部署模型 |

未获批准前，这些任务只能停留在设计状态，**不得实现**。
