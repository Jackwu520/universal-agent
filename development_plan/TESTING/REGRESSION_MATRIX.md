# 测试与回归矩阵（PHASE 0-F）

> 快照 2026-12-11 · 证据口径：VERIFIED 必须能定位到具体测试函数；Fake/Mock 通过 ≠ 真实环境通过。
> 实测 `tests/test_*.py` 共 **67 个文件**（agent_readiness 报告写 60，差异记入 DECISION_LOG）。

---

## 1. 测试分层与定义

| 类型 | 定义 | 证据强度 | 当前规模 |
|---|---|---|---|
| **Unit Test** | 单元纯逻辑，无外部 IO | 中（证明逻辑正确） | 大量（kernel/llm/tools/session 各层） |
| **Integration Test** | 多模块装配后协同，Fake/内存 provider | 中（证明接线正确） | `test_agent_loop` / `test_product` / `test_mock_world` |
| **Contract Test** | 验证接口形状/事件序列/不变量 | 高（证明契约不破） | `test_session` / `test_compaction` / `test_stages` / `test_layering` |
| **Fake / Mock Test** | 用 Fake 实现替换真设备/provider | **低（不证明真实能力）** | mobile 系列 400+、home mock 12 |
| **Real Provider Test** | 连真实模型服务（`-m live`） | 高但默认跳过 | `test_live_provider.py` |
| **Real Device Test** | 连真机/真 HA/MQTT | 高但默认跳过/需设备 | `test_home_ha_live.py` / `test_esp32_light.py` |
| **End-to-End Test** | 从入口到最终答复的完整闭环 | 高 | `test_mock_world.py:240` / `test_product.py:54` / `test_api_ui.py` |

**四条禁令**：①代码存在≠VERIFIED ②Fake 通过≠真实设备通过 ③上游有的能力≠本项目能力 ④无证据=UNKNOWN，不猜。

---

## 2. 每模块测试矩阵

| 模块 | 当前已有测试 | 缺少的测试 | 关键回归测试 | 真实环境验证状态 |
|---|---|---|---|---|
| core/kernel | test_kernel_cancel(6)/container/events/types, test_goal, test_todo | 无关键缺失 | 取消幂等/级联、三档派发、Cancelled 不被吞 | N/A（纯逻辑，VERIFIED） |
| core/llm | fold(13)/compat(26)/registry(4)/retry(5)/meter(3)/context_budget(15) | 400→force压缩→重发（A6-2）；事前估算（A6-1）；请求超时（A6-3） | usage 先于 finish、首 chunk 后不重试、取消不被吞 | 真 provider 默认 skip（UNKNOWN） |
| core/policy | test_policy(8) | pause 人工接管闭环（P5） | fail-closed、审批事件顺序、授权记忆按 turn 清 | N/A（判定逻辑 VERIFIED） |
| core/session | test_session/recovery(7)/compaction(11)/commands/export | external/event / agent/paused 落盘（A1/A2） | seq 连续、撕裂尾部、assert_no_silent_loss、重放一致 | N/A（事实层 VERIFIED） |
| core/execution | test_tools 中路径监狱/超时/取消/后台 | 容器/远端执行（未实现） | 路径越界拒绝、timed_out 如实报、取消优先 | 本地 shell VERIFIED；远端 UNKNOWN |
| core/observability | test_llm_meter/export | 跨会话聚合（属 CP，不做） | 日志字段稳定、指标派生一致 | N/A |
| agent/tools | test_tools(最厚)/stages(7)/spill/todo/goal/subagent(4) | 生产 stage handler 断言（A5） | 流水线顺序、并发 fail-closed、pre 在 policy 前 | 真工具副作用部分 VERIFIED |
| agent/runtime | agent_loop(16)/inbound(7)/context_budget(15)/compaction(11)/drift(10)/agents_md(10)/stages/turn_budget | pause/resume（A2）、完成判定（A8-3）、超时（A6-3/4） | system 每会话一次、取消落半截、rebind 不污染、溢出只降级一次 | 单进程 VERIFIED；多进程 UNKNOWN |
| agent/memory | test_extensions(22) | update/forget（A4） | write/search、SourceBlock 进 system | 跨会话 JSONL VERIFIED |
| agent/extensions | test_extensions(22)/skill_install/mcp_wiring | 真实 MCP server 工具集、真实 HTTP 鉴权 | 技能加载失败不致命、filter_tools 只取交集、MCP 图片落盘 | echo server VERIFIED；生产 MCP UNKNOWN |
| app/worlds/home | mock_world(12)/home_ha(12)/home_mqtt(9) | HA fixture 回放（A7-1/2） | publish≠成功判 MISMATCH、world 隔离 | 真 HA/MQTT live 默认 skip（UNKNOWN） |
| app/worlds/mobile | caps(93)/verify(69)/adb(83 多 mock)/wiring(15) + 输入/视觉/敏感/归因 | 真机闭环、Mobile Runtime 进程测试 | 敏感拒绝不触设备、三轴判定、Fake 契约一致 | **真机 UNKNOWN**（live 未跑） |
| app/worlds/web/music/news | web 三件套/music(31)/news(38) | 真网/真源 fixture 回放（A7-3） | 无 provider 不注册工具、私网拦截、聚类口径 | 真网/真源 UNKNOWN |
| app/worlds/computer | 无 world 测试（空壳） | 契约测试、Fake 一致性、E2E | World 隔离 | 由 builtin 工具 VERIFIED；world 级 MISSING |
| app/product | product/api_ui/desktop(12)/profiles/export/docs_layout/arch_diagram | 桌面端完整 E2E、/events、/pause、/resume | 审批端到端、密钥掩码、世界开关不碰连接 | 桌面端会话 UNKNOWN |
| app/visual | test_visual | 前端 WidgetView 渲染安全 | 危险 markup 被拒、转义 | 前端渲染 UNKNOWN |

---

## 3. 验收用例编号 → 覆盖矩阵（A1–A8）

| 编号 | 主题 | 测试类型 | 对应任务 | 当前状态 |
|---|---|---|---|---|
| A1-1~6 | 外部事件落盘 | Unit+Integration+Contract | P5-01 | 未实施（模板已写） |
| A2-1~6 | 暂停/原地恢复 | Integration+Contract | P5-02 | 未实施 |
| A3-1~6 | 跨 World 编排 | Integration+Fake | P4-01/02 | 未实施 |
| A4-1~4 | 记忆更新/遗忘 | Unit+Integration | P1-04 | 未实施 |
| A5-1~5 | 生产 stage handler | Contract+Integration | P1-05 | 未实施 |
| A6-1~5 | token 估算与超时 | Unit+Integration | P1-02/03 | 未实施 |
| A7-1~5 | 真实设备契约回放 | Contract+Fake（fixture） | P3-01 | 未实施 |
| A8-1~5 | 并发隔离与接管 | Integration | P5-03 + P1-01 | 未实施 |

---

## 4. 关键回归清单（每次改动必跑）

| 编号 | 测试 | 保护的不变量 |
|---|---|---|
| R1 | `test_layering.py`（全量） | 依赖单向、World 隔离、顶层只三个包 |
| R2 | `test_docs_layout.py` + `test_arch_diagram.py` | 文档与源码一致 |
| R3 | `test_compaction.py::assert_no_silent_loss` | 模型视野消失的每个 seq 有事件解释 |
| R4 | `test_session.py:94/111/134/178` | seq 连续、撕裂尾部、中间损坏拒绝 |
| R5 | `test_agent_loop.py:171/301/384` | system 入院、取消落半截、多轮重启 |
| R6 | `test_stages.py` | 流水线顺序、pre 在 policy 前、post 崩溃不报失败 |
| R7 | `test_policy.py` + `test_approval_memory.py` | fail-closed、授权记忆按 turn 清 |
| R8 | `test_mobile_sensitive.py`(16) + `test_mobile_verify.py`(69) | 敏感拒绝不触设备、验证三轴 |
| R9 | `test_tools.py:112/236/312` | 路径监狱、shell 超时转后台、取消 |
| R10 | `test_inbound.py` | 一次性令牌不污染下一轮、rebind 守卫 |

---

## 5. 通用门槛（每个阶段）

| 检查 | 命令 | 通过条件 |
|---|---|---|
| 静态检查 | `python scripts/check.py` | ruff + mypy + pytest 全绿 |
| 分层守门 | `tests/test_layering.py` | 无反向 import，**不新增白名单** |
| 事实不变量 | R3 类断言 | 无静默丢失 |
| 无回归 | 全量 pytest | 用例数只增不减，**历史断言不放宽** |
| 真实设备 | 本轮不执行 | live 测试仍默认跳过 |

---

## 6. 禁止事项

1. 禁止将 Mock/Fake 通过当作 Real Provider / Real Device 通过。
2. 禁止为让新代码通过而降低既有测试断言。
3. 禁止为了验收连真实设备（本任务书禁止修改设备）。
4. 禁止 live 测试在无 token / 无设备时假通过。
5. 禁止用"应该有测试"充数——VERIFIED 必须能定位到具体测试函数。
