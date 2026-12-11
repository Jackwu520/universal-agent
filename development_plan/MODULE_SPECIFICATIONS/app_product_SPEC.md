# SPEC：app/product — 装配层与三个产品入口

> 源码快照 2026-12-11 · 9 个模块文件 · 依赖：**全部 13 层**（`ALLOWED["product"] = ALL_LAYERS`）。
> 原则 2：Agent 不依赖产品 Host；装配层是唯一知道"这是产品"的地方。

---

## 1. 模块目标
把各层实例拼成能对话的 Agent，提供 CLI / HTTP / Desktop 三个入口，并承担配置、会话管理、审批经纪、导出与摘要渲染。

## 2. 职责范围
- `runtime.py`：`Runtime.create`（装配一切，`agent`/`build_agent`/`rebind_agent`、`WorldGroup`、世界开关、工作区白名单、用量视图）
- `api.py`：FastAPI + SSE + 会话锁 + `residents` 常驻 + `/steer` `/inject` `/cancel` `/worlds` `/usage`
- `cli.py`：Typer 命令 + `ConsoleRenderer` + `ConsoleApprover`（默认拒绝）
- `desktop.py`：uvicorn 后台线程 + Edge `--app` 窗口 + 端口复用 + 错误页 + selftest
- `config.py` / `profiles.py` / `export.py` / `summary.py`

## 3. 非职责范围
- Runtime **不是 Control Plane**（只是本机宿主）
- 不放 Agent 逻辑（Agent 在 agent/runtime）
- 配置密钥不进 HTTP 响应与日志

## 4. 当前实现（源码核实）
`Runtime.create:181` 装配链：`LlmRegistry.from_env → Workspace/LocalExecution → SpillStore → MemoryStore → ToolRegistry → build_default_tools → 各 World → Connector/MCP → Skill/Attachment → TypedEventBus → worlds.json`。MQTT/HA 配了连不上 → **启动失败不降级**（注释 :220）。

测试：`test_product.py`、`test_api_ui.py`、`test_desktop.py`(12)、`test_profiles.py`、`test_export.py`、`test_inbound.py`、`test_mcp_wiring.py`、`test_docs_layout.py`、`test_arch_diagram.py`。

## 5. 目标能力
保持装配职责；新增 `/events` 入口（P5，转发不解析）、`/pause` `/resume`（P5）、生产 stage handler 注册点（P1）、WorldGroup 能力声明（P4）。**Home 专属路由保留但标注为宿主便利入口**。

## 6. 现有类清单
`WorldGroup`·`Runtime`·`_RelayApprover`·`NewSession`·`RenameSession`·`SendMessage`·`InboxText`·`HomeAction`·`ApprovalDecision`·`WorldToggle`·`WorkspaceSwitchRequest`·`SettingsPatch`·`ApprovalBroker`·`AppState`·`ConsoleRenderer`·`ConsoleApprover`·`Profile`·`StaticSource`·`Settings`。

## 7. 候选新增类
无（事件路由与 pause 端点是函数 + 请求模型，不是新类）。

## 8. 需要调整职责的类
- `Runtime` — **MODIFY（候选）**：`create` 里注册生产 stage handler（G6）；`WorldGroup` 加能力声明（P4）；加 pause/resume 的 Agent Construction 支持（P5）
- `api.py::create_app` — **MODIFY（候选）**：加 `/events`（按 session_id 路由，不按 world 名）、`/pause` `/resume`
- 其余 — **KEEP**

## 9. 函数级规格（核心）

| 函数 | 签名 | 职责 / 规则 | 调用者 → 被调用者 | 异常 / 状态 | 测试 | 标记 |
|---|---|---|---|---|---|---|
| `Runtime.create` | `async (settings, *, llm=None, transport=None, clock=None) -> Runtime` | 装配一切（见 §4）；MQTT/HA 连不上启动失败 | lifespan/CLI/Desktop | 配置失败→启动失败 | test_product | KEEP（+handler 注册） |
| `Runtime.agent` / `_turn_deps` | `(log, *, approver, permission, bus, profile, tools...) -> Agent` | 造这轮的 executor + services + config；传同一 bus | api._resident / CLI / 子代理 | — | test_agent_loop | KEEP |
| `Runtime.rebind_agent` | `(agent, log, *, ...) -> None` | 常驻 Agent 换每轮参数；running 时拒绝（Agent 守卫） | api._resident | — | test_inbound | KEEP |
| `Runtime.switch_workspace` | `(raw) -> dict` | 白名单外拒绝（UI 不是越权口，D-052） | api `/workspace` | 拒绝 | test_profiles | KEEP |
| `Runtime.set_world_enabled` | `(name, enabled) -> dict` | 只影响模型可见性，不碰后台连接（不变量 4） | api `/worlds` | 写盘失败只记日志 | test_worlds | KEEP |
| `Api._resident` | `async (rt, session_id, rebind=True) -> (SessionLog, Agent)` | residents 命中 move_to_end，否则加载+build；rebind=False 用于 /inject（不启动 turn 不换参数） | send_message/inject | — | test_inbound:118 | KEEP |
| `Api.send_message` / `stream` | `async (session_id, payload)` | 锁→resident→commands.parse→send→run_turn；stream 注入 SSE 监听 | 前端 | — | test_api_ui | KEEP |
| `AppState.lock` | `(session_id) -> asyncio.Lock` | 同 session 串行（进程内） | api 各端点 | 多进程无共享锁（G9，P5） | test_inbound | KEEP |
| `ApprovalBroker.approve/resolve` | `async / (call_id, decision) -> bool` | 把"等审批"变成可查询可答复状态 | ToolExecutor._ask / UI | 超时→deny | test_product:54 | KEEP |
| `Settings.load` | `classmethod(*, workspace=None, env=None, dotenv=True) -> Settings` | `.env` + 进程环境覆盖（D-009）；工作区白名单、世界开关 | Runtime.create / CLI | — | test_profiles | KEEP |
| `desktop.main` | `(argv=None) -> int` | 端口复用→起 server→Edge --app→等关闭→stop_server | 桌面启动 | 失败→错误页 | test_desktop | KEEP |

## 10. 数据结构与 Schema
- `Settings`（StrictModel）：workspace / session_dir / attachments_dir / skills_root / model / permission / budgets / world 开关 / providers
- `WorldGroup`：name / tool_names（+ 候选 capability 声明字段）
- 请求模型：`SendMessage`（text + command）/ `InboxText` / `ApprovalDecision` / `SettingsPatch`（api_key 空=不改）

## 11. 对外接口
`Runtime`（create/agent/rebind_agent/new_session/list_sessions/world_status/usage_view/settings_view/close）；HTTP 端点；CLI 命令；Desktop main。

## 12. 依赖关系
依赖全部 13 层；被三个入口（api/cli/desktop）与测试使用。无上层依赖（顶端）。

## 13. 调用链
见 `DEPENDENCY_GRAPH.md` §2.4。三个入口都汇入 `Agent.run_turn`；HTTP 多一层 residents + rebind。**不要把三条路径混成一条虚构流程**。

## 14. 异常处理
- MQTT/HA/MCP 配了连不上 → 启动失败，不降级 mock
- `_save_world_state` 写失败只记日志（不让点击变 500）
- `forget_port` 只删自己写的那份（第二个实例退出不抹第一个地址）
- 缺前端构建产物 → `_mount_ui` 静默跳过（API 不因缺页面不可用）

## 15. 安全要求
- `settings_view` 密钥只回掩码，完整 key 不进 HTTP/日志
- `switch_workspace` 白名单制（D-052）
- `ConsoleApprover` 默认拒绝（回车=拒绝，显式 y 才批准）
- 会话锁防同 session 并发（多进程锁外置属 P5）
- `/events` 路由按 session_id，不按 world 名（A1-6）

## 16. 单元测试
现有：test_product / api_ui / desktop / profiles / export / docs_layout / arch_diagram。

## 17. 集成测试
`test_product.py:54`（TestClient 端到端审批）、`test_api_ui.py`（SSE 事件）、`test_desktop.py`（启动器 + selftest）、`test_inbound.py`（inject/status）。

## 18. 回归测试
- 分层守门不被放宽（product 在顶端可用全部层，但下层不能反向）
- 世界开关不影响后台连接（不变量 4）
- 密钥掩码不回显

## 19. 验收标准
- A5-1：`Runtime.create` 后 stage listener ≥ 1
- A1-6：`grep -ri "home|mobile|iot" core/session agent/runtime` 为空（路由按 session_id）
- A8-1：两进程并发同 session 只有一个跑（P5 锁外置后）
- 既有文档守卫（test_docs_layout / test_arch_diagram）全绿

## 20. 尚未确认的问题
- 桌面端完整端到端会话 UNKNOWN（`test_desktop.py` 多为启动器行为）
- `residents` 淘汰策略在多 worker 下的表现 UNKNOWN（P5）
- `/events` 唤醒路由（哪个 session）需与 P5 EventSource 一起设计
