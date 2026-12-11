# P5 任务：长期运行、Pause/Resume、多进程部署与产品化

> 优先级 P5 · 目标：外部事件落盘（G1）、暂停/原地恢复（G2）、多进程隔离（G9）、产品化收尾。
> **铁律**：SessionLog 仍在 Agent 内；Control Plane 只通过四条虚线接口接入，不侵入 Agent。

---

## P5-01 · 外部事件落盘 + EventSource 契约（G1）

- **目标**：让外部推送（中台告警、设备上报、定时、审批结果）落盘为 `external/event`，崩溃不丢；提供唯一的新核心原语——唤醒路由（按 session_id）。
- **依赖任务**：P0-01；**需用户批准（GATE-3）**：扩展 SessionEventType 闭集 + 新 HTTP 入口。
- **涉及模块**：`core/session`（events.py / log.py / repair.py / projection.py）、`agent/runtime`（inbox.py / agent.py）、`app/product`（api.py）。
- **涉及文件**：`core/session/events.py`（闭集）、`core/session/log.py`（构造方法）、`core/session/repair.py`（新事件处理）、`agent/runtime/inbox.py`（InboxItem.payload）、`agent/runtime/agent.py`（inject 前落盘）、`app/product/api.py`（`POST /events`）。
- **涉及类**：`SessionEventType`（MODIFY）、`InboxItem`（MODIFY：结构化 payload）、新增候选 `ExternalEventData`。
- **涉及函数**：`SessionLog.external_event(...)`（ADD 候选）、`Agent.inject`（MODIFY：先落盘再入队）、`api /events`（ADD 候选）。
- **需要新增的接口**：`external/event` 事件类型 + `POST /events`（world + type + payload，核心只转发不解析）。
- **允许的架构变化**：扩展事件闭集；inbox 加 payload；核心代码不出现 world 名（按 session_id 路由）。
- **不允许修改的范围**：不改 loop 结构、tool 协议、World 契约、prompt；不把 SessionLog 迁到中台；不实现设备注册/账号等 CP 能力。
- **测试计划**：A1-1（落盘 payload 无损）、A1-2（重启存活、未消费状态可区分）、A1-3（不唤醒）、A1-4（唤醒路由只命中目标 session）、A1-5（step 间可见）、A1-6（核心无 world 名）。
- **验收标准**：六条 A1 全绿；"模型可见 ⟺ 已记录"破口补上；核心 grep 无 world 名。
- **回滚方案**：移除事件类型/构造/端点，inbox 退回纯 text；旧日志中的 external/event（若有）由 repair 跳过或兼容忽略。

---

## P5-02 · 暂停 / checkpoint / 原地恢复（G2）

- **目标**：长任务可跨进程挂起并从断点继续，已执行的副作用与已折叠产物不重来。
- **依赖任务**：P5-01（暂停信号可能来自外部事件；checkpoint 必须事件化）；**需用户批准（GATE-4）**。
- **涉及模块**：`agent/runtime`（agent.py、新 pause.py 候选）、`core/session`（events.py、repair.py）、`app/product`（api.py）。
- **涉及文件**：候选 `agent/runtime/pause.py`、`core/session/events.py`、`core/session/repair.py`、`app/product/api.py`、`tests/test_pause_resume.py`（新增）。
- **涉及类**：新增候选 `PauseController`；`AgentStatus`（MODIFY：PAUSED）；`Agent`（MODIFY：pause/resume）。
- **涉及函数**：`Agent.pause()` / `Agent.resume()`（ADD 候选）；checkpoint 内容为 step + 边界 seq + 在途工具三分类（复用 `repair.py` 判定）。
- **需要新增的接口**：`agent/paused` 事件 + `POST /sessions/{id}/pause` `/resume`。
- **允许的架构变化**：checkpoint 必须是**事件**（不是内存快照）；resume 从 checkpoint 重建。
- **不允许修改的范围**：不污染 `TurnEndReason` 七元闭集（pause 用独立事件）；不改取消优先级；不把 checkpoint 放到 Control Plane。
- **测试计划**：A2-1（暂停点事件+checkpoint+PAUSED 状态）、A2-2（checkpoint 内容三分类）、A2-3（崩溃后 load 读出）、A2-4（原地续跑不重复下发）、A2-5（连续 resume 幂等）、A2-6（pause 期间 cancel→ABORTED 不被复活）。
- **验收标准**：六条 A2 全绿；resume 不从 turn 开头重跑；工具副作用不执行两次。
- **回滚方案**：移除 pause 事件/端点/方法；AgentStatus 去掉 PAUSED；用 cancel 重来作为退路（当前行为）。

---

## P5-03 · 多进程会话锁外置（G9）

- **目标**：支持多 worker 部署时不双跑同一会话。
- **依赖任务**：P5-01；**需批准（GATE-5）**：改变部署模型。
- **涉及模块**：`app/product`（api.py AppState.lock / residents）、部署配置。
- **涉及文件**：`app/product/api.py`、`app/product/config.py`（锁配置）、部署文档。
- **涉及类**：`AppState`（MODIFY：外置锁抽象）；候选 `SessionLock(Protocol)`。
- **涉及函数**：`AppState.lock(session_id)`（MODIFY：文件锁 / Redis 锁）；resident 淘汰只针对空闲会话（保持）。
- **需要新增的接口**：`SessionLock.acquire/release`（候选）；配置项（`UA_SESSION_LOCK`）。
- **允许的架构变化**：锁外置；会话亲和（sticky routing）作为替代方案需评审。
- **不允许修改的范围**：不改 Agent 语义；不改会话日志格式；单 worker 行为必须不变。
- **测试计划**：A8-1（两进程同 session 只有一个跑）、A8-2（resident 淘汰不踢正在跑的）、A8-5（授权记忆跨 turn 不复用）。
- **验收标准**：多 worker 不双跑；单 worker 回归全绿。
- **回滚方案**：配置切回进程内锁（保留实现，默认关闭）；无需数据迁移。

---

## P5-04 · 产品化收尾

- **目标**：桌面端完整端到端会话验证、各 World 状态表维护、文档一致性复核。
- **依赖任务**：P3、P4。
- **涉及模块**：`app/product`（desktop.py）、全部文档。
- **涉及文件**：`app/product/desktop.py`、`docs/MAP.md` / `ARCHITECTURE.html`（实施时同步）、`development_plan/CHANGE_MANAGEMENT/*`。
- **涉及类**：无生产类调整；`Runtime`（KEEP）。
- **涉及函数**：`desktop.main`（KEEP，补 E2E 验证）。
- **需要新增的接口**：无。
- **允许的架构变化**：仅测试与文档；不改生产语义。
- **不允许修改的范围**：不放宽任何测试；不改 live skip 逻辑；不擅自改旧文档（差异记录到 DECISION_LOG）。
- **测试计划**：桌面端 E2E（启动→对话→关闭）；文档守卫 test_docs_layout / test_arch_diagram；全量 pytest。
- **验收标准**：桌面端会话不再是 UNKNOWN；文档与源码一致；IMPLEMENTATION_STATUS 更新到真实状态。
- **回滚方案**：仅文档/测试变更，回滚无风险。

---

## 阶段边界

- P5 **不实现** Control Plane 六项能力（设备台账、账号、统一策略下发执行、集中监控写入、日志集中拷贝、配置中心服务端）；只定义四条虚线接口的 Agent 侧契约。
- 所有涉及事件闭集扩展（P5-01/02）必须先获批准，并同步 repair / projection / surface 三处。
- 不修改真实设备；pause/resume 测试用 Fake 与进程重启，不连设备。
