# AGENTS.md — 本仓库的强制约定

> 每个在本仓库动手的 Agent（人或模型）开工前必须读完这一页。违反下列任一条，改动一律打回。
> 完整交付协议：`docs/development/AGENT_HANDOFF_PROTOCOL.md`。

## 1. 项目是什么

UniversalAgent：统一个人智能体。电脑 / 手机 / 平板 / ESP32-S3 / 智能家居是**同一 Agent 的入口与执行终端**，不是互相独立的 Agent。

当前阶段目标只有一个：**能真正跑起来、能完成任务、能调工具的最小个人智能体**。不要为填满目录而开发。

## 2. 代码地图（改动落点，别放错）

```
src/universal_agent/
├── agent/          kernel / intelligence / context / runtime
├── extensions/     capabilities / worlds / integrations
├── security/       policy（审批入口）
├── platform/       configuration / infrastructure / services / events / plugins / bootstrap
└── interfaces/     cli / api / desktop / voice / device_gateway / notifications
```

- Model Provider → `agent/intelligence/providers`
- World → `extensions/worlds`（World 之间不得互相 import）
- Tool → `extensions/capabilities/tools`
- 依赖方向由 `tests/architecture/test_layering.py` 的 `RANK` / `PARTITION_RULES` / `BACK_EDGES` 机器强制

**架构红线**：不得新增 `ALLOWED` 白名单条目、不得新增 `BACK_EDGES` 逆流边、不得让 `agent/runtime` 依赖具体设备实现、不得让普通插件绕过 Security 审批入口。Package ≠ Plugin，不要每个类都包成 Plugin。

## 3. 任务与状态

- 任务编号 `TASK-001` 起，唯一，不复用。
- 状态闭集：`PENDING ASSIGNED RUNNING BLOCKED SUBMITTED REVIEWING REWORK ACCEPTED REJECTED CANCELLED`。
- 实施 Agent 只能报 `SUBMITTED` 或 `BLOCKED`。**只有主 Agent 能设 `ACCEPTED`。**自称完成不等于完成。

## 4. 交付物（六份，缺一份即拒收）

落在 `docs/development/tasks/TASK-xxx/`：

| 文件 | 内容要求 |
|---|---|
| `TASK.md` | 原始任务书：目标·范围·非目标·验收标准 |
| `DESIGN.md` | 实际设计：类/函数·接口·数据结构·调用流程·异常·取舍 |
| `IMPLEMENTATION.md` | 实际实现：新增/修改/删除文件·与原设计差异·未完成事项 |
| `TEST_REPORT.md` | 环境·命令·**PASS/FAIL/NOT_RUN/BLOCKED 四态分列**·失败原因·剩余风险 |
| `WALKTHROUGH.md` | 通俗说明：怎么工作·怎么验证·怎么扩展·当前限制 |
| `HANDOFF.md` | 状态·测试结果·设计符合性·未解决问题·分支与 commit |

`TEST_REPORT.md` 不得虚构，**没跑的测试不许写 PASS**。

## 5. 修改纪律

- 任务书里声明的 **write-set 之外一律不许改**。需要改更多，先向主 Agent 申请。
- 一个任务一个分支/worktree，`main` 只接收合并。
- **不得为了变绿而放宽断言、删测试、加 skip**。用例数只能增不能减。
- 不得 `--no-verify` 跳过钩子；不得用覆盖文件的方式解决冲突。
- 不得把未实现说成已实现，不得把预留模块说成已完成模块。

## 6. 质量门（提交前自己跑，并把原始输出贴进 TEST_REPORT）

```bash
python scripts/check.py                      # ruff + mypy + pytest
python -m pytest tests/architecture -q       # 分层 / 仓库布局 / 文档 / 架构图
```

**判红绿只认 junit xml 的 `failures` / `errors`**：pytest 收尾若报 `SAFE_DELETE_BULK_CONFIRM_REQUIRED` 导致退出码 1，是安全沙箱拦了临时目录清理，**不是测试失败**。

## 7. 文档同步

- `docs/` 只能是六桶：`architecture / contracts / development / guides / operations / plugins`。
- 新增模块必须同步 `docs/architecture/MAP.md` 与架构图，否则 `test_docs_layout` / `test_arch_diagram` 会红。
- 与旧文档说法不一致时，先在 `development_plan/CHANGE_MANAGEMENT/DECISION_LOG.md` 记差异，**不得静默改旧文档**。

## 8. 需要先问的 7 类决策

顶层架构调整 · 核心模块职责变化 · 公共接口与重要数据结构 · Security 安全底线与审批规则 · 大规模重构 · 重要功能或数据删除 · 明显增加复杂度的设计。

其余实现细节可自行决定，但重要取舍要记录。已批准的任务书条目视为已授权，不得在执行中二次扩权。
