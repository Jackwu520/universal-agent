# P4 任务：Universal Agent 跨 World 协作

> 优先级 P4 · 目标：能力发现 + 任务分发 + 跨 World 状态投影 + 结果汇总（修 G3）。
> **铁律**：Universal Agent 是唯一规划主体；不引入第二 Planner；World 不互相 import；状态来自事件投影，不建第二份可变状态。

---

## P4-01 · World 能力声明 + 发现（G3 前半）

- **目标**：让模型与 API 看到"每个 World 能解决什么问题、读还是写、需要什么前置观察"，而不只是工具名列表。
- **依赖任务**：P1（完成判定策略就绪，便于后续编排判断子任务完成）。
- **涉及模块**：`app/product/runtime.py`（WorldGroup）、`app/product/api.py`（`/worlds`）、各 World（候选能力声明数据）。
- **涉及文件**：`app/product/runtime.py`（`WorldGroup:103` / `world_status:709` / `set_world_enabled:726`）、`app/product/api.py`（`/worlds` 端点）、`tests/test_worlds.py`（补断言）。
- **涉及类**：`WorldGroup`（MODIFY：加 capability 声明字段）；各 World 的 store/caps（**KEEP**）。
- **涉及函数**：`WorldGroup.tool_names`（KEEP）、`Runtime.world_status`（MODIFY：投影新字段）、`/worlds` 处理函数（MODIFY）。
- **需要新增的接口**：`/worlds` 响应扩展字段（capability_kind / read_write / precondition / world name）——只读，不改 World Protocol。
- **允许的架构变化**：扩展投影字段；能力声明作为**数据**（不含逻辑），不塞进工具描述（MAP.md §2 的既有约定）。
- **不允许修改的范围**：不改各 World 的 Protocol / 工具实现 / PromptBuilder；不统一 Home/Mobile 接口形状；不 import World 彼此。
- **测试计划**：A3-1（`/worlds` 返回能力声明）、既有 `test_worlds.py` 不回退、`test_layering` 全绿。
- **验收标准**：能力声明可读/可查询；模型看到的 schema 未被污染；World 隔离测试通过。
- **回滚方案**：移除新投影字段，`/worlds` 退回原列表；World 代码零改动。

---

## P4-02 · 跨 World 分发 + 状态投影 + 汇总（G3 后半）

- **目标**：一条任务同时用多个 World 时，runtime 跟踪子任务状态、生成汇总事件、失败时标记"部分完成"。
- **依赖任务**：P4-01；外部事件落盘的语义（P5-01）需**设计先行**——跨 World 状态来自事件投影，而外部事件落盘是同一不变量的另一半。
- **需用户批准（GATE-2）**：新协调器 + 跨 World 状态语义；必须确认不违反原则 4（唯一规划主体）。
- **涉及模块**：`agent/runtime`（agent.py / events.py）、`core/session`（projection.py 新投影）、`app/product`（runtime.py 装配）。
- **涉及文件**：候选 `agent/runtime/cross_world.py`（新模块，非新包）、`core/session/projection.py`、`app/product/runtime.py`、`tests/test_cross_world.py`（新增）。
- **涉及类**：候选 `CrossWorldCoordinator`（**候选设计**）；`ProjectionRegistry`（MODIFY：加跨 World 投影 key）；`Agent`（MODIFY 最小：在 `_drive` 后调用投影）。
- **涉及函数**：候选 `coordinator.dispatch(subtask)` / `track(tool_call_id)` / `synthesize()`；`default_registry()`（MODIFY：注册新投影）。
- **需要新增的接口**：候选汇总事件（来自 `todo/update` + `tool/*` 的投影，不引入第二份可变状态）；不改 World Protocol。
- **允许的架构变化**：在 Agent 内加协调逻辑（仍是唯一规划主体）；状态走事件投影。
- **不允许修改的范围**：**不引入第二 Planner / 第二 Agent 类**；不改 World 内部；不让 World import 彼此；不建可变状态副本；不把 Control Plane 能力提前做进来。
- **测试计划**：A3-2（web 查资料 + 本地写文件 + news 摘要，一个 turn 完成）、A3-3（三个子任务状态可从投影读出）、A3-4（汇总事件含三路结果）、A3-5（一路失败→部分完成，不说全部完成）、A3-6（无跨 World import）。
- **验收标准**：五条 A3 全绿；失败被显式标记不静默吞；进度可从日志投影而非内存；模型仍是唯一规划主体。
- **回滚方案**：删除协调模块与新投影 key；`Agent._drive` 去掉调用点；事件格式保持向后兼容（旧日志无新字段时投影返回空）。

---

## 阶段边界

- 本阶段**不做**设备注册、账号、统一策略下发、集中监控（Control Plane，未来独立进程）。
- 本阶段**不碰** Mobile Runtime（P2）、不改 World 实现。
- 未获 GATE-2 批准前，P4-02 只停留设计，不得实现。
- 跨 World 状态必须来自事件投影（A3-3）；若发现需要第二份可变状态，停下来重新评审（说明设计有问题）。
