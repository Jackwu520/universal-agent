# PHASE_0_SUMMARY — 审计结论与下一阶段建议

> 审计范围：`E:\industry-agent` 全仓；只读，**未修改、删除、移动任何既有文件**。
> 报告集：本目录 7 份，全部基于 `.ua/audit/data.json`、`.ua/audit/reach.json`、`.ua/junit_v7.xml` 三份原始数据。
> 审计日期：2026-12-11。

---

## 1. 三句话结论

1. **结构已经等于目标架构，一处不差。** 5 分区、15 个坐标、5 个运行区、5 个测试桶、6 个文档桶全部就位，
   由 4 个架构元测试（45 例）机器守着。Phase 0 不需要"重新设计顶层"。
2. **主链路是真的，不是脚手架。** 对话循环、上下文装配、工具执行、权限判定、会话事实、
   六个世界、三种入口、唯一组合根——全部生产可达、有测试、0 失败。
3. **问题是"边界错位"和"实现缺席"，不是"结构错误"。** 5 处职责放错分区（尤其是
   `observability` 造成 3 个循环依赖）、4 个模块写完没接线、42 个占位包等实现。

---

## 2. 关键数字

| 维度 | 数值 |
|---|---|
| 源码 | 200 个 `.py` · 29,245 行 · 326 类 · 400 顶层函数 |
| 坐标 | 15 个（+3 个分区根 + 1 个 src 根） |
| 依赖边 | 51 条（坐标级） |
| 循环依赖 | **3 个真实环**（同一根因：observability 的位置） |
| 可达性 | 从 16 个入口出发，199 个子模块中 **149 可达**；**仅 1 个有实现的模块不可达**（包入口自身） |
| 只被测试可达 | **7 个模块**（4 个是真功能） |
| 占位包 | **42 个**，合计约 60 行 |
| 工具 | 54 个 `ToolDefinition`（内置 21 + 世界 33） |
| 配置键 | 54 个 `UA_*` |
| 测试 | 68 文件 · **1,046 例 · 0 失败 · 0 错误 · 0 跳过** · 142 s |
| 真实网关用例 | **0 个**（`live` 标记是空的） |
| 覆盖率 | **无数字**（未安装 `pytest-cov`，不编造） |

---

## 3. 五档实现状态统计

| 状态 | 覆盖范围 | 说明 |
|---|---|---|
| **已实现** | `agent/kernel` `intelligence`（主路径）`context`（主路径）`runtime`（主路径）`extensions/capabilities` `worlds`（5/6）`integrations` `platform/configuration` `platform/bootstrap` `interfaces`（3/6） | 主链路全部在此 |
| **部分实现** | `security`（1/7 子包）· `platform/infrastructure`（3/7） | 用简单方案顶住了，但目标架构要求的子模块大半是占位 |
| **只有接口 / 占位** | 42 个包（见 `PROJECT_INVENTORY.md` §6） | 有位置、有说明、无实现 |
| **尚未实现** | Knowledge/RAG · Workflow · Scheduler · 插件发现 · 容器沙盒 · 身份认证 · 审计 · 暂停恢复 · 多 agent · 通知 | 连位置都没有的只有"暂停/恢复"与"多 agent 编排"两项 |
| **已存在但未被调用** | `repair.py`（149 行）· `jobs.py`（146）· `container.py`（156）· `meter.py`（47）· `projection.py`（104）· `fold_surface_detailed` · `group_units` · `python_server` · `event_from_json` | 合计约 **600 行完整实现无人调用** |

---

## 4. 五个重大风险

| # | 风险 | 证据 | 影响 |
|---|---|---|---|
| R1 | **崩溃修复未接线**，但测试与文档都说"有恢复能力" | `repair.py` 生产 0 调用；`test_recovery.py` 8 处调用 | 进程中途被杀后，会话缺 turn 尾巴，且无人发现 |
| R2 | **3 个循环依赖**，根因是 `observability` 归错分区 | `metrics.py` ↔ `session/events.py` | 每加一个指标都在加重；未来拆包/并行开发会被卡 |
| R3 | **同一职责两处表达 4 组**（事件 / 插件 / 存储 / 审批） | 见 `DEPENDENCY_AUDIT.md` §5-B | Phase 1 极易写出两套并行实现 |
| R4 | **`live` 测试为空**，真实网关无自动化证据 | `grep @pytest.mark.live` → 0 | 接真模型是否可用，只能靠人肉跑 CLI |
| R5 | **`interfaces/api/app.py` 承担四件业务**，且知道一个具体世界的内部类型 | `app.py:56` import `home.model` | 入口变厚，安全与业务边界模糊；改 world 会牵动 API |

---

## 5. 六条待决策（不决策会卡住 Phase 1）

| # | 问题 | 建议 |
|---|---|---|
| D1 | `observability` 走 A/B/C 哪个方案 | **C**：指标随事实走，移到 `agent/context/session/` |
| D2 | 事件总线归 kernel 还是 platform | **kernel**；`platform/events` 改语义（跨进程桥）或删 |
| D3 | 审批归 security 还是 interfaces | **状态机归 security，渲染归 interfaces** |
| D4 | 插件是什么 | 先定语义再写 `platform/plugins`，否则不写 |
| D5 | `bundle.yaml` / `config/*.yaml` 要不要真生效 | 现在是纯声明。**要么写 loader，要么在文件里写明"只是文档"** |
| D6 | `repair` / `jobs` / `projection` / `meter` 接线还是删 | 接线 `repair` `meter` `projection`；`jobs` 与 `scheduler` 二选一 |

---

## 6. Phase 1 准入清单（建议，不是本次执行）

按"先修认知风险、再动结构、最后写新东西"排：

**第一步（低风险，先做）**
- 接 `repair`（P0-1）
- 补 3~5 条 `live` 用例，或删掉 live 口径（P0-2）
- 决定 `TokenMeter` 接线或删（P0-3）
- 清理 4 处确认无用的符号（P2-1/2/3/4）

**第二步（结构决策落地）**
- D1 `observability` 归属 → 消掉 3 个环
- D2 事件总线归属
- D3 审批状态机搬家
- D5 bundle / config 声明化

**第三步（才开始写新功能）**
- `platform/plugins`（D4 定完）
- `security/{approval,audit,sandbox}` 按 N1-N3
- `knowledge` / `workflows` / `scheduler` / `orchestration` 按排期

---

## 7. 审计纪律自查

| 任务书要求 | 执行情况 |
|---|---|
| 只读，不修改 / 删除 / 移动项目文件 | ✅ 只新增 `.ua/audit/*` 与本报告目录 |
| 不自动格式化或重写代码 | ✅ 未跑 formatter，未改任何 `.py` |
| 不自行创建新架构 | ✅ 映射以任务书 §二 为唯一标准 |
| 不因目录为空判定设计错误 | ✅ 42 个占位包全部判为 KEEP（位置）+ NEW（实现），无一条建议删除 |
| 不把预留模块描述为已实现 | ✅ 五档分开列；`platform/events`、`platform/plugins` 明确写"空占位" |
| 不隐瞒测试失败 | ✅ 0 失败如实写；`live` 为空、无覆盖率也如实写 |
| 不擅自修复审计中发现的问题 | ✅ 12 个可清理项、5 个 MOVE 全部只列入建议 |
| 影响架构的问题单独列出 | ✅ `DEPENDENCY_AUDIT.md` §5 四条 + 本文 §5 六条 |

---

## 8. 一句话给下一阶段

**结构不用再动了，动的是归属与接线。**

最贵的不是那 42 个空包，是 600 行写完却没人调用的代码和 3 个不出声的循环依赖——
它们让"测试全绿"变成了一个不够可靠的信号。

Phase 0 到此结束，**未进入 Phase 1**。
