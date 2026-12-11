# PROJECT_INVENTORY — 项目文件与目录清单

> 审计范围：`E:\industry-agent` 全仓，采集时间 2026-12-11 18:1x
> 采集方式：`.ua/audit/scan.py`（AST 全量解析，只读）+ `.ua/audit/reach.py`（可达性 BFS）
> **本文件只陈述"有什么、多大、在哪"，不做判断。** 判断见 `FUNCTION_AUDIT.md` / `DEPENDENCY_AUDIT.md`。

---

## 0. 总量

| 指标 | 数值 |
|---|---|
| `src/universal_agent/` 下 `.py` 文件 | **200** |
| 代码行数（含空行、docstring） | **29,245** |
| 顶层类 | **326** |
| 顶层函数 | **400** |
| 非 `.py` 资源（`src/` 内） | 1 个（`mobile/services/sensitive_features.json`） |
| 测试文件 | **68**（5 桶） |
| 实际用例 | **1,046** |
| 仓库根运行区 | 5 个（applications / bundles / profiles / config / data） |
| 文档桶 | 6 个 |
| 脚本 | 12 个 |

---

## 1. `src/universal_agent/` 的 15 个坐标 + 3 个分区根 + 自身根

坐标 = 依赖矩阵的实际单位（`tests/architecture/test_layering.py::RANK` 的键）。
`security` 与 `interfaces` 是**扁平分区**：子包不单独排序，整区一个坐标。

| 坐标 | 文件 | 行数 | 类 | 顶层函数 | 备注 |
|---|---:|---:|---:|---:|---|
| `agent/kernel` | 12 | 774 | 21 | 8 | 最底层，`types/ contracts/ events/ exceptions/` |
| `agent/intelligence` | 19 | 1,556 | 40 | 25 | `contracts/ providers/ routing/ prompting/ reasoning/ planning/` |
| `agent/context` | 24 | 2,782 | 43 | 55 | `session/ builder/ memory/ knowledge/ retrieval/ user_context/ contracts/` |
| `agent/runtime` | 13 | 1,571 | 24 | 6 | `agent_loop/ agent/ task/ state/ execution/ planning/ orchestration/` |
| `extensions/capabilities` | 23 | 3,081 | 45 | 44 | `contracts/ tools/{definitions,registry,executor} skills/ workflows/` |
| `extensions/worlds` | 45 | **13,352** | 97 | 171 | 六个世界，占全仓 46% |
| `extensions/integrations` | 7 | 849 | 12 | 11 | `mcp/ external_apis/ device_protocols/ contracts/` |
| `security`（扁平） | 9 | 193 | 9 | 0 | 只有 `policy/` 有实现 |
| `platform/configuration` | 2 | 473 | 1 | 12 | 单文件 `config.py` + `__init__` |
| `platform/infrastructure` | 16 | 1,060 | 14 | 12 | `execution/ logging/ observability/ storage/ database/ messaging/ scheduler/` |
| `platform/services` | 5 | 169 | 4 | 1 | `registry/ resolver/ context/` |
| `platform/events` | 1 | 8 | 0 | 0 | 只有 `__init__.py` |
| `platform/plugins` | 7 | 7 | 0 | 0 | 7 个 `__init__.py`，各 1 行 |
| `platform/bootstrap` | 2 | 1,294 | 3 | 8 | `application.py`（`Runtime.create`）+ `__init__` |
| `interfaces`（扁平） | 10 | 2,041 | 13 | 47 | `api/ cli/ desktop/ voice/ device_gateway/ notifications/` |
| 分区根 `agent/__init__.py` | 1 | 1 | 0 | 0 | 仅 docstring |
| 分区根 `extensions/__init__.py` | 1 | 1 | 0 | 0 | 仅 docstring |
| 分区根 `platform/__init__.py` | 1 | 1 | 0 | 0 | 仅 docstring |
| `src-root`（`__init__` + `__main__`） | 2 | 32 | 0 | 0 | 包入口 |
| **合计** | **200** | **29,245** | **326** | **400** | |

### 世界内部规模（`extensions/worlds/`）

| 世界 | 行数 | 声明的 `ToolDefinition` | 子包 |
|---|---:|---:|---|
| `mobile` | 9,081 | 20 | `resources/ services/ providers/` |
| `home` | 1,453 | 7 | 单层模块（`caps` `mock` `mqtt` `ha` `model`） |
| `news` | 1,099 | 1 | `providers/` |
| `music` | 1,033 | 3 | `providers/` |
| `web` | 638 | 2 | `providers/` |
| `computer` | 9 | 0 | 无（只有 `__init__.py` 说明"等第一个真实后端"） |
| `contracts/` | — | 0 | 只有 `__init__.py`（World 统一契约预留位） |

全仓 `ToolDefinition(` 出现 **54** 处（含 CLI 文档字符串中的示例则不计，此处按 AST 之外的文本计数，见 `FUNCTION_AUDIT.md` 的口径说明）。

---

## 2. 仓库根的 5 个运行区

| 区 | 文件 | 内容 |
|---|---:|---|
| `applications/` | 4 | `runtime_profile.py`（真解析器：`parse_profile` / `apply_profile`）+ `personal/main.py` `headless/main.py` `local/main.py` |
| `bundles/` | 6 | `README.md` + 5 份 `bundle.yaml`（base / personal_assistant / mobile_control / smart_home / voice_interaction） |
| `profiles/` | 3 | `personal.yaml` `headless.yaml` `local.yaml`（扁平 `UA_*: value`） |
| `config/` | 2 | `default.yaml`（`UA_*` 参考模板，不参与加载）`logging.yaml`（字段契约说明，不参与加载） |
| `data/` | 4 | `README.md` + `memory/` `sessions/` `storage/`（各 1 个 `.gitkeep`） |

---

## 3. `tests/` 的 5 桶

| 桶 | 测试文件 | 用例（junit 实测） | 说明 |
|---|---:|---:|---|
| `unit` | 35 | 623 | 纯函数 / 单类，无 IO |
| `integration` | 13 | 162 | 多模块协作，进程内 |
| `plugins` | 5 | 64 | 扩展点：MCP / Skill / World 装配 |
| `e2e` | 11 | 152 | 子进程 / 真 CLI / 真 adb 替身 |
| `architecture` | 4 | 45 | 元测试：分层、地图、架构图、仓库布局 |
| **合计** | **68** | **1,046** | 另有 `conftest.py` `README.md` `fakes/` `fixtures/` |

> `tests/` 根下没有 `test_*.py`（由 `test_repo_layout.py::test_tests_are_all_in_a_bucket` 守着）。
> `tests/conftest.py` 把 `tests/` 挂进 `sys.path`，各桶才能 `from fakes.fake_llm import ...`。

---

## 4. `docs/` 的 6 桶

| 桶 | 文件 | 内容 |
|---|---:|---|
| `architecture/` | 8 + `research/` 15 | `MAP.md`（339 行逐文件索引）`ARCHITECTURE.html` `AGENT_CAPABILITY_MAP.md` `ENGINE_GAP.md` `design.md` `原则.txt` 3 份 HTML 图；`research/` 是 DSH 逆向 14 篇 + 1 份特性图 |
| `contracts/` | 7 | 类目录（含 `02_` 长版 50KB、`03_` 函数目录 127KB）、依赖图、执行流、按类归集 |
| `development/` | 3 | `CODE_AUDIT_2026-12-07.md` `ROADMAP.md` `LEARNING_ROADMAP.md` |
| `guides/` | 10 | `screenshots/*.png` |
| `operations/` | 5 + 本目录 | `agent_readiness/`（就绪度报告、能力矩阵、差距、验收计划） |
| `plugins/` | 1 | 新增 world / 工具 / MCP / bundle 的落点 |
| 根 | 1 | `README.md`（六桶导览 + 三条硬规矩） |

---

## 5. `scripts/`（12 个）

| 脚本 | 用途 | 是否被门禁使用 |
|---|---|---|
| `check.py` | 一条命令跑 ruff → mypy → pytest | 是（人跑） |
| `gen_arch.py` | 刷 `ARCHITECTURE.html` 的规模数字，`--check` 只报告 | 是（`test_arch_diagram` 的配套） |
| `serve_api.py` | 起 HTTP API（只允许 127.0.0.1） | 否 |
| `run_desktop.py` | 调 `interfaces.desktop.main()` | 否 |
| `build_desktop.py` | 打包桌面端 | 否 |
| `pack_source.py` | 打源码包 | 否 |
| `virtual_home.py` | 假家居设备 | 否 |
| `xiaozhi_bridge.py` | 小智语音网关桥 | 否 |
| `mobile_probe.py` | 真机探测 | 否（需设备） |
| `mobile_m1_accept.py` | M1 验收 | 否（需设备） |
| `mobile_swipe_accept.py` | 滑动验收 | 否（需设备） |
| `mobile_swipe_agent_e2e.py` | 滑动端到端 | 否（需设备） |

4 个 `mobile_*` 脚本需要真实 adb 设备，**无法在 CI 里执行**（这不是失败，是设计）。

---

## 6. 占位包：42 个只有 `__init__.py` 的包

判据：递归看该目录下所有 `.py`，若全部是 `__init__.py`，则为占位。

```
agent/context/{contracts, knowledge, memory/strategies, retrieval, user_context}
agent/intelligence/{planning, reasoning, providers/deepseek, providers/ollama, providers/openai, providers/qwen}
agent/kernel/contracts
agent/runtime/{execution, orchestration, planning}
extensions/capabilities/workflows
extensions/integrations/{contracts, device_protocols}
extensions/worlds/{computer, contracts}
interfaces/{device_gateway, notifications, voice}
platform/events
platform/infrastructure/{database, messaging, scheduler, storage}
platform/plugins{/discovery,/lifecycle,/loader,/manifest,/registry,/resolver}
platform/services/{context, resolver}
security/{approval, audit, authorization, contracts, identity, sandbox}
```

这 42 个包合计 **约 60 行**（每包一段 docstring）。它们**不是空目录**——每个都有一句"这里将来放什么"的说明，但没有任何实现。

---

## 7. 非源码区（仓库根其余目录）

| 目录 | 体积 | 性质 |
|---|---:|---|
| `frontend/` | 127 MB | React 19 + Vite 前端（含 `node_modules`） |
| `voice-gateway/` | 230 MB | 语音网关，独立服务 |
| `esp-learn/` | 161 MB | 嵌入式学习材料 |
| `dist/` `build/` | 86 / 37 MB | 打包产物 |
| `runs/` | 74 MB | 历史运行日志 |
| `iot/` | 47 MB | IoT 相关 |
| `deepseek-harness-master/` | (见下) | DSH 参考实现（TypeScript），`docs/architecture/research/` 的来源 |
| `home-generative-agent-main/` `mqtt-master/` `phoneMcp-main/` `xiaozhi-esp32-server-main/` | — | 第三方参考仓库（vendored） |
| `_archive/` `_reference/` `development_plan/` `tools/` | 28K / 3.9M / 304K / 空 | 归档、参考、计划、空目录 |

**这些都不是本项目的运行代码。** 它们的体量（>700 MB）远大于源码（29K 行），`CODE_AUDIT_2026-12-07.md` 里已经把它们逐项判过一轮（`docs/development/`）。

---

## 8. 重要配置文件

| 文件 | 作用 |
|---|---|
| `pyproject.toml` | 依赖、`ua` 入口点（`interfaces.cli.cli:main`）、pytest/ruff/mypy 配置 |
| `UniversalAgent.spec` | PyInstaller 打包描述 |
| `start.bat` | Windows 启动脚本 |
| `config/default.yaml` | 全部 `UA_*` 旋钮的参考模板（**明说不参与加载**） |
| `config/logging.yaml` | 日志字段契约（`session_id` / `turn` / `step` / `tool` / `job_id`），**不参与加载** |
| `profiles/*.yaml` | 三套运行方案，由 `applications/runtime_profile.py` 真解析 |
| `bundles/*/bundle.yaml` | 组合包声明（**当前没有任何代码读它**） |
| `tests/README.md` | 5 桶分工与"可复现"判据 |

`config.py` 里出现的 `UA_*` 键：**54 个**。与 `config/default.yaml`、`profiles/*.yaml`、`bundles/*/bundle.yaml` 中的键由 `test_repo_layout.py` 逐项对账。

---

## 9. 清单之外：本次审计新增的文件

本阶段纪律是"只读"，因此**没有修改、删除、移动任何既有文件**。新增的只有：

```
.ua/audit/scan.py            采集脚本
.ua/audit/reach.py           可达性脚本
.ua/audit/data.json          采集结果（机器可读）
.ua/audit/reach.json         可达性结果
docs/operations/phase0_audit/*.md   本套 7 份报告
```
