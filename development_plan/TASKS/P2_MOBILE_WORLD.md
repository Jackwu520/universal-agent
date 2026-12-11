# P2 任务：Mobile World 真实任务闭环

> 优先级 P2 · 目标：建立可托管的 Mobile Runtime 执行器 + Open-AutoGLM Adapter + Policy/Verify 闭环。
> **硬约束**：Mobile Runtime 不是第二个 Universal Agent；不重复开发已有 Open-AutoGLM 能力；不引入 Mobilerun；不修改真实设备。

---

## P2-01 · Mobile Runtime 执行器骨架（独立进程）

- **目标**：在 Mobile World 下建立独立进程的执行器，接受 UA 下发的结构化任务，按步执行并回传验证证据；不持有 SessionLog、不改 prompt、不做跨 World 规划。
- **依赖任务**：P1-05（stage handler 接线，用于 Runtime 内策略钩子）；**需用户批准（GATE-1）**。
- **涉及模块**：新建执行器模块（候选 `app/worlds/mobile/runtime/` 或 `.iot/mobile_runtime/` 代码化，待批准选址）、`app/product/runtime.py`（装配入口）。
- **涉及文件**：候选 `runtime.py` / `task_manager.py` / `execution_controller.py` / `state_store.py`（新建，标注候选）；`app/worlds/mobile/caps.py`（MobileStore Protocol 保持）。
- **涉及类**：候选 `MobileRuntime` · `TaskManager` · `ExecutionController` · `StateStore`（均为**候选设计，未实现**）。
- **涉及函数**：候选 `MobileRuntime.submit(task) -> task_id`、`step()`、`cancel()`、`status()`、`close()`；IPC 边界函数（协议待定）。
- **需要新增的接口**：UA ↔ Mobile Runtime 的进程间协议（结构化任务 / 步骤回执 / 验证证据 / 取消信号）——**属扩大范围，必须批准**。
- **允许的架构变化**：新增独立进程与 IPC；Mobile World 内部新增执行器层。
- **不允许修改的范围**：不改 `MobileStore` Protocol；不改 Universal Agent loop；不改其他 World；不连接真实设备（本任务只搭骨架，用 FakeMobileStore）。
- **测试计划**：进程启动/关闭、任务提交、步间取消、崩溃隔离（设备异常不穿透到 UA）、Fake 后端闭环；不连真机。
- **验收标准**：执行器在独立进程跑通 Fake 任务；UA 主进程无 `openai`/`PIL` 依赖；`grep` 确认无第二套 Planner/SessionLog。
- **回滚方案**：删除新模块与装配入口；UA 退回现有 adb 直连（Mobile World 不受影响）。

---

## P2-02 · Open-AutoGLM Adapter（封装已有能力）

- **目标**：把 vendored Open-AutoGLM（commit 86f5538）封装成 Adapter，从 `PhoneAgent + step()` 接入，**绕开 `main.py`**，遵守 K1-K6 六条硬约束。
- **依赖任务**：P2-01。
- **涉及模块**：`app/worlds/mobile/runtime/`（候选 adapter 文件）、`.ua/autoglm/`（已有诊断脚本，只读复用）。
- **涉及文件**：候选 `open_autoglm_adapter.py`；不修改 `.iot/` 下的 vendored 源码（只读）。
- **涉及类**：候选 `OpenAutoGLMAdapter`（实现 P2-01 的执行协议）。
- **涉及函数**：候选 `start()/step()/cancel()/snapshot()`；把 upstream 的裸 `while` 替换为外部循环驱动 `step()`。
- **需要新增的接口**：Adapter 内部协议实现（不新增 UA 公共接口）。
- **允许的架构变化**：专属 Python 环境 + PATH 注入（项目 adb 在 `.iot/android/platform-tools/adb.exe` v37.0.3）；进程级硬停止。
- **不允许修改的范围**：不改 upstream 源码语义；不重复实现其 14 项可用能力；不用 Mobilerun；不改真实设备状态（本任务用 fake 或未连接验证）。
- **测试计划**：用已有 `.ua/autoglm/diag_*.py` 思路做参数/环境探针（只读）；Adapter 生命周期测试（启动/步进/取消/关闭）；确认步内阻塞只能靠进程级停止（K4）。
- **验收标准**：能从 `PhoneAgent + step()` 走通单步；不触发 `main.py` 两道硬门槛（adb/ADB Keyboard 自检）；不污染主进程全局（K5）。
- **回滚方案**：Adapter 是纯封装，删除即可；不动 vendored 源码与 UA 现有能力。

---

## P2-03 · Mobile Policy + Verify 闭环

- **目标**：在执行器里接通敏感策略（动作前拦截）与三轴验证（动作后证据），形成"观察→策略→动作→验证→回执"闭环。
- **依赖任务**：P2-01、P2-03 复用现有 `mobile/sensitive.py` 与 `mobile/verify.py`（**KEEP**）。
- **涉及模块**：`app/worlds/mobile`（sensitive.py / verify.py / attribution.py）、新执行器（候选 `verification_engine.py` / `policy_engine.py`）。
- **涉及文件**：执行器内候选文件；现有 mobile 模块只读复用。
- **涉及类**：候选 `PolicyEngine` · `VerificationEngine`；现有 `Verdict` / `SensitiveHit` / `FailureKind` 复用（KEEP）。
- **涉及函数**：复用 `assess_action` / `assess_typing` / `verify_tap` / `verify_swipe` / `verify_set_text` / `classify` / `record`；候选引擎函数把这些编排成闭环。
- **需要新增的接口**：无新公共接口（内部编排）。
- **允许的架构变化**：执行器内编排；验证结论作为结构化回执（ActionResult 五态 + 证据）。
- **不允许修改的范围**：不改 verify 判定逻辑（69 项测试守住）；不改敏感词表；不降低任何测试断言。
- **测试计划**：Fake 后端全流程（敏感命中→动作未发出；正常动作→前后快照→Verdict；失败→归因记录）；真机仅在 `live` 标记、用户明确授权后执行（本任务不连真设备）。
- **验收标准**：敏感命中时设备未被触碰（沿用 test_mobile_sensitive 口径）；每个动作有独立验证证据；归因日志可查。
- **回滚方案**：删除引擎编排（现有 verify/sensitive 不受影响）。

---

## 阶段边界与禁止事项

- 本阶段**不碰**其他 World（home/web/music/news）、不碰跨 World 编排、不碰 Control Plane。
- 本阶段**不连接真实设备**；真机验证属于 P3 且需 `live` 标记 + 用户授权。
- 本阶段不得让 Mobile Runtime 持有 UA 的 SessionLog 或决定 turn 结束。
- 任何涉及扩大范围的调整（GATE-1）未获批准前，P2-01/P2-02 不得实现。
