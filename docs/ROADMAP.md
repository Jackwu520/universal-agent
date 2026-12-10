# ROADMAP

> 这份文档只回答一个问题：**下一步该做什么。**
> 它不解释设计（那在 `ARCHITECTURE.md`），也不解释为什么这样选（那在 `DECISIONS.md`）。
> 三者分工：ARCHITECTURE 说"现在长什么样"，DECISIONS 说"为什么是这样"，ROADMAP 说"接下来往哪走"。

---

## 0. 目标与边界

一句话：**个人终端上的智能体，之后接入手机、IoT、语音、电话、图片。**

它不是"一个功能很多的助手"，而是：

```
一条 append-only 事件日志 + 一个循环 + 一堆可插拔的能力
```

- **日志是唯一事实。** 内存里没有"对话记录"，`messages` 是每次请求前从日志折出来的投影。
- **循环只做一件事。** 折上下文 → 调模型 → 跑工具。
- **能力全部在核心之外。** 每个能力是一个目录，装配只改一处。

这条边界决定了工程的成败判据：**加一个新能力，核心改了没有？** 改了就是设计破了，不是"正常开发"。

---

## 1. 三条不变量

所有阶段都在守这三条。任何改动要先问"它会不会破这三条"。

| # | 不变量 | 现在守住了吗 | 破了会怎样 |
|---|---|---|---|
| 1 | **核心不知道世界**：`kernel/llm/session/runtime/policy/execution/tools/memory/observability` 里不出现任何具体世界的名字 | 守住了（九个模块 grep 世界名，结果为空；`tests/test_layering.py` 机器检查） | 换一个设备/平台就要动内核 |
| 2 | **模型可见 ⟺ 已记录**：凡是模型看到过的东西，日志里必须能查到 | **没守住**——`runtime/inbox.py` 是内存 deque，进程停了就丢 | 崩溃后无法解释"它为什么这么说"；外部事件会静默消失 |
| 3 | **没有 provider 就不注册**：缺后端时整组工具不出现 | 守住了（web / music / news 都是这个写法） | 模型会声称自己有能力，然后失败 |

第 2 条是阶段 1 的全部内容。

---

## 2. 四阶段

顺序不能换。阶段 1 不做完，阶段 3 的每个通道都要改核心，直接回到"加扩展就改智能体"。

### 阶段 0 · 止血（半天）

**做什么**

- `fang/` 从版本库移除（13 个文件，工作区已删、`src/` 零引用）
- `esp-learn/`（161MB）、`voice-gateway/`（229MB）、`.tmp/` 进 `.gitignore`
- 本轮成果入库（music / news 两个世界、6 个测试文件、`skill_install.py`、`WorkspacePicker.tsx`、`xiaozhi_bridge.py`）
- `scripts/check.py` + `.github/workflows/ci.yml`：ruff → mypy strict → pytest 收成一条命令

**验收标志**：`git status` 干净；`python scripts/check.py` 全绿。

**为什么在这里**：后面所有改动都在动 `session/` 和 `runtime/`。没有 CI 兜底就是盲改。

### 阶段 1 · 入站原语（1–2 天）

**这是整个工程的地基。** 现在只有"智能体去调世界"（出站），没有"世界来叫智能体"（入站）。

**做什么**

1. `InboxItem` 加结构化 `payload: dict`，`text` 降级成"给模型看的渲染结果"
2. 落盘：新增事件类型 `external/event`（守不变量 2），inbox 变成日志上的投影
3. `product/api.py` 加一条通用入口 `POST /events`（世界名 + 类型 + payload），**核心只转发**
4. 唤醒与归属：agent 空闲时收到事件，唤醒哪个会话——这是唯一必须新增的核心原语

**验收标志**

- 写一个假的外部事件源脚本，灌事件 → `pytest` 之外再手动重启 agent → 事件还在
- `grep -ri "电话\|iot\|voice" src/universal_agent/agent/runtime src/universal_agent/core/session` 结果为空

**为什么在这里**：IoT、语音、电话全部是"外部主动叫醒"。没有这一层，它们只能各自改核心。

### 阶段 2 · 出站收口（1–2 天）

**做什么**

1. `product/api.py` 里 101 行 home 专属代码（4 个 REST 路由 + 一个 SSE 流 + `get_home_store()` + `import worlds.home.model`）抽走，改成 world 自带面板声明 + 通用转发 `/worlds/{name}/rpc`
2. 前端 `homeApi.ts` / `homeTypes.ts` 收敛成通用的 `worldApi.ts`
3. `Runtime.__init__(home_store: MqttHomeStore | None)` 里的世界具体类型去掉，换统一生命周期钩子

**验收标志**：把一个 world 删掉再装回来，`api.py` 与前端**零改动**。

**为什么在这里**：阶段 1 让"外部能进来"，阶段 2 让"内部不为某个世界开特例"。两者合起来才是完整的接缝。

### 阶段 3 · 通道类能力（每个 1–2 天，按需）

**做什么**

- 新增与 `worlds/` 平级的 `channels/`：同样四件套，但接缝是 `async def listen(sink)` 而不是一次调用一个结果
- 顺序：IoT（`home/mqtt` 已有基础，改造成 channel）→ 语音（`scripts/xiaozhi_bridge.py` 已有协议桥）→ 电话

**验收标志**：每加一个通道，**核心零改动**；能力面板能单独关掉它；关掉后模型看不到它。

### 阶段 4 · 产品化（最后）

桌面打包、前端图片上传（`llm` 层的 `ImageBlock` 已支持，只差 UI）、定时自动化、技能与专家。

---

## 3. 每个能力都走同一条流水线

七步，顺序固定。news / music 就是这么长出来的，照抄即可。

1. **契约** `model.py` —— 只有字段，没有逻辑
2. **接缝** `seam.py` —— `Protocol` + 夹参数，**不 import 任何实现**
3. **实现** `providers/` —— 一个真实现 + 一个 fake（离线可测）
4. **工具** `tools.py` —— 名字、描述、参数、危险级
5. **装配三行** —— `product/config.py` 加字段，`product/runtime.py` 注册
6. **测试四类** —— 正常路径 / 单点失败仍可用 / 全失败 fail-closed / 没 provider 时整组不注册
7. **记一条 DECISIONS** —— 尤其是**被否决的方案**（防止下个人再走一遍）

---

## 4. 改核心 = 例外

**默认假设：任何新能力都不该改核心。** 如果确实要改，必须在 `DECISIONS.md` 写清：

- 为什么现有接缝不够（具体到缺哪个原语）
- 这个改动是通用的还是只服务某一个能力
- 将来接第二个同类能力时，还需要再改吗

这不是形式主义。没有这条规矩，三个月后又会回到"加扩展就改智能体"——不是人不自律，是没人记得当初为什么这样切。

---

## 5. 现在明确不做

| 不做 | 为什么 |
|---|---|
| Cordis 式插件运行时 | 只有一个宿主（FastAPI + React）。dsh 要喂 cli / desktop / web / sdk / acp 五个宿主才需要"一切皆插件" |
| 拆包 / monorepo | 119 个文件 + 一个 AST 分层测试，是匹配当前规模的正确密度。`package.json` 依赖不如一条 grep 测试直观 |
| 为"以后可能"抽象 | 先把 IoT 一个通道做通，第二个通道出现时再抽共性。提前抽的通常抽错 |
| 语音识别选型、手机 App | 阶段 3 之后的事。核心没稳之前做只会返工 |
| 通用摘要压缩 | 等真实长会话样本（T-25） |

---

## 6. 怎么用这份文档

- 不知道该干什么 → 看当前阶段的"验收标志"，不达标就继续做这一阶段
- 想加新功能 → 先问它在哪个阶段；阶段 3 之前想做电话，答案是"先做阶段 1"
- 怀疑设计破了 → 跑 `python scripts/check.py`，再看 `tests/test_layering.py`
- 想知道某个决定为什么这样 → `DECISIONS.md`，编号 D-0xx
