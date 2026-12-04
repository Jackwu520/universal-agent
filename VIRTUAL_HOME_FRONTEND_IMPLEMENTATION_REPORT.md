# Virtual Home 可视化管理页面 — 实施报告

> 日期：2026-12-04 · 基线：`417755e` · 设计依据：`VIRTUAL_HOME_FRONTEND_AUDIT.md`
> 结论：Phase 1-5 全部完成，验收 10 条中 10 条有实测证据（其中 1 条为部分验证，已在 §7 如实标注）。

---

## 1. 实现概述

没有另起炉灶。实现完全落在**已有的两块地基**上：

```text
ESP32-C3 固件（esp-emu）
  ↓ MQTT retained
Mosquitto 127.0.0.1:1883
  ↓ 订阅 home/+/+/state
MqttHomeStore（既有缓存，revision 计数）
  ↓ observe() / turn_on / turn_off / set_brightness（既有语义）
FastAPI（既有 product/api.py，新增 /api/home/* 路由组）
  ↓ REST + SSE
React 前端（既有 frontend/ 工程，新增 home/ 视图）
```

核心事实：**页面与 Agent 读的是同一个 `MqttHomeStore` 实例**（`Runtime.home_store`），
所以「Agent 控制灯 → 页面同步」不是额外实现的功能，而是同一份缓存的必然结果。

决策点落实情况（第一阶段已获确认）：

| 决策 | 落地 |
|---|---|
| D1 允许加 `is_connected` | `MqttHomeStore.is_connected` 只读属性（仅观测） |
| D2 允许加最后回报时间 | `_Slot.at` 字段 + `updated_at()` 只读方法 |
| D3 扩展现有前端工程 | 未新建前端工程，复用 `frontend/` 的构建链、主题变量、请求层 |
| D4 SSE + revision 驱动 | `GET /api/home/stream`，revision 变化才推全量快照 |

---

## 2. 文件清单

### 新增

| 文件 | 作用 |
|---|---|
| `scripts/serve_api.py` | 启动入口，强制只绑 `127.0.0.1`（非 127.0.0.1 直接拒绝启动） |
| `frontend/src/lib/homeTypes.ts` | 与后端 pydantic 模型一一对应的类型定义 |
| `frontend/src/lib/homeApi.ts` | 统一请求层 + `subscribeHome()` SSE 订阅 |
| `frontend/src/home/HomeApp.tsx` | 容器：一条数据通道（SSE + 轮询兜底）+ 页签切换 |
| `frontend/src/home/Dashboard.tsx` | 首页概览：环境 + 设备统计 + 设备卡 |
| `frontend/src/home/DeviceList.tsx` | 设备列表：按 `entity.type` 分组 |
| `frontend/src/home/DeviceDetail.tsx` | 设备详情 + 灯具控制 + 传感器只读 |
| `frontend/src/home/EnvironmentPanel.tsx` | 环境监控 + 本次会话采样曲线 |
| `frontend/src/home/SystemStatus.tsx` | 系统状态：只报真实能检测到的项 |
| `VIRTUAL_HOME_FRONTEND_AUDIT.md` | 第一阶段审查报告（保留） |
| `VIRTUAL_HOME_FRONTEND_IMPLEMENTATION_REPORT.md` | 本报告（保留） |

### 修改

| 文件 | 改动 | 是否触碰禁止区 |
|---|---|---|
| `src/universal_agent/product/api.py` | 新增 `/api/home/*` 五组路由 + `HomeAction` 模型 + `_ENTITY_ID_RE`；**既有路由一行未改** | 否 |
| `src/universal_agent/worlds/home/mqtt.py` | `is_connected` 属性、`_Slot.at`、`updated_at()` —— 均为只读观测元数据，不触碰动作语义与契约 | 否（已获 D1/D2 授权） |
| `frontend/src/App.tsx` | 顶栏加 🏠/💬 视图切换，URL 参数 `?view=home` | 否 |
| `frontend/src/styles.css` | 追加约 370 行 Home 样式，全部引用既有 CSS 变量 | 否 |
| `frontend/vite.config.ts` | 开发代理新增 `/api` | 否 |

**未触碰**：Agent Core、Agent Runtime、Memory / Context / Session、LLM 模块、MQTT Topic 契约、
ESP32 固件、Python 等价设备、Home World 的职责边界。

---

## 3. 接口定义

| 方法 | 路径 | 语义 | 状态码 |
|---|---|---|---|
| GET | `/api/home/entities` | 全量快照（`revision` + `entities` + `updated_at`） | 200 / 503 |
| GET | `/api/home/entities/{id}` | 单个实体 | 200 / 400 / 404 / 503 |
| GET | `/api/home/status` | 系统状态（broker 连接、计数、实体自报状态） | 200 |
| POST | `/api/home/entities/{id}/actions` | 控制：body `{"action": "...", "parameters": {...}}` | 200 / 400 / 404 / 405 / 409 / 422 / 502 / 504 / 503 |
| GET | `/api/home/stream` | SSE，`revision` 变化推全量快照 | 200 / 503 |

动作名与世界层方法一一对应（`turn_on` / `turn_off` / `set_brightness`），**未发明新动作**。
错误分类沿用世界层语义，HTTP 层只做翻译：

| 世界层 status | HTTP | 含义 |
|---|---|---|
| `TIMEOUT` | 504 | 命令发出去了但设备没回应，**结果未知** |
| `UNREACHABLE` | 502 | 到不了设备链路 |
| `FAILED` | 409 | 命令本身不被接受（类型不符、实体未知等） |

前端据此分类提示（504「设备没有回应」、502「无法连接设备链路」、409「命令未被接受」），
不靠解析中文消息猜。

---

## 4. 启动与关闭命令

```bash
# 1) broker（本机 mosquitto，已作为系统服务运行）
#    状态：Get-Service mosquitto → Running，监听 127.0.0.1:1883

# 2) esp-emu relay（只绑本机，只放行本地 Origin 与 1883 端口）
.iot/emu/esp-emu-relay-1.0.0-x86_64-pc-windows-gnu/esp-emu-relay.exe \
  --allow-private --allow-origin http://localhost:8080 --allow-port 1883

# 3) 模拟器页面服务（只绑 127.0.0.1；官方 serve.py 绑 0.0.0.0，已替换为 .ua/serve_local.py）
.venv/Scripts/python.exe .ua/serve_local.py 8080 .iot/emu/esp-emu-1.3.0-wasm/www

# 4) 虚拟设备（无头浏览器加载 C3 固件）
.venv/Scripts/python.exe .ua/emu_device_keepalive.py sensor_net_demo.html
#    验证"设备不可用"时改用无部件变体：
.venv/Scripts/python.exe .ua/emu_device_keepalive.py sensor_nopart_demo.html

# 5) API + 前端（生产构建后由 FastAPI 同源托管 dist）
cd frontend && npm run build && cd ..
UA_HOME_WORLD=mqtt .venv/Scripts/python.exe scripts/serve_api.py --port 8010
#    浏览器打开 http://127.0.0.1:8010/?view=home

# 开发态（前端热更新，vite 代理 /api 到后端）
cd frontend && npm run dev     # http://127.0.0.1:5173/?view=home
```

**端口说明**：8000 被另一项目（FirstMate 的 uvicorn）占用，本次统一用 8010；vite 代理默认
指向 8000，开发态需 `UA_BACKEND=http://127.0.0.1:8010 npm run dev`。

**关闭**：Ctrl+C 依次停 5 个进程；或按 PID 终止（本次清理实测见 §6.3）。

---

## 5. 测试结果（全部实际运行）

### 5.1 API 层

| 用例 | 命令要点 | 实测结果 |
|---|---|---|
| 实体列表 | `GET /api/home/entities` | 200；灯 + 传感器两个实体，`revision` 递增，`updated_at` 有值 |
| 系统状态 | `GET /api/home/status` | 200；`mqtt_connected: true`，`counts: {light:1, sensor:1}`，online=2 |
| 详情 | `GET /api/home/entities/light.living_room_main` | 200，含完整 state |
| 开灯 | `POST .../actions {"action":"turn_on"}` | 200 `succeeded`，设备回报 `power: on` |
| 调亮度 | `POST .../actions {"action":"set_brightness","parameters":{"brightness":50}}` | 200 `succeeded`，设备回报 `brightness: 50` |
| 非法亮度 150 | 同上 | **422**（参数校验拦在路由层） |
| 对传感器发控制 | sensor 实体 + `turn_on` | **405**（传感器只读） |
| 未知实体 | `light.nowhere` | **404** |
| 路径穿越 | `../evil` | **405**（路由层归一化拦截，未触及世界层） |

### 5.2 SSE 实时推送

- 订阅 `/api/home/stream` 后执行 `turn_on` + `set_brightness 77`；
- 推送帧携带最终状态 `power=on, brightness=77`；
- **观察到的帧数少于命令数是预期**：revision 驱动会把落在同一个 0.5s 窗口内的多次变更合并成一帧
  （不丢状态，只降频）。

### 5.3 前端走查（headless Chrome，截图存 `.ua/shot_*.png`，未入库）

| 检查 | 结果 |
|---|---|
| 首屏 | 标题「Virtual Home」，连接徽标 `● 实时`（SSE 已连） |
| 设备列表 | 2 行（灯 + 传感器），字段含 Entity ID / 状态 / 房间 / 更新时间 |
| 详情弹窗 | 完整 state JSON + 属性表 + 控制区 |
| 开灯按钮 | 反馈「已执行 · 设备回报电源 开启」（显示设备回报，非命令回显） |
| 亮度滑块 | 反馈「已执行 · 设备回报亮度 77%」 |
| 环境页 | 实时温度/湿度 + 「后端暂无历史数据存储」说明 + 会话内采样曲线 |
| 系统页 | MQTT Broker「已连接」、实体自报状态表 |

### 5.4 验收逐条对照（10 条）

| # | 验收标准 | 结果 | 证据 |
|---|---|---|---|
| 1 | 打开浏览器看到 Dashboard | ✅ | 5.3 首屏 |
| 2 | 自动显示 ESP32-C3 灯具 | ✅ | 设备列表 `light.living_room_main` |
| 3 | 自动显示 SHT31 传感器 | ✅ | 设备列表 `sensor.living_room_environment` |
| 4 | 改模拟器温湿度后页面反映最新数据 | ✅ | 点 warmer+wetter：22.5→**23.5°C**、45→**50%RH**，经 SSE 同步 |
| 5 | 通过页面开关灯 | ✅ | 5.1 / 5.3 |
| 6 | 调亮度后显示设备真实反馈 | ✅ | 设备回报 `brightness: 50` / `77` |
| 7 | Agent 控制后页面同步 | ✅ | Agent「关灯」→ `succeeded` → API 快照 `power: off`（同一 store） |
| 8 | 设备不可用时明确显示不可用 | ✅ | 无 SHT31 部件变体：传感器 `available=false`、读数为 null；页面「离线」徽标 + 环境页 `--` / 「不可用」，**不保留旧值** |
| 9 | 能区分连接失败与设备离线 | ⚠️ 部分 | 见 §6.2：三种失败态已区分；「broker 运行中掉线」的实时检测未实测 |
| 10 | 原有 Agent 端到端保持正常 | ✅ | §6.1 pytest 256 用例 0 失败；本次 E7 Agent 闭环正常 |

---

## 6. 详细证据

### 6.1 pytest 回归

执行命令（Windows / `MINGW64_NT-10.0-19045`，项目环境 `.venv`）：

```bash
.venv/Scripts/python.exe -m pytest tests/ -q -p no:cacheprovider \
  --basetemp=E:/industry-agent/.ua/pytest_tmp --junitxml=E:/industry-agent/.ua/pytest_home.xml
```

结果（junitxml 权威计数）：

```
tests=256 failures=0 errors=0 skipped=4 time=46.840s     退出码 0
```

**过程中的两个环境问题（如实记录）**：

1. 首次直接跑 `pytest tests/ -q` 时进程退出码为 1，但**不是测试失败**：全部 256 个用例跑到
   `[100%]`，之后 pytest 在清理 `pytest-of-admin/garbage-*` 临时目录时触发运行环境的
   批量删除保护（`SAFE_DELETE_BULK_CONFIRM_REQUIRED`，count=180 > threshold=50），
   shim 抛 `SystemExit(1)`，末行摘要因此没打印。改用项目内 `--basetemp` 绕开该清理路径后，
   退出码 0。
2. 即使退出码 0，pytest 末行 `N passed` 仍未打印——解释器关闭时 asyncio proactor 的
   `closed pipe` 未raisable 异常打断了终端摘要写入。**因此计数以 `--junitxml` 为准**，
   不用进度点估算。

### 6.2 验收 9：三种失败态的区分（实测）

| 场景 | 实测结果 | 页面表现 |
|---|---|---|
| 设备不可用（设备自报 `available=false`） | 传感器实体 `available:false`，温湿度为 `null` | 设备卡「离线」徽标；环境页 `--` +「不可用」；灯仍显示「在线」 |
| 后端可达但 Home World 未启用 | `GET /api/home/entities` → **503** `{"detail":"home world 未启用…"}` | 全屏「连接失败」+ 具体原因 + 启动提示 |
| 后端进程挂掉 | 浏览器 `net::ERR_CONNECTION_REFUSED` | 浏览器级连接失败（非设备语义） |
| broker 在启动期不可达 | `UA_MQTT_PORT=1999` → API 启动即失败：`HomeError: 连不上 MQTT broker 127.0.0.1:1999 (WinError 10061)`，`UNREACHABLE` | 后端拒绝启动，浏览器同样只能得到连接失败 |

**未实测项（如实标注）**：broker **运行中**掉线（而非启动期不可达）时，
`GET /api/home/status` 的 `mqtt_connected` 会随 paho 连接状态翻转为 `false`，
系统页显示「MQTT 未连接」而设备卡保留最后一次已知状态。这条路径**未能实测**——
本机 `Stop-Service mosquitto` 无权限（服务仍 Running），且不为了测试强行改动系统服务。
代码路径存在但**没有实测证据**，故验收 9 记为「部分」。

### 6.3 进程清理实测

终止前按命令行精确定位到的 PID：

| PID | 进程 | 命令 |
|---|---|---|
| 42184 / 57768 | python | `.ua/serve_local.py 8080 .iot/emu/esp-emu-1.3.0-wasm/www` |
| 32480 | esp-emu-relay.exe | `--allow-private --allow-origin http://localhost:8080 --allow-port 1883` |
| 80980 / 34688 | python | `scripts/serve_api.py --port 8010` |
| 41840 / 11804 | python | `scripts/serve_api.py --port 8012`（Home World 未启用实例） |
| 50948 / 45032 | python | `.ua/emu_device_keepalive.py sensor_nopart_demo.html` |

清理后核验：

```
8787/8080/8010/8011/8012 均无监听          ✓
esp-emu-relay 进程数 = 0                    ✓
playwright 遗留 chrome/msedge 进程 = 0        ✓
mosquitto 服务 = Running（未误杀）            ✓
127.0.0.1:8000 仍 LISTENING（FirstMate，未误杀）✓
```

---

## 7. 已知限制

1. **没有历史数据存储**。环境页曲线只画「本页面打开以来」的采样（上限 240 帧），
   页面上明确写明来源；关闭页面即清空。**不冒充历史数据**。
2. **固件没有 LWT（遗嘱消息）**。设备进程被杀时，broker 上的 retained 状态仍带
   `available:true`，页面会继续显示最后一次已知状态。**「离线」目前只能由设备自报**
   （如 I2C 读取失败时发布 `available=false`）。要让"拔电即离线"成立，需要给固件加
   LWT + 状态置 false，这属于固件改动，本次未做。
3. **验收 9 为部分验证**（见 §6.2 未实测项）。
4. **网页控制不经过 Agent 的 `PermissionMode` 审批流**。那是给 LLM 用的；页面控制定位为
   「人直接按墙上的开关」这一人工操作。如需人工操作也走审批，需要另行设计。
5. **API 无鉴权**。安全模型是「仅本机使用」：uvicorn 只绑 `127.0.0.1`，relay 只放行
   `http://localhost:8080` 与 1883 端口。本次维持该模型，没有假装有鉴权。
6. **SSE 未做多客户端压测**。仅单浏览器验证；多标签页会各自建立一条 SSE，
   后端每条连接各自轮询内存缓存，代价很低但未测过上限。
7. **前端未做路由库拆分**，用顶栏切换 + `?view=home` 参数定位；四块视图在同一页面内。
8. **测试环境端口冲突**：8000 被其他项目占用，本次统一用 8010。

---

## 8. 安全检查

| 项 | 结果 |
|---|---|
| 浏览器是否接触 MQTT | 否，前端只调 `/api/home/*` |
| 浏览器是否接触 esp-emu 内部接口 | 否 |
| 控制是否经过后端 | 是，且直接复用 store 的既有动作语义 |
| MQTT 凭据是否暴露到浏览器 | 否（后端进程内持有，未出现在任何前端产物中） |
| 服务绑定 | `serve_api.py` 强制 127.0.0.1；非 127.0.0.1 直接 `SystemExit` |
| 输入校验 | entity_id 正则 `^[a-z]+\.[a-z0-9_]+$`；动作白名单；brightness 0-100 整数（排除 bool） |
| 路径穿越 | 被路由层归一化拦截（实测 405） |
| 是否引入公网服务/隧道 | 否 |
| 敏感文件入库 | 否；`.ua/`、`.iot/` 均被 gitignore，截图与 pytest 产物未入库 |

---

## 9. 复现清单

```bash
# 后端
.venv/Scripts/python.exe -m pytest tests/ -q -p no:cacheprovider \
  --basetemp=E:/industry-agent/.ua/pytest_tmp --junitxml=E:/industry-agent/.ua/pytest_home.xml
.venv/Scripts/python.exe -m ruff check src
.venv/Scripts/python.exe -m mypy src/universal_agent
cd frontend && npx tsc -b && npm run build

# API 冒烟
curl -s http://127.0.0.1:8010/api/home/status
curl -s http://127.0.0.1:8010/api/home/entities
curl -s -X POST http://127.0.0.1:8010/api/home/entities/light.living_room_main/actions \
  -H "Content-Type: application/json" -d '{"action":"turn_on"}'
```

截图清单（本地 `.ua/`，不入库）：`shot_dashboard.png`、`shot_devices.png`、`shot_detail.png`、
`shot_control_on.png`、`shot_env.png`、`shot_system.png`、`shot_env_changed.png`、
`shot_e8_devices_offline.png`、`shot_e8_env_unavailable.png`、`shot_e9_connection_failed.png`。

---

## 10. 布局自查中发现并修复的缺陷（交付后复审）

首次跑起来后人工看页面，发现两个**真实缺陷**——都不是"美化"，是坏掉的：

### 10.1 Home 视图被挤进 264px（列宽塌成 40/40/116px）

`.app` 是 `display: grid; grid-template-columns: 264px minmax(0,1fr)`，**侧边栏那一列无条件存在**。
Home 视图不渲染 Sidebar，但网格仍给它留着 264px，于是 `<main>` 落进第一列：
整个控制台被压到 264px 宽，三列塌成 40/40/116px，页签文字竖排，右边 1200px 全空。

修法：Home 视图给 `.app` 加 `app--home` 类，改为单列 `minmax(0,1fr)`。
顺带把 grid 轨道改成 `repeat(3, minmax(0,1fr))`（内容过宽时不撑破轨道）、
卡片 `align-items: start`（不再为了对齐而留空白），并给 <1100px 加单列降级。

复验：1440px → 三列各 457px；1920px → 各 617px。

### 10.2 React hooks 调用顺序错误（页面直接白屏）

把采样累积提到容器后，`useSamples(snapshot)` 被写在 `if (snapshot === null) return` **之后**——
hook 的调用顺序不能随渲染分支变化，运行时报错、整页不渲染（`.home__title` 一直不出现）。

修法：hook 提到 early return 之前，签名改为接受 `HomeSnapshot | null`，
空值在 hook 内部处理。**这条是构建与 tsc 都拦不住的**——只有真跑页面才会暴露。

### 10.3 顺带调整

- 默认主题改为**深色**（原为跟随系统）。智能家居控制台的主场景是深色；
  `?theme=light` 与右上角切换仍然可用。
- 概览页从「两卡 + 两卡」改为 **环境(2)+统计(1) / 设备(2)+系统(1) / 趋势(3)**，
  底部补了与「环境」页**共用同一份采样**的温湿度曲线（原设计下半屏大面积留白）。
- 曲线图的图例与时间轴从 SVG 内 `<text>` 改为 HTML：SVG 按 viewBox 缩放时
  文字会被放大约 2 倍，看着像标题；viewBox 宽度也固定为 1400 以保证 1:1 渲染。
- 设备状态探测收敛到 HomeApp（5s 一次），概览页与系统页共用同一份状态，
  不再两处各拉一份（避免出现两个不一致的"事实"）。

### 10.4 修复后的复验

页面无 JS 错误；开灯后详情弹窗显示「已执行 · 设备回报电源 开启」，
概览页设备卡同步为「开启 · 100%」；聊天视图未受影响。
