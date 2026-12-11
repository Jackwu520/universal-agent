# 集成测试计划（PHASE 0-F）

> 快照 2026-12-11 · 回答"多模块装配后怎么测、契约怎么守、外部依赖怎么替换"。
> 只用 Fake / 内存 provider；不连真设备、不连真实模型服务。

---

## 1. 集成层次

| 层次 | 装配范围 | 入口 | 证据 |
|---|---|---|---|
| L1 工具装配 | ToolRegistry + ToolExecutor + Policy + Fake 工具 | `build_default_tools` / `build_*_tools` | test_tools / test_worlds |
| L2 Agent 闭环 | SessionLog + ContextBuilder + FakeLLM + ToolExecutor + TypedEventBus | `Agent.run_turn` | test_agent_loop / test_mock_world |
| L3 宿主装配 | Runtime.create + TestClient（HTTP）/ CLI | `api.create_app` / `cli.main` | test_product / test_api_ui |
| L4 端侧装配 | desktop bootstrap + selftest（本进程/server loop） | `desktop.main` | test_desktop |

**三条路径不混**：CLI / HTTP / Desktop 都汇入 `Agent.run_turn`，但 HTTP 多一层 `residents` + `rebind`（见 `DATA_FLOW.md`）。

---

## 2. L2 Agent 闭环集成（核心）

### 2.1 现有集成证据（源码可定位）

| 场景 | 测试 | 断言要点 |
|---|---|---|
| 工具调用往返 | `test_agent_loop.py:200 test_tool_call_round_trip` | LLM 给 tool_call → 执行 → tool_result → 下一步 |
| 三步家居任务 | `test_mock_world.py:240` | 一个 Agent loop 真正跑完 read→write→answer |
| 多轮与重启 | `test_agent_loop.py:384 test_multi_turn_and_resume` | 重载后 system 不重写、seq 连续 |
| 审批端到端 | `test_product.py:54` | TestClient 发起 → approval_asked/decided 事件顺序 |
| 事件顺序 | `test_agent_loop.py`（plain_text_turn_event_sequence） | 事件序列而非最终文本是主断言（D-008） |

### 2.2 待补集成（按任务）

| 任务 | 新增集成测试 | 装配范围 | Fake 替换点 |
|---|---|---|---|
| P1-01 | `test_turn_stopping.py` | Agent + stage bus + goal 投影 | FakeLLM + Fake goal 服务 |
| P1-02/03 | `test_context_overflow.py` | Agent + TokenMeter + Fake adapter（可控制 400/卡住） | FakeLLM adapter |
| P1-04 | test_extensions 补 A4 | MemoryStore(临时目录) + Agent sources | 真实文件 IO（临时目录） |
| P1-05 | test_stages 补 A5 | Runtime.create 后 bus listener 计数 | 无（真实装配） |
| P2-01/02/03 | Mobile Runtime 进程测试 | 独立进程 + FakeMobileStore | Fake 后端，不连 adb |
| P4-01/02 | `test_cross_world.py` | Web/Music/News fake + 本地文件 + 模型 | Fake provider + Workspace 临时根 |
| P5-01 | `test_external_events.py` / test_inbound 补 A1 | api + Agent + SessionLog 临时 store | HTTP TestClient |
| P5-02 | `test_pause_resume.py` | Agent + checkpoint 事件 + 进程重启模拟 | FakeLLM 可暂停 |

---

## 3. 契约测试（Contract Test）

契约测试验证"接口形状与事件序列"而非结果文本，是本项目最强的一类证据（D-008）。

| 契约 | 测试 | 不变量 |
|---|---|---|
| 工具流水线 | `test_stages.py` | pre < policy < body < post < 落盘；pre 改参后重新校验 |
| 流水线顺序 | `test_tools.py` | 参数校验失败回 outcome 不抛；输出校验失败不判工具失败 |
| 事件序列 | `test_agent_loop.py` / `test_product.py` | turn/start→step→tool→turn/end；审批事件成对 |
| 事实不变量 | `test_compaction.py::assert_no_silent_loss` | 视野消失的 seq 有 surface.replace |
| 会话一致性 | `test_session.py:94/111/134/178` | seq 连续、撕裂尾部、中间损坏拒绝 |
| 分层 | `test_layering.py` | 依赖方向、World 隔离、顶层三包 |
| 文档同步 | `test_docs_layout.py` / `test_arch_diagram.py` | 文件/包集合与文档一致 |
| World 六件套 | `test_worlds.py` | 工具定义与隔离 |

---

## 4. Fake / Mock 替换策略

| 外部依赖 | Fake 实现 | 测试注入点 | 真实性边界 |
|---|---|---|---|
| 模型 | `tests/fakes/fake_llm.py` | `Runtime.create(llm=FakeLlmRegistry)` | 只证明协议正确，不证明真实模型行为 |
| 会话存储 | 临时目录 `JsonlStore(tmp_path)` | `Runtime.create(settings with session_dir=tmp)` | 真实文件 IO，但不是分布式存储 |
| 本地执行 | `Workspace(tmp_path)` + `LocalExecution` | 临时工作区根 | 真实 shell，但受沙箱/平台限制 |
| Home | `MockHomeStore` / `fake transport` | `build_home_tools(mock)` | 不证明真 HA/MQTT |
| Mobile | `FakeMobileStore` | `build_fake_mobile_tools` | 不证明真 adb |
| Web | httpx `MockTransport` | `HttpFetchProvider(transport=...)` | 不证明真网 |
| Music/News | `FakeMusicProvider` / `FakeNewsProvider` | Seam.register(fake) | 不证明真源 |
| MCP | `tests/fixtures/mcp_echo_server.py` | 真起一个 echo server 子进程 | 证明 stdio 协议，不证明真实 MCP server |
| 审批 | 脚本 Approver | `ToolExecutor(approver=...)` | 不证明 UI 弹窗交互 |

**原则**：Fake 必须实现与真实相同的 Protocol；Fake 与契约一致性由专门测试守（`test_mobile_wiring.py`、`test_mock_world.py`）。

---

## 5. 集成测试执行顺序（建议）

```
1. python scripts/check.py            # ruff + mypy + 全量 pytest（通用门槛）
2. pytest tests/test_layering.py      # 分层守门（R1）
3. pytest tests/test_docs_layout.py tests/test_arch_diagram.py   # 文档守门（R2）
4. pytest tests/test_session.py tests/test_recovery.py tests/test_compaction.py  # 事实层（R3/R4）
5. pytest tests/test_agent_loop.py tests/test_inbound.py tests/test_stages.py    # Agent 闭环（R5/R6/R10）
6. pytest tests/test_tools.py tests/test_policy.py tests/test_approval_memory.py # 工具+权限（R7/R9）
7. pytest tests/test_mock_world.py tests/test_product.py tests/test_api_ui.py    # E2E（L2/L3）
8. pytest -m "not live"               # 排除真实环境组
```

**注意**：`-m live` 组（home_ha_live、live_provider）默认跳过；本任务书禁止连真实设备，不主动运行它们。

---

## 6. 集成测试的"真实边界"声明

以下场景即使集成测试全绿，也**不能**宣称真实能力可用：

- Mobile 真机任务闭环（真 adb 设备行为 UNKNOWN）
- Home 真 HA/MQTT 实体 id 与亮度口径（live 默认 skip）
- 真 provider 的 usage 字段与 SSE 分帧（live 默认 skip）
- 桌面端完整对话会话（test_desktop 多为启动器行为，UNKNOWN）
- 多 worker 并发（residents 是进程内 OrderedDict，G9）

这些由 [`REAL_WORLD_TEST_PLAN.md`](REAL_WORLD_TEST_PLAN.md) 单独规划，且本轮不执行。
