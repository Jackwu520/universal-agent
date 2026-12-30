# UniversalAgent

一个用 Python 构建的**个人智能体运行时**：能对话、能记住长期上下文、能自己拆步骤调用工具、能在授权范围内持续把事做完，并在付款、转账、删除这类不可逆操作前停下来找你审批。

电脑、手机、平板、ESP32-S3、智能家居是**同一个 Agent 的入口与执行终端**，而不是互相独立的机器人。

---

## 核心能力

- **对话与多入口**：CLI、HTTP API（SSE 流式）、桌面窗口（React Web UI，亮/暗双主题）；支持会话恢复、目标/计划条、审批弹窗、文件抽屉。
- **工具与扩展**：内置工具（文件、终端、网页等）、Skill 技能、声明式 HTTP Connector、MCP（stdio）接入。
- **外部世界**：手机（ADB）、智能家居（MQTT / mock）、电脑、网页、资讯、音乐等；每个世界都能单独关闭或替换为 mock。
- **安全与审批**：`ask / allow / readonly / deny` 四档权限、glob 规则、审批协议与审计；破坏性操作即使在自动模式下也会强制确认。
- **会话与记忆**：JSONL 会话日志（日志即事实）、长期记忆、上下文装配与压缩、经验沉淀。
- **任务与主动**：任务、调度、心跳、通知、主动建议；子智能体（只读并行）。
- **语音交互（可选）**：基于本地 `sherpa-onnx` 的流式识别（ASR）与合成（TTS），浏览器按键讲话、回答自动播报；不启用时零依赖。
- **桌面端**：Python 后端常驻 + Edge `--app` 窗口，开箱即用。

## 架构

`src/universal_agent/` 下按职责划分为一组**扁平功能域**，依赖方向单向（只允许指向更低层），由 `tests/architecture/test_layering.py` 与 `test_repo_layout.py` 机器强制：

| 层 | 功能域 | 职责 |
|---|---|---|
| 0 | `kernel` | 全系统汇点：不变式、错误、ID、时钟、事件总线、Goal/Todo 契约 |
| 1–2 | `model` · `security` | 模型接入与路由 / 权限档位、审批、敏感特性 |
| 3–4 | `tool` · `config` · `observability` | 工具运行时与配置 / 执行、日志、指标 |
| 5–8 | `memory` · `session` · `experience` · `context` | 长期记忆 / 会话事实 / 经验 / 上下文装配 |
| 9–10 | `agent` · `skill` · `attachment` · `orchestration` · `agenthub` · `task` · `subagent` | 主循环、技能、附件、多智能体编排、外部编码 CLI 接入与群聊、任务、子智能体 |
| 11–12 | `scheduler` · `event` · `heartbeat` · `notification` | 调度、事件、心跳、通知 |
| 13 | `proactive` · `world` · `integration` | 主动体系、外部世界、外部接入 |
| 14 | `mcp` · `voice` | MCP 协议接入、本地语音引擎 |
| 15–16 | `interfaces` · `bootstrap` | CLI / HTTP API / 桌面入口 / 组合根与 Runtime 装配 |

仓库根部的其余目录：

```
applications/   可直接运行的入口（personal / local / headless）
bundles/        组合包：一份 YAML 声明要装哪些世界、工具与技能
profiles/       运行方案：一组 UA_* 环境变量预设
config/         配置参考模板（default.yaml）与 MCP 示例
data/           运行时默认数据目录（记忆 / 会话 / 存储）
frontend/       前端 SPA（React 19 + TypeScript + Vite）
tests/          unit / integration / plugins / architecture 四个桶
```

## 快速开始

### 环境要求

- Python **3.12+**
- Node.js **20+**（仅构建/开发前端时需要；桌面端直接加载已构建的 `frontend/dist`）
- 一个 OpenAI 兼容的模型网关（云端服务或本地 Ollama/vLLM 均可）

### 安装

```bash
git clone https://github.com/Jackwu520/universal-agent.git
cd universal-agent

python -m venv .venv
# Windows: .venv\Scripts\activate      macOS / Linux: source .venv/bin/activate

pip install -e ".[dev,api,desktop,image,mqtt,documents]"
```

可选依赖组：`api`（FastAPI/uvicorn）、`desktop`（pywebview 窗口）、`image`（截图压缩）、`mqtt`（家居世界）、`web`（正文提取精度）、`documents`（PDF/Word/Excel 附件抽取）、`dev`（pytest / ruff / mypy）。

### 模型配置

在项目根目录 `.env`（或环境变量）中设置（缺少任一项会直接报 `ConfigError`，不会静默用默认值）：

```bash
UA_LLM_BASE_URL=https://your-gateway.example.com/v1
UA_LLM_API_KEY=sk-...
UA_LLM_MODEL=your-model-name

# 可选
UA_LLM_PROVIDER=openai_compat          # 默认
UA_LLM_CONTEXT_WINDOW=0                # 模型真实上下文窗口；0 = 不夹取
UA_PERMISSION=ask                      # ask | allow | readonly | deny
```

全部可配置项见 [`config/default.yaml`](config/default.yaml)；运行方案见 [`profiles/`](profiles)。

### 启动

```bash
# 桌面端（Windows 可直接双击 start.bat；Git Bash / macOS / Linux 用 ./start.sh）
python -m universal_agent.interfaces.desktop.desktop

# 独立后端 HTTP 服务
python -m universal_agent.interfaces.api.server --port 8000

# 命令行
ua --help
ua chat                      # 交互式会话
ua run "把当前目录的笔记整理成周报"   # 一次性任务
ua tools                     # 列出已注册工具

# 无头一次性任务（默认只读 profile）
python applications/headless/main.py "总结 data/README.md"
```

`start.bat` / `start.sh` 还提供 `web`（前后端热更新联调）、`api`、`chat`、`headless`、`build`、`status`、`stop` 等模式，`help` 可查看全部用法。

### 前端

```bash
cd frontend
npm install
npm run dev      # Vite 开发服务器，代理到本地后端
npm run build    # 产出 frontend/dist，桌面端直接加载
npm test         # vitest 单元测试
```

### 语音（可选）

语音默认关闭。准备 `sherpa-onnx` 及语音模型目录后设置：

```bash
UA_VOICE_ENABLED=1
UA_VOICE_MODEL_DIR=/path/to/voice/models
```

模型路径约定与参数见 `src/universal_agent/config/settings.py` 中的 `voice_*` 字段及 `.env` 注释。

## 测试与质量门

```bash
python -m ruff check .
python -m ruff format --check .
python -m mypy
python -m pytest -q -m "not live"     # 默认不跑真实模型用例
python -m pytest -m live              # 需要真实网关凭据，按需手动跑
```

真实模型用例（`live` 标记）默认被 `pyproject.toml` 的 `addopts` 排除，避免外网抖动造成假红；架构与布局守门在 `tests/architecture/`。前端测试为 `cd frontend && npm test`。

## 文档与约定

- [`AGENTS.md`](AGENTS.md)：仓库强制约定（代码地图、架构红线、修改纪律、测试门、交付口径）。
- [`config/default.yaml`](config/default.yaml)：全部 `UA_*` 配置项模板。
- 更详细的设计/交接/阶段报告属于维护者私有笔记，不随本仓库分发。

## 许可证

[MIT](LICENSE)
