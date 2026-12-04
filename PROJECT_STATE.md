# Project State

> 这是项目的**断点续传文件**。每次工作开始先读它，每次工作结束更新它。
> 如果这里和代码不一致，以代码为准，然后立刻修这里。

---

## 当前坐标

| 项 | 值 |
|---|---|
| 阶段 | **Phase 0–18 + P10 压缩 + P19 子代理 + World Phase 1（Action 契约 + MQTT 闭环 + ESP32 设备）完成** |
| 里程碑 | M0 ✅ ｜ M1 ✅ ｜ M2 ✅ ｜ M3 ✅ ｜ M4 ✅ ｜ M5 ✅（HTTP API + Web UI） |
| 版本 | `0.1.0.dev1` |
| 源码 | 74 个 Python 模块 / 约 10.6k 行；前端 16 个 tsx/ts 文件 / 约 2.2k 行；设备侧 `iot/` 约 400 行（C++ + Python） |
| 测试 | **256 例**：默认跑 255（含 16 例需本地 mosquitto，缺 broker 时跳过），1 例真实网关冒烟需 `-m live` |
| 静态检查 | `ruff check` 0 ｜ `mypy --strict` 0 ｜ `tsc -b` 0（oxlint 3 warning） |
| 阻塞项 | 无 |
| 下一步 | Wokwi 实跑（需 PlatformIO + Wokwi 扩展 + IoT Gateway）；之后才是 Phase 2 |

---

## 本次做了什么（2026-12-03，第三轮：Phase 4–16）

| Phase | 交付 | 关键机制 |
|---|---|---|
| 4 Agent Loop | `runtime/{inbox,prompt,context,agent,events}.py` | 双队列 steering、多 step、7 元 turn end、取消落半截消息、步数预算 BLOCKED |
| 5 Tool Runtime | `tools/{types,registry,executor}.py` | args_model 校验、权限判定唯一入口、超时/取消/异常归一化、并行 fail-closed |
| 6 Prompt/Context | `PromptBuilder` + `ContextBuilder` | 分节确定性 prompt；按消息组裁剪，不拆 assistant↔tool |
| 7 流式 + CLI | `product/cli.py` | chat/run/sessions/show/export/tools/skills；真实网关多 step 验证 |
| 8 Permission | `policy/permission.py` + 审批事件 | 4 档 mode、glob 规则末条优先、无 approver 即拒绝 |
| 9 Execution | `execution/{base,local}.py` + 7 内置工具 | 路径监狱、进程组终止、输出截断 |
| 11 Memory | `memory/store.py` | JSONL 笔记、关键词打分、注入上限 |
| 12 Skill | `extensions/skill.py` | SKILL.md 解析、关键词/`/name` 激活、单技能互斥 |
| 13 MCP | `extensions/mcp.py` | stdio JSON-RPC、id 配对、stderr drain、tools/list+call |
| 14 Jobs | `runtime/jobs.py` | submit/cancel/wait、协作式取消 |
| 15 Observability | `observability/*` | JSON 日志、从事件流派生指标 |
| 16 Product | `product/{config,runtime,api}.py` | 装配、HTTP API（SSE + 带外审批）、会话 CRUD |
| 17 Web UI | `frontend/` + `product/{export,summary}.py` | 流式消息流、工具卡、审批弹窗、文件面板、双主题；SSE 帧补 `type` 标签 |
| 18 计划 | `tools/builtin/todo.py` + `kernel/todo.py` + `todo/update` | 全量快照事件、READ 级、loop 落盘、计划条（进度 + 当前项） |
| P10 压缩 | `runtime/compact.py` + `session/surface.py` | 摘要取代区间、代替者落在起点、失败即放弃、收益不足冷却、`agent/compacted` 注记 |
| P19 子代理 | `tools/builtin/task.py` + `Runtime._make_spawner` | 独立子会话（`parent_session`）、服务注入代替深度计数、审批转发到父会话、取消前收尾 |
| World P0 | `tools/spill.py` + 工具契约 | 输出落盘、`output_model`/`world`/`always_confirm`/`spillable`、turn 内审批记忆 |
| World P1a | `worlds/home/{model,caps,mock}.py` + `ActionStatus` | 实体寻址、`target_type`、`ActionResult` 五态 + `observed`、期望校验发现 mismatch、action 落盘 |
| ESP32 设备 | `iot/wokwi/esp32_light/` + `iot/python/esp32_light.py` | Wokwi 固件（GPIO2 PWM）、同契约 Python 等价设备、`tests/test_esp32_light.py` 钉住载荷形状 |
| World P1b | `worlds/home/mqtt.py` + `scripts/virtual_home.py` | paho 后台线程 + 线程安全缓存、retained state、publish≠成功、timeout 与 mismatch 分离、caps 零改动 |
| Profile 实验 | `product/profiles.py` + `Runtime.build_agent` | glob 裁工具、prompt 片段、子代理继承父限制、Core 与 session 零改动 |

**真实网关验证**（不是 mock）：
`ua run "创建 .ua/e2e_probe.txt 并用 cat 确认" -y` → 3 step、2 次工具、文件真的写出来了；
随后 `ua run "我刚才让你创建的文件叫什么" -s <id>` 正确续上了上下文。

---

## 环境事实（复现用）

```
Python   3.13.14   .venv/Scripts/python.exe（最低 >=3.12，见 D-005）
安装     .venv/Scripts/python.exe -m pip install -e ".[dev,api]"
测试     .venv/Scripts/python.exe -m pytest --basetemp=.ua/pyrun   # 233 例（+1 live，需 mosquitto 的 10 例会跳过）
前端     cd frontend && npm run build                    # 产出 dist/，由 FastAPI 托管
真实模型 .venv/Scripts/python.exe -m pytest -m live      # 需 .env
静态     .venv/Scripts/python.exe -m ruff check src tests
         .venv/Scripts/python.exe -m mypy src/universal_agent
运行     .venv/Scripts/python.exe -m universal_agent chat
```

`.env`（gitignore）：`UA_LLM_BASE_URL` / `UA_LLM_API_KEY` / `UA_LLM_MODEL` / `UA_LLM_PROVIDER`
/ `UA_LLM_SESSION_HEADER` / `UA_LLM_USAGE_SCHEMA` / `UA_LLM_MAX_TOKENS` / `UA_LLM_TIMEOUT`；
产品侧：`UA_DATA_DIR` / `UA_SKILLS_DIR` / `UA_MEMORY_FILE` / `UA_CONNECTORS_FILE`
/ `UA_PERMISSION` / `UA_MAX_STEPS` / `UA_MAX_PROMPT_CHARS` / `UA_APPROVAL_TIMEOUT` / `UA_LOG_LEVEL`。

该网关是 OpenAI-compatible，**缺 `session_id` 黏性头会 400**，适配器已支持。

---

## 代码现状

```
src/universal_agent/
├── kernel/        errors · ids · clock · cancel · events · container
├── llm/           types · fold · adapter · openai_compat · registry · retry · meter
├── session/       events · store · log · surface · repair · projection
├── policy/        permission（mode + rules + approval 协议）
├── execution/     base · local（路径监狱 / 进程组 / 截断）
├── tools/         types · registry · executor · builtin/{files,shell}
├── extensions/    skill · mcp · connector
├── memory/        store（JSONL 笔记 + 检索）
├── observability/ logging · metrics
├── runtime/       inbox · prompt · context · agent · events · jobs
└── product/       config · runtime（装配） · cli · api · export · summary

frontend/          React 19 + Vite + TS
├── src/lib/       api（fetch + SSE 解析） · types（后端契约镜像） · chat（事件折叠） · summary
└── src/components Sidebar · Message · ToolCard · Composer · ApprovalDialog · Panel · Markdown
```

**还没写**：`world/`（World Adapter）、subagent、fork、摘要压缩、SQLite 索引。
全部记录在 `TODO.md`，不是遗漏。

---

## 下一步（按价值排序）

1. **World Phase 1（Home/MQTT）**：本地 mosquitto + 虚拟设备，把"状态持有者"从内存闭包换成
   真实连接，验证连接生命周期、状态缓存、策略作用域三件事。
2. **按 `output_model` 渲染工具卡**：现在只建立契约，前端仍按工具名分支；观察类结果应能
   渲染成状态表/截图，而不是一段文本。
3. **P21 生产加固**：容器化执行后端（当前 `LocalExecution` **不是安全边界**，T-01）、
   鉴权与配额（T-14）、`uvicorn` 部署示例。

---

## 已知噪声（不阻塞，别浪费时间查）

- Windows 上跑含"强杀子进程"的用例，pytest 收尾会打 1–2 条
  `PytestUnraisableExceptionWarning: ... closed pipe`。来源是 CPython Proactor 在进程被
  `taskkill` 后回收管道，不是测试泄漏；退出码仍为 0。见 T-31。
