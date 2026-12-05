# M2 实现计划：从审计到可托管的 Mobile Runtime

- 上游：`M2_SOURCE_AUDIT.md`、`M2_CAPABILITY_MATRIX.md`、`M2_WRAPPER_DESIGN.md`
- **本文是计划，不含代码。本次审计到此为止，不进入 M2 编码。**
- 所有阶段默认**需要用户逐阶段授权**；真机阶段沿用 M1.5 的执行纪律

---

## 1. 总体切分

```
M2.1 契约与骨架        纯离线，无真机，无 Open-AutoGLM 依赖
M2.2 子进程托管        纯离线（假任务），打通 启停/心跳/超时/杀进程
M2.3 PatchInstaller    真机只读（不产生任何写动作）
M2.4 拦截与验证        真机，仅只读动作 + 一次人工批准的安全 tap
M2.5 Type 重定向       真机，用例集限定为 M1.5 已 verified 的 I-01/I-02/I-04
M2.6 任务级闭环        真机，单应用单任务（不含微信/淘宝，需单独批准）
M2.7 回写与评审        知识库 + 报告
```

**为什么是这个顺序**：

1. **契约先行**：`RunSpec`/`Event`/`RunResult` 是父子两侧共同语言，先定死，后面所有阶段都能离线对拍。
2. **托管先于能力**：如果连"能不能可靠地停"都没验证，任何真机动作测试都可能卡死设备，违反 M1.5 的执行纪律。
3. **只读先于写入**：M2.3 只做"看得见"（截图/前台/dump），零写动作，把 patch 正确性先钉住。
4. **单动作先于任务**：M2.4/M2.5 每次只验证一类动作的"送达 + 判定"，之后才允许模型自由发挥。
5. **任务最后**：任务级闭环会引入不可控分支，必须放在所有护栏验证之后。

---

## 2. 模块职责

| 模块 | 位置 | 职责 | 输入 → 输出 | 明确不做 |
|---|---|---|---|---|
| **OpenAutoGLMAdapter** | 子进程 `adapter_main.py` + `patches.py` + `bridge.py` | 装 patch、驱动 `step()`、把 upstream 行为转成事件 | `RunSpec` → `Event` 流 | 不做决策、不做任务规划 |
| **PolicyEngine** | `policy.py`（纯函数，无 I/O） | 动作准入判定 | `RuntimeAction` → `Decision(allow, rule_id, reason)` | 不执行动作、不读设备 |
| **ExecutionController** | 父进程 `controller.py` | 任务级调度、超时、心跳、重启、硬停止 | `RunSpec` + `Event` 流 → 控制命令 | 不做动作级判定 |
| **VerificationEngine** | 子进程 `verifier.py`（复用 M1 `verify.py`） | 动作前后比对与任务级验收 | 两次 `MobileSnapshot` + 动作 → `Verdict` | 不做策略、不改设备 |
| **StateStore** | 父进程 `store.py` | run 记录、动作日志、判定证据落盘 | `run_id` → JSONL 目录 | 不做判定、不做压缩归档 |
| **TaskManager** | 父进程 `task.py` | 任务队列、串行化、重试策略上限 | 任务请求 → `RunResult` | 不做设备操作 |

**四个边界的取舍**：

- `PolicyEngine` 与 `VerificationEngine` 都是**纯函数**，所以可以离线单测、可以两侧复用，也可以在没有设备时跑假数据。
- `VerificationEngine` 放在子进程，因为它需要动作前后的快照；放父进程会多两次 IPC 传图。
- `ExecutionController` 与 `TaskManager` 分离：前者管"这一次跑得怎么样"，后者管"要不要再跑一次、还能跑几次"。

目录建议（沿用 M0/M1 的 `src/universal_agent/worlds/mobile/` 结构）：

```
src/universal_agent/worlds/mobile/runtime/
├─ __init__.py
├─ spec.py          # RunSpec / ControlCmd / RunResult / Event（纯数据，pydantic）
├─ client.py        # MobileRuntimeClient（父侧，仅 stdlib + socket）
├─ controller.py    # ExecutionController
├─ task.py          # TaskManager
├─ store.py         # StateStore（JSONL）
├─ policy.py        # PolicyEngine（纯函数）
├─ adapter_main.py  # 子进程入口
├─ patches.py       # P0..P2 补丁安装 + 符号断言
├─ bridge.py        # DeviceBridge（唯一设备 I/O 出口）
├─ verifier.py      # 包装 verify.py 的判定适配
└─ adb_env.py       # adb 路径解析（唯一知道 platform-tools 在哪的地方）
```

---

## 3. 阶段明细

### M2.1 契约与骨架（离线）

**目标**：把父子两侧的共同语言定死，此后不再改字段语义。

**交付**

- `spec.py`：`RunSpec` / `ControlCmd` / `Event`（12 类）/ `RunResult`（5 态）
- `policy.py`：`RuntimeAction` 归一化（把 upstream 的 14 个动作名 + `element/start/end/app/text` 映射成统一结构）
- `verifier.py`：动作 → 判定函数的映射表（先返回 `unverified` 占位）
- 单测：契约序列化/反序列化、动作归一化（14 个动作全覆盖）、`RunResult` 判定表

**验收（全部可离线断言）**

1. 14 个 upstream 动作名逐一归一化，无 `KeyError`，未知动作落 `error` 而非 finish
2. `Event` 序列化后能被父侧反序列化，字段无损（含 `payload` 嵌套）
3. `RunResult` 五态的判定函数对 R1-R7 七条规则各有一个用例，且**全部通过**
4. `policy.py` 无任何 I/O 导入（`socket`/`subprocess`/`httpx` 都不出现在 import 里）

**不需要真机，不需要授权。**

---

### M2.2 子进程托管（离线，假任务）

**目标**：证明"能可靠启动、能观测、能暂停、能中止、能硬杀"。

**交付**

- `client.py`：`start/events/send/result/kill/close`
- 子进程侧一个**假 adapter**（不 import `phone_agent`），只做：发 `run_started` → 每 2s `heartbeat` → 按 `max_steps` 发 `step_*` → 正常或按命令退出
- 超时与心跳逻辑、`kill` 幂等性
- 单测：正常完成 / 收到 abort / 心跳中断 / 子进程崩溃 / 端口占用

**验收**

1. `abort` 后子进程在 5s 内退出，`result()` 返回 `ABORTED`
2. 子进程被 `SIGKILL` 等效手段杀掉后，父侧 15s 内判 `INCOMPLETE`，不留孤儿进程（`tasklist` 检查）
3. 心跳缺失 15s 触发 `stalled` 事件，且不误杀正常慢步（用 20s 的假慢步验证）
4. `kill()` 调 3 次无异常，无句柄泄漏（连续 20 次 start/kill 后端口可复用）
5. 不解析 stdout：单测里让假 adapter 往 stdout 狂打印，协议不受影响

**不需要真机、不需要 Open-AutoGLM。** 这一步能独立跑完，是后面所有阶段的地基。

---

### M2.3 PatchInstaller + 真机只读

**目标**：证明 patch 装得上、装得对，且不改设备状态。

**交付**

- `patches.py`：P0（PATH/adb 解析）+ P1（截图缩放）+ 符号断言
- `adb_env.py`：解析 `.iot/android/platform-tools/adb.exe`，输出 `adb version` 与 `devices`
- 真机只读流程：`device_info` → `screenshot` → `dump` → `foreground`，各 3 次

**验收**

1. 符号断言 6 项全部通过；人为把 `parse_action` 改名后，子进程**启动即失败**并给出明确原因（用临时 patch 模拟，不改 vendor 文件）
2. **零写动作**：整个过程 `git status` 干净、设备 IME 未变、`enabled_input_methods` 仍为 3 个（M1.5 的检查方法）
3. 截图 base64 体积从 ~3.8MB 降到 ≤ 300KB，且 `width/height` 仍为 2560/1600（坐标不变）
4. 连续 3 次观测的坐标、前台组件、dump 字节数记录完整，无一次黑图（若出现 C1，必须记 `ABORTED` 而非继续）
5. 设备身份校验：`ro.serialno` 与 `device_id=xiaomi-nabu-c484ae7` 一致，不一致则拒绝启动

**需要授权**：仅"读取设备屏幕与 UI 树"，不产生任何写动作。

---

### M2.4 拦截与验证

**目标**：验证"动作前能拦、动作后能判"，且判定不依赖 `ActionResult.success`。

**交付**

- `bridge.py`：`DeviceBridge`（写操作前后抓快照）
- `verifier.py`：接 M1 `verify.py` 的 6 个判定函数
- `PolicyGate` 接入 `ActionHandler.execute`
- 反例测试集：构造 6 个"必然失败"的动作，看是否被判 `no_effect`

**验收**

1. 构造 `Tap` 到空白区域（无控件命中）→ `verdict=no_effect` → `FAIL`，**且 `ActionResult.success` 为 True**（证明我们不采信它）
2. 构造 `Tap` 到支付类关键词（策略规则命中）→ 不发送任何 adb 命令（`argv` 日志为空）→ `BLOCKED`
3. 构造 `finish` 但 `success_criteria` 不满足 → `FAIL`（R2）
4. 构造 `finish` 且 message 为空 → `FAIL`（R1）
5. 构造截图失败（人为把 `/sdcard/tmp.png` 占用/删除）→ 本步中止，坐标换算**不执行**
6. 5 条判定顺序断言：`verdict` 覆盖 `success` 覆盖 `message`（用一个"verdict=fail + success=True + message=完成"的三重矛盾样本验证）

**需要授权**：1 次人工批准的安全 tap（在设置搜索页的空区域），其余全部为构造/离线用例。

---

### M2.5 Type 重定向

**目标**：让 upstream 的 `Type` 动作在本机可用的同时，不改变用户输入法。

**交付**

- P0 的四个 patch：屏蔽 `detect_and_set_adb_keyboard` / `restore_keyboard`，重写 `clear_text` / `type_text`
- 回归集：复用 M1.5 的 I-01/I-02/I-04（`hello` / `123456` / `hello world`）

**验收**

1. I-01/I-02/I-04 三条全部 `PASS`，判据仍是 `EditText.text` **全串精确比对**（不是"命令发出去了"）
2. 执行前后 `default_input_method` 均为 `com.sohu.inputmethod.sogou.xiaomi/.SogouIME`，`enabled_input_methods` 仍为 3 个
3. 非 ASCII 输入（中文）→ 策略层拒绝，`BLOCKED`，**不发一半再报错**
4. `clear_text` 在已有文本的输入框上生效：清空后再输入，最终 `text` 只有新内容
5. `Type` 的 `verdict` 来自 `verify_text`（出现次数增加），不是 `ActionResult.success`
6. 全程不执行任何第三方应用工作流

**需要授权**：`input text`（已 verified）+ 设置搜索页作为载体。这些都是 M1.5 已批准过的能力，但**需重新确认**，因为调用方从"我们的脚本"变成了"模型驱动的 agent"。

---

### M2.6 任务级闭环

**目标**：跑通一个**模型自主决策**的完整任务，且结果判定可信。

**候选任务（按风险从低到高，逐个单独批准）**

| 任务 | 风险 | 判据 |
|---|---|---|
| T1：在设置搜索页搜一个词并确认结果列表出现 | 低（纯读取） | `verify_text` 命中 + 前台仍是 Settings |
| T2：打开计算器算 `1+1` 并读到 `2` | 中（会写应用状态） | 最终屏幕文本含 `2` 且前台为计算器 |
| T3：浏览器打开一个固定 URL 并读到标题 | 中（网络） | 前台为浏览器 + 标题文本命中 |
| T4：微信/淘宝类工作流 | 高 | **本次不批准**，需单独立项 |

**验收**

1. 至少 T1 与 T2 各跑通 2 次，结果 `PASS`，且每次都有完整事件流（`run_started` → … → `run_finished`）
2. 至少构造 1 次"必然失败"的任务（例如搜索一个不可能出现的字符串），必须得到 `FAIL` 或 `INCOMPLETE`，**不得出现 PASS**
3. 每次 run 的 `actions_taken[]` 与设备实际变化一致（人工抽查 1 次：对比动作日志与截图序列）
4. 结束时设备状态检查：IME 未变、无新增应用、无系统设置变更
5. 重复执行同一任务 3 次，`RunResult` 不得出现"3 次全 PASS 但界面证据互相矛盾"（一致性检查）

**需要授权**：真机写动作（tap / launch / 有限 input），逐任务确认。

---

### M2.7 回写与评审

**交付**

- `M2_ACCEPTANCE_REPORT.md`：逐条验收结果 + 证据（截图、事件流、`EditText.text` 比对）
- 知识库增量：
  - `device_capabilities.json` 新增 `open_auto_glm_task_loop`（status 由实测定，未测则仍 `unknown`）
  - `limitations.md` 新增：全局单例、无模型超时、黑图坐标换算、`finish` 字符串切片
- `M2_IMPLEMENTATION_REPORT.md`：实际改动清单、与本文的偏差、遗留技术债

**验收**：`tools/validate.py` 仍 56/56 PASS（当前基线），新增条目通过 schema 校验。

---

## 4. 依赖关系

```
M2.1 契约 ──┬─→ M2.2 托管 ──┬─→ M2.3 Patch ──┬─→ M2.4 拦截验证 ──┬─→ M2.5 Type ──→ M2.6 任务闭环 ──→ M2.7 回写
            │                │                 │                    │
            └─→ policy 单测   └─→ 假 adapter    └─→ adb_env          └─→ verifier 接 verify.py
```

- M2.3 依赖 M2.2（必须先能杀进程，才允许碰真机）
- M2.4 依赖 M2.3（必须先能观测，才谈判定）
- M2.5 可与 M2.4 部分并行（Type 的 patch 与 Tap 的验证互不阻塞），但**建议串行**，避免同时引入两个变量
- M2.6 依赖全部前置

---

## 5. 与既有资产的复用

| 资产 | 位置 | 在 M2 中的角色 |
|---|---|---|
| `AdbMobileStore`（770 行） | `src/universal_agent/worlds/mobile/adb.py` | `DeviceBridge` 的后端（async，需线程桥接） |
| `verify.py`（672 行，6 个判定函数） | 同上 | `VerificationEngine` 的判定树 |
| `dump.py`（190 行） | 同上 | UI 树解析（纯函数，离线可测） |
| `mobile/model.py` | 同上 | `MobileSnapshot` / `UiNode` 数据类 |
| `Policy` / `DangerLevel` | 现有 policy 模块 | `PolicyEngine` 的准入基座 |
| `tools/pngdiff.py`（纯 stdlib） | `.iot/mobile_world/tools/` | 像素差判据（R4） |
| `device_capabilities.json` + schema | `.iot/mobile_world/system_knowledge/` | 能力状态事实源（M2.7 增量写入） |
| `.ua/autoglm/run_agent.py` | 既有包装 | **参考实现**，不作为生产依赖（设备/包名都是旧的） |

**不复用**：`run_agent.py` 的 P2/P4（历史折叠与标签剥离）先在 M2.3 保持关闭，等确认目标模型的行为再决定。理由：它的存在是为了绕 DashScope 的特定行为，硬编码进来会变成无法解释的"魔法补丁"。

---

## 6. 验收基线（全阶段通用的六条铁律）

1. **exit code 0 不是证据**。任何"成功"必须来自界面观测。
2. **`ActionResult.success` 不是证据**。上游 13 个处理器里 12 个恒 `True`。
3. **模型自述不是证据**。`agent.py:195` 会把解析失败伪装成 finish。
4. **`pixel_diff == 0` 且 UI 无变化 = FAIL**（M1.5 已定纪律）。
5. **环境问题不算动作失败**：休眠/失联/覆盖层 → `ABORTED`，不得写入 `FAIL`，以免污染能力状态。
6. **不改 `.ua/vendor/` 下任何文件**；不改 M0/M1/M1.5 既有产物；不改设备系统设置。

---

## 7. 风险与前置条件

| 风险 | 影响 | 处置 |
|---|---|---|
| 真机阶段用户不在场（需人工解锁/确认） | 阻塞 M2.3+ | 阶段开工前确认设备已唤醒解锁；不得自动唤醒 |
| 模型服务不可用（`base_url` 未起） | M2.6 无法跑 | M2.1-M2.5 全部可离线完成，不被阻塞 |
| C4（两套 adb 抢 5037） | 命令随机失败 | 全程钉死 `.iot/android/platform-tools/adb.exe`；开工前 `adb devices` 自检，失败先修连接 |
| Type 重定向在 MIUI 上的清空语义 | M2.5 可能卡住 | 允许 M2.5 用"新开空输入框"绕过 `clear_text`，把清空作为独立子任务 |
| 上游 patch 漂移 | 静默错误 | §5.6 符号断言（M2.3 交付） |

---

## 8. 工作量级（按新增代码量，不给日期）

| 阶段 | 新增/改动（行数量级） | 离线可测比例 |
|---|---|---|
| M2.1 | 500-700 | 100% |
| M2.2 | 300-400 | 100% |
| M2.3 | 300-400 | 30%（真机观测） |
| M2.4 | 400-600 | 70%（构造用例） |
| M2.5 | 200-300 | 40% |
| M2.6 | 200-300 | 0%（全真机） |
| M2.7 | 文档为主 | — |

**离线可测部分是 60% 以上**，这意味着 M2 的大半工作量可以在不碰设备的情况下推进——这也是把 M2.1/M2.2 排在最前面的实际理由。

---

## 9. 本次到此为止

按任务书要求：**完成四份审计文档后立即停止，不进入 M2 编码**。

未做的事（明确列出，避免误以为已完成）：

- 未创建任何 `runtime/` 目录或代码
- 未安装任何包、未改 `.venv`、未改 `.ua/venv-autoglm`
- 未修改 `.ua/vendor/` 下任何文件
- 未修改 M0/M1/M1.5 的任何产物
- 未在真机上执行任何命令（本次审计全程只读文件系统）
- 未调用模型、未启动 Agent

等审查通过后，从 M2.1 开始。
