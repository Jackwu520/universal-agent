# Virtual Home 可视化管理页面 — 第一阶段审查报告

> 审查日期：2026-12-04 · 基线提交：`417755e` · 只读审查，未修改任何代码

## 1. 当前架构与数据流

### 1.1 状态数据的真实来源（一条链路）

```text
ESP32-C3 固件（esp-emu）
  ↓ MQTT retained，qos1
Mosquitto :1883
  ↓ 订阅 home/+/+/state
MqttHomeStore（paho 网络线程 → _cache: dict[str, _Slot]，Condition 保护，revision 计数）
  ↓ observe() 同步读缓存，无网络往返
Home World / Capability（caps.py 把 store 包成 7 个 home_* 工具）
  ↓
Agent Runtime / LLM
```

关键事实（来自 `src/universal_agent/worlds/home/mqtt.py`）：

- **缓存就是世界的现状**。`observe()` 直接读缓存，返回 `HomeSnapshot(revision, entities)`；
  `revision` 每次状态变更 +1 —— 这是天然的"有没有新数据"信号，前端不需要自己判断。
- 每个实体有 `_Slot(entity, seq)`；`seq` 记录该实体回报状态的**次数**（注意：只有次数，
  **没有墙钟时间戳**——"数据更新时间"目前后端拿不到，见 §6 决策点 D2）。
- 控制动作 `turn_on/turn_off/set_brightness/lock/unlock` 都是
  `publish → 等设备回报(seq+1) → 返回最新 Entity`，失败抛 `HomeError(status, message)`，
  status 取 `TIMEOUT / UNREACHABLE / FAILED`。**这套语义可以直接复用，不需要重写。**
- `Runtime` 已持有 `self.home_store`（`product/runtime.py:87`），API 层通过
  `get_runtime().home_store` 就能拿到同一个 store 实例——**同一个缓存，同一份事实**。

### 1.2 现有 Web 层（比预期完整）

`product/api.py` 已经是一个可用的 FastAPI 应用（可选依赖 `[api]`：fastapi + uvicorn）：

| 已有 | 说明 |
|---|---|
| `GET /healthz` | 存活检查 |
| `POST /sessions` / `GET /sessions/{id}` | 会话管理 |
| `POST /sessions/{id}/messages` | 同步对话（返回 ActionResult） |
| `POST /sessions/{id}/stream` | **SSE 流式对话**（带 keepalive 与断连处理，可参考其实现模式） |
| `GET/POST /sessions/{id}/approvals` | 审批带外通道 |
| `GET /workspace/*` | 文件树/文件预览 |
| `_mount_ui()` | 把前端 dist 挂到 FastAPI（SPA fallback，防路径穿越） |

### 1.3 现有前端（也是现成的）

`frontend/` 已有 **React 19 + TypeScript + Vite 8 + oxlint** 的聊天控制台：

- `lib/api.ts`：统一请求层，错误包成 `ApiError`（带 status）；
- `styles.css`：**已有完整的深色/浅色主题 CSS 变量**（`--bg / --bg-subtle / --bg-hover`…，
  `data-theme='dark'` 默认深色）——正好符合"深色主题优先"的要求；
- `vite.config.ts`：开发态把 `/sessions /tools /skills /workspace /healthz` 代理到
  `127.0.0.1:8000`，生产态由 FastAPI 同源托管 dist。

**结论：不需要另起炉灶。在现有 frontend/ 里加一个 Home 视图即可，技术栈、主题、请求层全部复用。**

### 1.4 缺口清单

| 缺口 | 说明 |
|---|---|
| Home 只读 API | 没有 `GET /api/home/entities` 等路由 |
| Home 控制 API | 没有 `POST .../actions` 路由 |
| Home 实时推送 | SSE 会话流只推对话事件，不推设备状态；需要新增 `/api/home/stream`（后端轮询内部缓存 revision，变化即推） |
| 服务启动入口 | `create_app` 存在但没有 `serve` CLI/脚本；目前要手动 `uvicorn` |
| 前端 Home 视图 | 现有 UI 只有聊天，无 Dashboard/设备列表/详情 |
| 实体最后更新时间 | store 只有 `seq` 没有时间戳（见 D2） |
| broker 连接状态 | `MqttHomeStore` 没有公开 `is_connected`（见 D1） |
| 历史数据 | **完全没有历史存储**。环境页只能展示实时值；不得编造曲线 |

## 2. 推荐方案

### 2.1 后端：在现有 `product/api.py` 内新增路由组（不新建平行应用）

```text
GET  /api/home/entities                 → HomeSnapshot（列表 + revision）
GET  /api/home/entities/{entity_id}     → 单个 Entity（404 = 未知实体）
GET  /api/home/status                   → 系统状态（见 §4）
POST /api/home/entities/{entity_id}/actions
     body: {"action": "turn_on|turn_off|set_brightness", "parameters": {...}}
GET  /api/home/stream                   → SSE：revision 变化时推送全量快照
```

- **控制直接调用 `store.turn_on/turn_off/set_brightness`**——这些方法已经实现了
  "publish → 等回报 → 返回最新 Entity / 抛 HomeError" 的完整语义。API 层把 `HomeError.status`
  映射成 HTTP 状态码（TIMEOUT→504，UNREACHABLE→502，FAILED→400/409），把返回的 Entity
  作为响应体：**页面显示的是设备回报的真实状态，不是命令回显**。
- 动作白名单按 `EntityType` 判定（light→turn_on/off/set_brightness；sensor→只读 405），
  entity_id 用 `^[a-z]+\.[a-z0-9_]+$` 校验，与 `topic_for()` 的要求一致。
- 实时推送：后端循环每 ~500ms 调一次 `observe()`（纯内存读），`revision` 不变就不推，
  变了就推全量快照。**不改 store、不加回调钩子**，浏览器 2-3 条连接无压力。
  断线时前端退化为对 `/api/home/entities` 的间隔轮询。
- 启动入口：新增 `scripts/serve_api.py`（或 `__main__.py serve` 子命令），
  **uvicorn 只绑 `127.0.0.1:8000`**。

### 2.2 前端：扩展现有 `frontend/`

- 新增 Home 视图（Dashboard / 设备列表 / 设备详情 / 环境 / 系统状态五个区块，
  顶部 Tab 切换，保留聊天入口）——同一 Vite 工程，复用 `api.ts`、CSS 变量、构建链。
- 统一类型定义 `lib/homeTypes.ts`（Entity/EntityState/HomeSnapshot，与后端 pydantic 模型一一对应）。
- 设备卡片按 `EntityType` 分发到对应展示组件，**列表数据 100% 来自快照，不硬编码**；
  未来空调/窗帘只需后端出现新实体类型，前端加一个展示分支。
- 状态语义（验收标准 8/9 的落点）：
  - `available=false` → 设备离线样式，显示最后已知值并明确标注"最后回报"；
  - API 不可达 → **连接失败**横幅（区别于设备离线）；
  - 传感器 `temperature/humidity=null` 且 `available=false` → 显示"不可用"，不留旧值假象；
  - 历史曲线区：明确显示"暂无历史数据存储"，只画**页面打开以来**实时累积的采样点
    （数据来自 SSE，来源可溯，不冒充历史）。

### 2.3 预计修改/新增文件

| 文件 | 动作 |
|---|---|
| `src/universal_agent/product/api.py` | 新增 `/api/home/*` 路由组（**不改既有路由**） |
| `src/universal_agent/worlds/home/mqtt.py` | **待确认**：+1 个只读属性 `is_connected`（D1）、可选 `last_update` 时间戳（D2） |
| `scripts/serve_api.py`（或 `__main__.py`） | 新增启动入口，绑 127.0.0.1 |
| `frontend/src/lib/homeTypes.ts` | 新增类型 |
| `frontend/src/lib/homeApi.ts` | 新增 Home 请求层 + SSE 订阅 |
| `frontend/src/home/*`（5-6 个组件） | 新增视图 |
| `frontend/src/App.tsx` / `vite.config.ts` | 小改：加 Tab 导航、代理 `/api/home` |
| `tests/test_api_home.py` | 新增 API 测试 |

**Agent Core / Runtime / Memory / Context / Session / LLM / MQTT Topic 契约 / 固件：零改动。**

## 3. 安全与权限

1. 浏览器不接触 MQTT、不接触 esp-emu、不接触固件——只跟 `/api/home/*` 说话。
2. 控制走 store 既有动作，语义与 Agent 工具一致；MQTT 凭据（如未来配置）只存在于后端进程。
3. **如实声明**：现有 API 本身无鉴权，安全模型是"仅本机使用"（vite 代理与 uvicorn 都只指 127.0.0.1）。
   本次维持该模型，不引入鉴权也不假装有。
4. **如实声明**：网页控制不经过 Agent 的 PermissionMode 审批流（那是给 LLM 的）。
   页面控制相当于"人直接按墙上的开关"，属人工操作；如需人工控制也走审批，需另行设计，
   本次不擅自加。
5. 输入校验：entity_id 正则、动作白名单、brightness 范围 0-100（pydantic `ge/le` 同款规则）。

## 4. 系统状态页能诚实报告什么

| 项 | 来源 | 可信度 |
|---|---|---|
| API 后端 | 请求本身成功 | 真实 |
| Home World（mqtt 模式） | `runtime.home_store` 是否存在 | 真实 |
| MQTT broker 连接 | store 客户端 `is_connected()`（需 D1） | 真实 |
| ESP32-C3 灯 | `light.living_room_main` 是否在缓存 + available + seq 变化 | 真实（有数据才报在线） |
| SHT31 | `sensor.living_room_environment` 的 available 字段 | 真实（设备自报） |
| 无法检测的项 | 标"未知" | 不推断 |

## 5. 验收标准逐条对照

10 条验收标准全部可满足。其中第 4 条（改模拟器温湿度后页面反映）依赖 esp-emu 页面的
Warmer/Wetter 按钮或未来固件注入通道——页面本身只读快照，数据源不变即通过；
第 7 条（Agent 控制后页面同步）由"同一 store 缓存 + revision SSE"天然保证；
第 10 条（Agent 功能保持正常）由"零改动 Agent 侧 + 回归测试"保证。

## 6. 需要你确认的决策点

**D1（建议改）**：`MqttHomeStore` 增加 1 个只读属性 `is_connected`（约 2 行，无行为变化），
否则系统状态页无法诚实报告 broker 连接，只能标"未知"。

**D2（建议改）**：`_Slot` 增加最后回报的墙钟时间（`time.monotonic()`，约 3 行），
用于"数据更新时间/最后回报时间"。不改它的话，API 层只能用轮询时刻近似，精度 ±1s。
两者都只是给**观测**补元数据，不触碰动作语义和契约。

**D3（默认选 A）**：
- A. 扩展现有 `frontend/` 工程（推荐：复用主题/请求层/构建链，一处构建、FastAPI 直接托管）
- B. 独立新前端工程（隔离性好，但两套 node_modules、两套主题变量）

**D4（默认选 A）**：实时更新用 SSE + revision 驱动（推荐，复用现有 SSE 模式）；
B. 纯轮询 2s（更简单，信息延迟最多 2s）。

## 7. 结论

**方案成立，且比预想顺：FastAPI 层、React 前端、深色主题、统一请求层都是现成的；
Home World 的 `observe()` 快照 + store 动作语义可直接支撑全部只读/控制需求。
真正的新增工作只有 `/api/home/*` 路由组、SSE 推送、前端 Home 视图和一个启动脚本。
唯一的架构接触点是 mqtt.py 里约 5 行的只读元数据（D1/D2），已单独列出待确认。**

确认 D1-D4 后进入 Phase 1（后端只读 API）。
