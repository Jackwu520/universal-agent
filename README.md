# Universal Agent

一个用 Python 从零构建的通用智能体运行时：**日志即事实、驱动是状态机、能力皆接缝**。

不是 ReAct 循环的演示，而是可长期运行、可扩展、可部署的 Agent Runtime。

> 架构思想参考 DeepSeek Harness（TypeScript / Cordis），实现为等价的 Python 运行时——
> 保留机制，不做逐行翻译。详见 [`ARCHITECTURE.md`](ARCHITECTURE.md)。

---

## 现在处于什么阶段

**Phase 0–18 完成**：能对话、能调工具、能审批、能恢复、能接 Skill / MCP / Connector，
有 CLI、HTTP API 和 **Web UI**（React，浅/深双主题）。已用**真实网关**跑通多步工具任务、
会话续聊、以及网页端的流式对话与审批。

未完成的部分（subagent/fork、摘要压缩、容器沙箱）与"为什么没做 / 现在用什么顶着"一起记在
[`DECISIONS.md`](DECISIONS.md)；当前进度以本节为准。

```
src/universal_agent/
├── core/                 第一层：没有"智能体"这个概念，每个包都能单独活
│   ├── kernel/           错误族 · 取消令牌 · 事件总线 · 服务容器 · 时钟 · 标识
│   ├── llm/              7 种流 chunk · 折叠器 · OpenAI 兼容 SSE · 注册表 · 重试 · 记账
│   ├── policy/           4 档权限 · glob 规则 · 审批协议
│   ├── session/          事件信封 · JSONL 存储 · surface 折叠 · 崩溃修复 · 投影
│   ├── execution/        路径监狱 · 进程组终止 · 输出截断
│   └── observability/    JSON 日志 · 从事件流派生指标
├── agent/                第二层：智能体本体，不知道自己在哪个产品里跑
│   ├── tools/            定义 · 注册表 · 执行器（权限/超时/取消/归因）· 内置 7 个
│   ├── memory/           JSONL 长期笔记 · 关键词检索 · 注入上限
│   ├── extensions/       Skill · MCP(stdio) · Connector(声明式 HTTP)
│   └── runtime/          inbox · prompt · context · agent loop · jobs
└── app/                  第三层：装配与外部世界，只有这里知道"这是个产品"
    ├── worlds/           六类被操作的外部系统（mobile/home/computer/web/news/music）
    ├── visual/           结构化数据 → 合规 SVG 图表
    └── product/          配置 · 装配 · CLI · HTTP API(SSE) · 桌面窗口 · 导出
frontend/                 React 19 + Vite · 会话列表 · 流式消息流 · 工具卡 · 审批弹窗
```

**上面的顺序就是依赖顺序**（上依赖下，反向由 `tests/test_layering.py` 拦）。

想先看全貌：[**`docs/ARCHITECTURE.html`**](docs/ARCHITECTURE.html)（功能架构图 —— 每个模块能做什么、
一次请求怎么走、手上到底有多少工具）。逐文件职责查 [`docs/MAP.md`](docs/MAP.md)，
为什么这么分层查 [`ARCHITECTURE.md`](ARCHITECTURE.md) §4。

## 快速开始

```bash
python -m venv .venv
.venv/Scripts/python -m pip install -e ".[dev,api]"

# 凭据放仓库根 .env（已 gitignore）
# UA_LLM_BASE_URL / UA_LLM_API_KEY / UA_LLM_MODEL [/ UA_LLM_SESSION_HEADER ...]
```

然后：

```bash
.venv/Scripts/python -m universal_agent chat                  # 交互式，边跑边看 token
.venv/Scripts/python -m universal_agent run "跑一遍测试，失败的修掉" -y
.venv/Scripts/python -m universal_agent sessions              # 历史会话
.venv/Scripts/python -m universal_agent show <session_id>     # 回放 + 指标
.venv/Scripts/python -m universal_agent export <id> -o s.md   # 导出
.venv/Scripts/python -m universal_agent tools                 # 工具清单
```

装好后也可以直接用 `ua`。权限四档：`--permission ask|allow|readonly|deny`（默认 `ask`，
需要确认的工具会在终端里问你；无人应答一律按拒绝处理）。

HTTP API：

```bash
.venv/Scripts/python -m uvicorn universal_agent.app.product.api:create_app --factory --port 8000
# POST /sessions · PATCH/DELETE /sessions/{id} · POST /sessions/{id}/stream (SSE)
# GET/POST /sessions/{id}/approvals · POST /sessions/{id}/cancel
# GET /tools · GET /skills · GET /workspace/tree · GET /workspace/file
```

### Web UI

前端是 React 19 + Vite，产物由同一个 FastAPI 进程托管（同源，不用第二个服务）。

```bash
cd frontend && npm install && npm run build     # 产出 frontend/dist
cd .. && .venv/Scripts/python -m uvicorn universal_agent.app.product.api:create_app --factory --port 8000
# 打开 http://127.0.0.1:8000
```

开发态用 `npm run dev`（5173），Vite 会把 `/sessions` `/tools` `/skills` `/workspace`
代理到 8000；后端换地址用 `UA_BACKEND=http://host:port` 覆盖。

界面能力：会话列表（新建/搜索/重命名/删除）、流式消息流、工具调用折叠卡（运行中/成功/失败）、
审批弹窗（拒绝/允许/本会话全部允许）、停止按钮、文件树与预览、工具与技能面板、用量统计条、
浅/深主题切换（`?theme=dark` 可强制，`?panel=1` 直接展开右侧面板）。

> 前端未构建时 API 照常工作，只是没有页面——不会因为缺一个 `dist/` 导致 CLI 也起不来。

![对话界面](docs/screenshots/chat-light.png)

<table>
<tr>
<td width="50%"><img src="docs/screenshots/approval.png" alt="审批弹窗"></td>
<td width="50%"><img src="docs/screenshots/chat-dark.png" alt="深色主题"></td>
</tr>
</table>

## 拆卸：把某个 World 整个摘掉

World 是**可选装配件**，不是全局单例。装配点只有 `Runtime.create()` 里那十几行 if，
每个 store 的生命周期都挂在 Runtime 上（`close()` 时一起关）。所以"摘掉"不是靠开关屏蔽，
是**根本不会被创建**：

| 配置 | 效果 |
|---|---|
| `UA_HOME_WORLD=off` | 不建 store、不注册 `home_*` 工具（实测工具数 18 → 11）、`/api/home/*` 返回 503 并说明原因、页面上的 🏠 入口不出现 |
| `UA_HOME_WORLD=mock` | 内存里的假设备（**默认值**）。用来跑测试，没有真实链路 |
| `UA_HOME_WORLD=mqtt` | 真实 MQTT 设备（本机 broker 或 esp-emu） |
| `UA_HOME_WORLD=ha` | Home Assistant |

注意两点：

1. **默认是 `mock` 而不是 `off`。** 要让 Agent 真正回归"通用智能体"（只有 shell / 文件 / 记忆
   这些工具），必须显式写 `UA_HOME_WORLD=off`。
2. 摘掉 world 之后，`/healthz`、`/sessions`、`/tools` 等接口照常工作——API 不会因为缺少
   某个 world 而不可用，Agent 会话能力完全不受影响。

## 手机世界（Android）

`UA_MOBILE_WORLD` 是同一个开关：`off`（默认）/ `adb`（真机）/ `fake`（内存假手机）。

| 工具 | 作用 |
|---|---|
| `mobile_device_info` | 型号、Android 版本、分辨率、连接方式、在线状态 |
| `mobile_observe` | 前台 App + 屏幕上的可见文本/可点控件（含坐标）；`UA_LLM_IMAGES=1` 时同时附一张压缩截图 |
| `mobile_screenshot` | 截一张图存到 `.ua/attachments/`，默认只回引用；`attach=true` 时同时把压缩图给模型看 |
| `mobile_tap(x, y)` | 点一处坐标；动作前后各抓一次屏幕来验证 |
| `mobile_press_key(back/home)` | 系统键；字段是枚举，不是 keycode |

写操作标 `WRITE`：只读档会被 Policy 拦下（实测 `TOOL_DENIED`）。
**"成功"由屏幕说了算**：命中可点控件且界面变化才算 `confirmed`；命中控件却没变化报
`MISMATCH/no_effect`（不要重发）；点空白处没变化是合法的 no-op；判不出来时报
`MISMATCH/insufficient` 并明说"无法确认效果"，不谎报成功（D-044）。

`UA_LLM_IMAGES=1`（默认关）让主模型**直接看截图**：每次观察同时拿到控件树和一张长边 1600 的
JPEG，动作判定没能确认时再附一张"动作后的屏幕"；坐标仍然只用节点编号或文字（D-045）。
需要装可选依赖：`pip install -e ".[image]"`。

```bash
# 真机：serial 必须显式给，不提供"自动选第一台"
export UA_MOBILE_WORLD=adb
export UA_MOBILE_SERIAL=R5CT30XXXXX      # 无线调试用 192.168.1.23:5555
export UA_MOBILE_ADB_PATH=E:/platform-tools/adb.exe

# 插上手机后不经过 Agent，直接自检三个只读能力
.venv/Scripts/python.exe scripts/mobile_probe.py

# 没有手机时用假设备验证链路（数据是样本，工具描述会自曝"模拟设备"）
export UA_MOBILE_WORLD=fake
```

三条约束写在代码里，不是口号：

1. **ADB 命令只在 `app/worlds/mobile/adb.py` 里构造**，全部是静态 argv + `create_subprocess_exec`，
   没有 shell；模型能影响的只有配置好的 serial，不能传命令字符串。
2. **设备不在列表里就是 `UNREACHABLE`**，不会自动换成列表里的另一台设备。
3. **退出码 0 不等于设备正常**：型号为空、截图不是 PNG、设备列表里状态是 `offline`/`unauthorized`，
   都按失败处理。

Platform-Tools 不进仓库（`.iot/` 已 gitignore，二进制几十 MB 且平台相关）。

## 已经能被验证的行为

| 能力 | 怎么证明 |
|---|---|
| 一次完整 turn | `test_agent_loop.py`：断言**事件序列**而非文本；取消落半截消息；steering 在 step 边界生效 |
| 工具往返 | `test_agent_loop.py`：tool/call + tool/start 先落盘再执行，第二个请求带上 tool 结果 |
| 权限与审批 | `test_tools.py` / `test_product.py`：readonly 拒绝写、无 approver 即拒绝、审批事件成对落盘 |
| 执行安全 | `test_policy.py` / `test_tools.py`：`../` 逃逸被拦、shell 超时被杀、输出截断 |
| 恢复 | `test_recovery.py` / `test_product.py`：torn tail 截断、重新打开会话后 surface 与指标一致 |
| Skill / MCP / Connector | `test_extensions.py` / `test_product.py`：真子进程 MCP server、MockTransport HTTP |
| 后台任务 | `test_runtime_extras.py`：成功/失败/协作式取消三态 |
| 流式折叠 | `test_llm_fold.py`：参数增量拼装、max_tokens 丢弃半截工具调用 |
| 真实网关 | `pytest -m live`：SSE 分帧 + 黏性 session header + usage 口径 |
| 分层不腐化 | `test_layering.py`：AST 扫反向 import，且对关键层单独守卫 |
| Web UI 契约 | `test_api_ui.py`：SSE 帧必须带类型标签、删除后列表不可见、越界路径 400 |

```bash
.venv/Scripts/python -m pytest              # 167 例，不碰网络
.venv/Scripts/python -m pytest -m live      # 真实模型冒烟（需 .env）
```

环境：**Python ≥ 3.12**（D-005：PEP 695 命名递归类型）。

## 设计底线

1. 不用一个 `while True: llm(...)` 冒充 Agent Runtime。
2. 不用 `messages: list` 冒充 Session。
3. 不允许工具内部自己判断"要不要问用户"——审批只在 `policy/` 一处。
4. 不允许 `pass` / `TODO` / `NotImplementedError` 混进交付代码；做不到就写进 `DECISIONS.md` 的"未实现"小节并说明临时方案。
5. 换模型、换沙箱、接 MCP、接设备，都不改 Agent Core。

## 文档地图

| 文件 | 内容 |
|---|---|
| [`ARCHITECTURE.md`](ARCHITECTURE.md) | 系统形状：第一性原理、契约、时序、不变量、实现现状 |
| [`DECISIONS.md`](DECISIONS.md) | 已确认决策 + 已决 ADR（每条都写"否决了什么"）+ 刻意未实现清单 |
| `docs/research/` | 对 DSH 的源码级研究 |
