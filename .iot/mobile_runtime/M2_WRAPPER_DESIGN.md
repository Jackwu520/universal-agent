# M2 包装设计：如何把 Open-AutoGLM 变成可托管的 Mobile Runtime

- 输入：`M2_SOURCE_AUDIT.md`（代码事实）、`M2_CAPABILITY_MATRIX.md`（能力缺口）
- 本文回答三个问题：**能用什么接口包它、包到什么程度、为什么不用另外三种方式**
- 本文**不含实现代码**，只给接口契约、控制流程、判定规则与取舍理由

---

## 1. 先摆约束

目标架构（任务书给定）：

```
Universal Agent
   ↓
Mobile World（M0/M1 已建：MobileStore + 8 capability + verify 判定树）
   ↓
Mobile Runtime  ← 本次设计对象
   TaskManager / PolicyEngine / ExecutionController / VerificationEngine / StateStore / OpenAutoGLMAdapter
   ↓
Open-AutoGLM（vendored，commit 86f5538）
   ↓
Android Device（Xiaomi Pad 5 / 21051182C / c484ae7 / 2560×1600）
```

设计必须接受的六条硬约束（全部来自审计证据，不是假设）：

| 编号 | 约束 | 证据 |
|---|---|---|
| K1 | 工程 `.venv` 没有 `openai`、没有 `PIL` | 实测 `ModuleNotFoundError` |
| K2 | `adb` 不在 PATH；项目 adb 在 `.iot/android/platform-tools/adb.exe` v37.0.3 | PowerShell `Get-Command adb` → not found |
| K3 | upstream 四处硬编码字面量 `"adb"` | `device.py:251`、`input.py:108`、`screenshot.py:91`、`handler.py:313` |
| K4 | 模型调用无 timeout，可无限阻塞 | `client.py:51`、`client.py:71-80` |
| K5 | 设备工厂与 `APP_PACKAGES` 是模块级全局 | `device_factory.py:143`、`apps.py:3` |
| K6 | `main.py` 有两道本机不满足的硬门槛 | `main.py:71`、`main.py:195-220` |

这六条里，**K4 + K5 决定了"必须在独立进程里跑"**，K1 + K2 决定了"必须给它准备专属环境与 PATH"，K6 决定了"不能从 CLI 进"。

---

## 2. 四个候选方案

### 方案 A：Python API 直接调用（在 Universal Agent 进程内 `import phone_agent`）

**接入方式**：`agent = PhoneAgent(ModelConfig(...), AgentConfig(...)); agent.run(task)`

**优点**：代码最少，官方示例形态（`examples/basic_usage.py:34-41`），无 IPC。

**致命问题**：

| 问题 | 证据 | 后果 |
|---|---|---|
| 依赖缺失 | 工程 `.venv` 无 `openai`/`PIL` | 要么给主运行时加 `openai>=2.9` + `Pillow>=12`（依赖面从 4 个扩到 6 个，且 openai 3.x 与 httpx 生态重叠），要么 import 失败 |
| 阻塞主进程 | `client.py:51` 无 timeout | 模型侧一次卡住，UA 的整个事件循环/线程被占死，无解 |
| 全局状态污染 | `device_factory.py:143`、`apps.py:3` | 任何补丁（改 `APP_PACKAGES`、换 `DeviceFactory.get_screenshot`）都会作用于**同进程所有 Agent**，包括未来并行的其他设备 |
| 无法多设备 | 同上 | 同进程只能有一个后端实例 |
| 崩溃不可隔离 | `agent.py:145` 未包 try | 设备休眠（C1）→ `ValueError` → 穿透到 UA 主流程 |

**六维评分**：实现难度 3、控制 1、安全 1、恢复 1、耦合 2、维护 3 → **合计 11/30**

> 备注：`run_agent.py` 用的正是"A 的变体"（进程内 import + patch），它能跑通是因为它**独占一个进程**、且 `adb` 在 PATH。一旦放进 UA 进程，K1/K4/K5 同时爆。

---

### 方案 B：独立进程包装（subprocess 管 Open-AutoGLM，解析其输出）

**接入方式**：`subprocess.run([python, "main.py", task])`，读 stdout 判断结果。

**优点**：零源码修改、天然隔离、崩了重启、`kill` 就是硬停止。

**致命问题**：

| 问题 | 证据 | 后果 |
|---|---|---|
| 进不去 | `main.py:195-220` 要求 ADB Keyboard 已装 | 本项目必 `sys.exit(1)` |
| 无结构化输出 | `handler.py:345` `print(f"Parsing action: …")`；`client.py:112-113` 把 thinking 逐段 print；`agent.py:174-176` | stdout 是给人看的混合文本，动作与 thinking 交错，无法可靠解析 |
| 无中途干预 | `agent.run()` 一次到底 | 无法在"第 3 步要点支付"时拦一下 |
| 无动作级控制 | CLI 只有 `--max-steps` | 护栏为零 |
| 结果不可信 | `agent.py:110` 返回 `"Max steps reached"` 字符串 | 与"任务完成"同为一个 str，没有退出码语义 |

若自己写一个"输出 JSON 的 CLI"来替代 `main.py`，那就已经变成方案 C 了——B 单独用不成立。

**六维评分**：实现难度 4、控制 2、安全 1、恢复 4、耦合 5、维护 4 → **合计 20/30**

---

### 方案 C：Adapter 适配层（进程内封装 `PhoneAgent`，用 `step()` 驱动 + 定点 patch + 设备层重定向）

**接入方式**：

```python
agent = PhoneAgent(model_config, agent_config, confirmation_callback, takeover_callback)
while 未结束:
    result = agent.step(task if first else None)
```

**这是唯一被实测验证过的路径**：`.ua/autoglm/run_agent.py:366-402` 已经用这个循环在真机上跑完过完整任务。

**可用挂点（全部有代码证据）**：

| 挂点 | 位置 | 能做什么 |
|---|---|---|
| `agent.step()` | `agent.py:112` | 步间完全可控：暂停、中止、加延时、重试 |
| `PhoneAgent._execute_step` | `agent.py:136` | 可子类化重写，替换观测/决策/执行任一环 |
| `ActionHandler.execute()` | `handler.py:45` | **唯一分发点**：动作前策略检查、动作后验证 |
| `DeviceFactory` 13 方法 | `device_factory.py:48-126` | 设备级单点收口：每次写操作前后抓快照 |
| `parse_action` | `handler.py:332`（被 `agent.py:9` 导入） | 修掉 `</answer>` 污染与假 finish |
| `ModelClient` | `agent.py:12`（`self.model_client = ModelClient(...)`） | 子类化：加超时/重试/reasoning 收集 |
| `MessageBuilder.create_*` | `client.py:219+` | 图片缩放、历史折叠 |
| `confirmation_callback` / `takeover_callback` | `agent.py:68-69` | 官方护栏挂点 |

**问题**：

| 问题 | 说明 | 缓解 |
|---|---|---|
| 依赖仍在子进程 | 需要 `openai`+`PIL` | 跑在 `.ua/venv-autoglm` 里 |
| 全局 patch | 模块级全局被改写 | 一进程一任务，天然隔离 |
| 步内仍不可中断 | `client.py:51` 无 timeout | 交给进程级硬停止 |
| 依赖内部符号 | 用到了 6 个非公开符号（`parse_action`、`DeviceFactory`、`MessageBuilder`、`ModelClient`、`_execute_step`、`APP_PACKAGES`） | 启动时做符号断言（见 §5.6） |

**六维评分**：实现难度 3、控制 4、安全 5、恢复 3、耦合 3、维护 3 → **合计 21/30**

---

### 方案 D：最小侵入式修改（fork 上游，加 `cancel` / `timeout` / hook）

**接入方式**：在 `agent.py` 的 `while` 里加 `Event` 检查，在 `client.py:51` 加 `timeout=`，在 `execute()` 前后加 hook。

**优点**：唯一能实现**真正的步内取消与单步超时**；代码最干净；不再依赖 monkey-patch。

**问题**：

| 问题 | 说明 |
|---|---|
| 变成 fork | vendored 副本已固定 `86f5538`，改了就要维护 diff |
| 升级要 merge | 上游改动 `agent.py`/`client.py` 时冲突必然发生（这两文件正是改得最勤的） |
| 与"只读供应商代码"的项目惯例冲突 | M0/M1 一直把 `.ua/vendor/` 当只读依赖 |
| 收益有限 | 只有"步内超时"这一项是 C 补不了的，而它已被"杀进程"覆盖 |

**最小 diff 清单（仅 3 处，先记下不实施）**：

| # | 文件:行 | 改动 | 目的 |
|---|---|---|---|
| D1 | `client.py:51` | `OpenAI(..., timeout=<N>)` | 网络读不再无限阻塞 |
| D2 | `agent.py:104` | `while ... and not self._abort.is_set()` | 步间可取消 |
| D3 | `agent.py:209` / `handler.py:45` | 前置 hook + 后置 hook | 护栏与验证有正式入口 |

**六维评分**：实现难度 2、控制 5、安全 5、恢复 4、耦合 1、维护 1 → **合计 18/30**

---

## 3. 六维对比总表

评分 1-5，5 为最好。"实现难度"一列 5 = 最容易。

| 维度 | A 直接调用 | B 纯子进程 | C Adapter | D 改源码 |
|---|---:|---:|---:|---:|
| 实现难度 | 3 | 4 | 3 | 2 |
| 控制能力 | 1 | 2 | 4 | 5 |
| 安全性（可验证/可拦截） | 1 | 1 | 5 | 5 |
| 异常恢复 | 1 | 4 | 3 | 4 |
| 与上游耦合度（5=最松） | 2 | 5 | 3 | 1 |
| 升级维护成本（5=最低） | 3 | 4 | 3 | 1 |
| **合计** | **11** | **20** | **21** | **18** |

**这张表的读法**：C 与 D 在"控制/安全"上并列最高，D 输在维护成本，B 输在控制与安全，A 全面失分。

但 C 有 3 项 D 有、C 没有的东西吗？只有一项：**步内超时**。而这一项在 C 的"子进程承载"下由 `kill` 覆盖——代价是丢掉上一次的上下文，但换来的是"一定能停下来"。对一台可能弹出支付确认的平板来说，"一定能停"比"能优雅停"重要。

---

## 4. 推荐方案：C 的能力 + B 的承载（记作 **C-in-B**）

### 4.1 一句话

**用 C 的方式接入（`step()` 驱动 + 定点 patch + 设备层重定向），把这段 C 跑在一个专属子进程里（B 的隔离与硬停止），父子之间用本地 TCP 上的 JSON Lines 通信（不碰 stdout）。**

### 4.2 为什么不是纯 C

如果 C 跑在 UA 进程内，K1（依赖）、K4（阻塞）、K5（全局污染）三条全部违反。K4 尤其无解：Python 在 Windows 上无法用信号中断一个阻塞的 socket 读，`async` 也不行（upstream 是同步栈）。

### 4.3 为什么不是纯 B

纯 B 意味着"只调 CLI/脚本、不看中间过程"。但 M2 的核心诉求恰恰是**看见中间过程并干预**（策略拦截 + 动作后验证）。一旦为了看见而自己写 JSON 输出，就已经在做 C 了。所以 B 只能作为**承载方式**，不能作为**能力来源**。

### 4.4 为什么不是 D

D 的收益（步内超时、正式 hook）已被"杀进程 + 单点 patch"覆盖；D 的成本（fork 维护、升级 merge、破坏 `.ua/vendor/` 只读惯例）是长期的。**D 保留为条件触发的后备**：若 M2 Phase 2 实测证明某个 hook 无法在 patch 层实现（最可能是"模型流式输出中途取消"），则按 §2 的 D1-D3 三处 diff 升级，届时会单独提审。

### 4.5 三条不做的事

1. **不重写 Agent Loop**。决策仍由 upstream 的模型 + prompt 完成，我们只做调度、拦截、判定。若自己写"看图→决策"，等于把 9B 视觉模型的 prompt 工程重做一遍，且失去上游迭代红利。
2. **不重写设备层**。设备语义（C1 休眠检测、C3 坐标系、C8 覆盖层）已在 M0/M1 的 `adb.py`/`verify.py` 里编码过一次，不再复制第二份。
3. **不改 `.ua/vendor/` 下任何文件**。

---

## 5. Adapter 接口设计

### 5.1 分层与职责

```
父进程（Universal Agent 侧，工程 .venv，零第三方依赖）
├─ MobileRuntimeClient     ← 只依赖 stdlib（socket/json/subprocess/threading）
└─ TaskManager / StateStore ← 任务生命周期与持久化（M2 后续阶段）

                ── 127.0.0.1:ephemeral，JSON Lines ──

子进程（.ua/venv-autoglm，有 openai/PIL）
└─ adapter_main.py
   ├─ PatchInstaller        ← §5.5 的 P0..P7
   ├─ DeviceBridge          ← 唯一的设备 I/O 出口（钉死项目 adb + serial）
   ├─ PolicyGate            ← 动作级准入（接现有 Policy / DangerLevel）
   ├─ Verifier              ← 复用 M1 verify.py 判定树
   ├─ EventEmitter          ← 事件序列化与发送
   └─ PhoneAgent（upstream 原样）
```

**关键边界**：`PhoneAgent` 是被包的对象，不是被替换的对象。它仍然负责"看图 → 问模型 → 决定动作"。

### 5.2 父进程接口

```python
@dataclass(frozen=True)
class RunSpec:
    run_id: str
    task: str                      # 自然语言任务
    device_serial: str             # "c484ae7" 或 "192.168.191.2:5555"
    max_steps: int = 20
    step_timeout_s: float = 90.0   # 单步软超时（触发告警，不杀）
    run_timeout_s: float = 600.0   # 任务硬超时（到点杀进程）
    allow_packages: tuple[str, ...]    # 空元组 = 只允许白名单，默认拒绝
    deny_actions: tuple[str, ...] = ()  # 额外拒绝的动作名
    success_criteria: dict         # 交给 Verifier 的任务级验收条件
    model: dict                    # base_url / model_name / api_key / max_tokens

class MobileRuntimeClient:
    def start(self, spec: RunSpec) -> "Handle": ...      # 起子进程 + 建连接
    def events(self) -> Iterator[Event]: ...             # 阻塞迭代，带超时
    def send(self, cmd: ControlCmd) -> None: ...         # pause/resume/abort/confirm
    def result(self, timeout: float) -> RunResult: ...   # 阻塞等终态
    def kill(self) -> None: ...                          # 硬停止（幂等）
    def close(self) -> None: ...                         # 释放端口与句柄
```

`RunResult` 五态（与 M1.5 验收用词对齐）：

| 终态 | 含义 | 判据 |
|---|---|---|
| `PASS` | 任务达成 | 模型说完成 **且** `success_criteria` 全部满足 |
| `FAIL` | 动作失败或未达成 | 有动作被判定无效，或 `success_criteria` 不满足 |
| `INCOMPLETE` | 步数/时间耗尽，胜负未知 | 到 `max_steps` 或 `run_timeout_s` |
| `ABORTED` | 外部中止或环境不可用 | 收到 `abort`，或设备休眠/失联（C1） |
| `BLOCKED` | 策略拒绝 | `PolicyGate` 拒绝且不可降级 |

> 刻意**不设** `UNKNOWN` 终态：运行时必须给出一个可执行的结论。拿不准就是 `INCOMPLETE`，它明确表示"没完成"，不会污染下游。

### 5.3 控制命令

| 命令 | 生效时机 | 实现 |
|---|---|---|
| `pause` | 当前步结束后 | 子进程在外层循环里检查标志 |
| `resume` | 立即 | 同上 |
| `abort` | 当前步结束后（优雅）；超 5s 未停则父进程 `kill` | 标志位 + 硬超时兜底 |
| `confirm(yes/no)` | 阻塞中的 `confirmation_callback` 返回 | 回调改为向父进程请求并等待应答 |
| `takeover_done` | 阻塞中的 `takeover_callback` 返回 | 同上 |

**注意**：`pause` 只能保证"不开始下一步"，不能保证"当前步马上停"——因为 `client.py:51` 无超时。这一点必须写进 API 文档，不能对调用方含糊。

### 5.4 事件协议

JSON Lines，一行一事件，字段 `ts` / `run_id` / `step` / `type` / `payload`。

| 事件 | 何时发 | 关键字段 |
|---|---|---|
| `run_started` | 子进程就绪 | `device`, `model`, `patches[]`, `adb_version` |
| `step_started` | 每次 `step()` 前 | `step` |
| `observation` | 抓完屏/前台 | `screenshot_px`, `foreground`, `device_state`, `dump_bytes` |
| `model_response` | 模型返回 | `raw_len`, `thinking_len`, `action_raw`, `elapsed_s`, `attempt` |
| `action_proposed` | 解析出动作 | `action`（dict） |
| `policy_decision` | 策略判定 | `allow`, `rule_id`, `reason`, `danger_level` |
| `action_executed` | 动作送达后 | `sent_ok`, `exit_code`, `argv`（脱敏） |
| `verification` | 判定完成 | `verdict`（pass/fail/no_effect/...）, `evidence`（before/after 指纹、像素差） |
| `step_finished` | 一步收尾 | `step`, `outcome`, `elapsed_s` |
| `heartbeat` | 每 2s | `step`, `phase`（observing/model/acting/verifying） |
| `error` | 任何异常 | `kind`, `message`, `traceback_tail` |
| `run_finished` | 终态 | `result`, `steps`, `reason`, `actions_taken[]` |

**为什么用 TCP 不解析 stdout**：`handler.py:345`、`client.py:112-113`、`agent.py:174-176` 三处无条件 `print`，任何基于 stdout 的协议都会被污染。也不建议重定向 stdout 到文件再 tail（延迟与截断风险高）。

### 5.5 七个 patch（P0-P7，全部进程内，不改文件）

| # | 目标 | 挂点 | 做什么 | 解决 |
|---|---|---|---|---|
| **P0** | adb 可用 | 启动时改 `os.environ["PATH"]`，前置 `.iot/android/platform-tools` | 让四处字面量 `"adb"` 解析到 v37.0.3 | K2/K3 |
| **P0** | 设备单点出口 | `DeviceFactory` 13 方法（`device_factory.py:48-126`） | 写操作前后抓快照，交给 Verifier | ⑤ 全部 |
| **P0** | Type 重定向 | `DeviceFactory.detect_and_set_adb_keyboard` / `clear_text` / `type_text` / `restore_keyboard` | 屏蔽 IME 切换；`type_text` 改走 `input text`（`%s` 转义，M1.5 已验证） | ④ |
| **P1** | 假成功 | `phone_agent.agent.parse_action`（`agent.py:9` 的引用） | 先剥 `<think>/<answer>` 再解析；解析失败**抛出**而非降级为 finish | 4.1 |
| **P1** | 空响应 | `PhoneAgent.model_client`（子类化 `ModelClient`） | 收集 `reasoning_content`；空响应重试 N 次；N 次仍空 → `error` 事件 + `ABORTED` | 4.1/6.11 |
| **P1** | 图片体积 | `MessageBuilder.create_user_message` | 缩到宽 ≤540 JPEG，**保留原 `width/height`**（坐标换算依赖它） | 6.9 |
| **P2** | 策略前置 | `ActionHandler.execute` | 先 `PolicyGate`，拒绝则返回 `ActionResult(False, should_finish=True, "blocked")` | ③ |
| **P2** | 应用映射 | `APP_PACKAGES.setdefault` | 注入 MIUI 包名别名（来自 M1 扫描结果，**不是** Huawei 包名） | 3.7 |
| **P2** | 设备休眠 | 每步开头 | 先 `AdbMobileStore.device_info()`，`asleep/locked` → `error` + `ABORTED`，不进入 `_execute_step` | C1/2.9 |

> P1 的三项、P4 的历史折叠（既有 `run_agent.py` 的 P4）是否必需，取决于所选模型。`run_agent.py` 显示 DashScope 系模型对 `<think>/<answer>` 历史敏感；若 M2 Phase 2 用的是自部署 `autoglm-phone-9b`，可能不需要。**这一点标记为 unknown，实测再定**。

### 5.6 升级防护（不能省的工程细节）

Adapter 依赖 6 个非公开符号。上游一升级就会静默失效，所以子进程启动时**先做符号断言**：

- `phone_agent.agent.parse_action` 可导入且是函数
- `phone_agent.agent.PhoneAgent.step` 存在且签名含 `task`
- `phone_agent.actions.handler.ActionHandler.execute` 签名 `(self, action, screen_width, screen_height)`
- `phone_agent.device_factory.DeviceFactory` 具备 13 个方法名
- `phone_agent.model.client.MessageBuilder.create_user_message` 存在
- `phone_agent.config.apps.APP_PACKAGES` 是 dict 且长度 ≥ 100（防止被改名成别的容器）

任一断言失败 → 直接 `error` 事件 + 退出码 2，报"上游结构变化，需重新校准"。**宁可启动失败，也不要带着错位的 patch 跑起来**——错位的 patch 会产出"看起来成功"的结果，比崩溃更坏。

### 5.7 设备 I/O 的单一出口

**建议**：`DeviceBridge` 内部用 `asyncio` 后台线程桥接 M1 的 `AdbMobileStore`，而不是另写一套同步 adb 封装。

```
DeviceBridge（同步 API，供 upstream 调用）
  └─ 单例后台线程跑一个 event loop
       └─ asyncio.run_coroutine_threadsafe(store.tap(x, y)).result(timeout)
```

理由：设备语义（C1 状态探测、C3 坐标、C8 覆盖层、settle 等待、安全 dump）已经在 `adb.py` 编码过一遍，复制第二份等于把七个陷阱重新踩一遍。

代价与降级：多一个线程与 loop，Windows 上 Proactor loop 创建有开销（毫秒级，可接受）。**若实测不稳**，降级为"`DeviceBridge` 直接调 `adb.exe`（同步）+ 复用 `dump.py`/`verify.py` 纯函数"，并把"两套设备 I/O"作为技术债显式登记，M3 再收口。

---

## 6. 护栏与验证：三层

上游是"决策器 + 投递器"，我们要补的是**策略、判定、留痕**。

### 第一层：动作前（PolicyGate）

```
模型动作 → 归一化为 RuntimeAction → PolicyGate.evaluate()
             ├─ 动作名在白名单？（14 个里禁掉 Note/Call_API/Interact 三个空实现）
             ├─ 目标包在 allow_packages？（Launch 与 Tap 后的前台都要查）
             ├─ 坐标在屏幕内？（0 ≤ x < 2560，0 ≤ y < 1600）
             ├─ 文本含敏感模式？（密码框、验证码、支付金额）
             ├─ 危险语义？（删除/卸载/授权/支付/下单/改系统设置/装 APK/切 IME）
             └─ 是否与上一步重复且界面无变化？
```

- **默认拒绝**：`allow_packages` 为空时不放行任何 `Launch`
- 拒绝的语义是 `should_finish=True` → 任务以 `BLOCKED` 结束，**不是**"跳过这一步继续"（跳过会让模型重试，通常会换个更激进的路径）
- 复用 M0/M1 的 `Policy` / `DangerLevel.WRITE`，不新造一套

### 第二层：执行中（DeviceBridge 观测点）

每次写操作**前**抓一次快照、**后**抓一次快照。快照包括：前台组件、UI 树指纹、截图哈希。

- 抓取放在 `DeviceBridge` 里，因为它是唯一出口，**绕不过去**
- 抓取失败（C1 休眠、C8 覆盖层）→ 不重试超过 4×4s（M1.5 已有抗覆盖层策略），超限则 `ABORTED`

### 第三层：动作后（Verifier，复用 `verify.py`）

| 上游动作 | 判定函数（已有） | 通过条件 |
|---|---|---|
| `Launch` | `verify_launch` | 前台包名 == 目标包 |
| `Tap` | `verify_tap` | 命中控件 + 界面变化（命中却无变化 → `no_effect`） |
| `Type` / `Type_Name` | `verify_text` | 目标文字出现次数增加 |
| `Back` | `verify_back` | 界面变化 |
| `Home` | `verify_home` | 前台为桌面组件 |
| `Swipe` | `verify_swipe` | 内容位移方向与手势一致 |
| `Wait` | 无（只记时长） | 恒 pass，但记 `no_op` |
| `finish` | `success_criteria` | 任务级条件全部满足才 `PASS` |

**判定优先级（这是全设计的核心规则）**：

```
Verifier.verdict  >  ActionResult.success  >  模型自述 message
```

**永远不采信后两者。** 上游 13 个处理器里 12 个恒 `True`，模型自述可能来自假 finish。

### 6.1 假成功七条判据（把 M1.5 的纪律代码化）

| 编号 | 情形 | 判定 |
|---|---|---|
| R1 | `_metadata == "finish"` 且 `message` 为空 | `FAIL`（空响应的假 finish） |
| R2 | 模型说完成，但 `success_criteria` 不满足 | `FAIL`（不采信自述） |
| R3 | `ActionResult.success == True` 但 `verification != pass` | `FAIL`（不信上游） |
| R4 | `pixel_diff == 0` 且 UI 指纹未变 | `FAIL`（M1.5 已定纪律） |
| R5 | 只有 exit code 0，无其他证据 | **不作为任何证据** |
| R6 | 步数或总时长耗尽 | `INCOMPLETE`（不是 PASS/FAIL） |
| R7 | 设备休眠/失联/覆盖层劫持 | `ABORTED`（不是动作失败） |

R6/R7 单独区分很重要：把"环境问题"记成"动作失败"会污染 `device_capabilities.json` 的状态，而那个文件是我们唯一的事实源。

---

## 7. 进程管理

### 7.1 生命周期

```
start()
 ├─ 选解释器：.ua/venv-autoglm/Scripts/python.exe（存在性 + 版本检查）
 ├─ 组环境：PATH=platform-tools + 原 PATH；PYTHONPATH=src + vendor（Windows 风格路径）
 ├─ 父进程开 127.0.0.1 临时端口 → 把端口写进 spec 文件
 ├─ Popen([...adapter_main.py, --spec <tmp.json>], creationflags=NEW_PROCESS_GROUP)
 ├─ 等 run_started（超时 20s；含符号断言结果）
 └─ 进入事件循环

运行中
 ├─ 读事件（socket 带 timeout）
 ├─ 心跳缺失 > 15s → 标记 stalled（不立刻杀，先发 abort）
 ├─ run_timeout_s 到 → abort → 5s 未停 → kill
 └─ 收到 run_finished → 收尾

收尾（必须幂等）
 ├─ 关闭 socket
 ├─ 若进程仍活：terminate → 3s → kill
 ├─ 清理 spec 临时文件
 └─ 落盘 StateStore：run 记录 + 动作日志 + 判定证据
```

### 7.2 为什么是"一任务一进程"

- K5：`device_factory` 与 `APP_PACKAGES` 是模块级全局，同进程多任务会互相污染
- K4：卡死时只能整进程杀；若共享进程，会连带杀掉别的任务
- 代价：每个任务 `.ua/venv-autoglm` 冷启动约 1-2s（import openai/PIL 占大头）——对单任务几十秒的自动化来说可接受
- 若将来需要热池，可做"空闲子进程预热"，但**不要**做"多任务共享一进程"

### 7.3 崩溃恢复的诚实边界

`_context` 只在内存（`agent.py:81`），进程死了上下文就没了，**无法真正续跑**。所以承诺是：

- **不承诺**"从第 N 步继续"
- **承诺**"重启后重新观测 → 重新决策"，并用 `StateStore` 里已执行动作日志判断目标是否已达成（避免重复点击造成二次下单等副作用）

这条要写进 `M2_IMPLEMENTATION_PLAN.md` 的验收标准，避免后续被当作 bug。

---

## 8. 缺陷 → 对策 → 落点（闭环表）

| 审计发现 | 对策 | 落点 |
|---|---|---|
| 4.1 解析失败 → 假 finish | P1 解析整改 + R1/R2 | `PatchInstaller(P1)`、`Verifier` |
| 4.2 未知类型 → 结束任务 | 归一化层把未知类型转 `error` 而非 finish | `PolicyGate` |
| 4.3 `finish` 消息字符串切片 | 不采信 message 文本，只作参考字段 | `Verifier`（R2） |
| 4.4 Type 恒 True + 依赖 ADB Keyboard | P0 Type 重定向 + `verify_text` | `DeviceBridge` + `Verifier` |
| 4.5 截图失败 1080×2400 | 截图失败/黑图 → 中止本步，不进入坐标换算 | `DeviceBridge` |
| 4.6 全局单例 | 一任务一进程 | `adapter_main` |
| 4.7 休眠抛 `ValueError` | 步前 `device_info()` 检查 | `adapter_main` 循环 |
| 4.8 应用名硬映射 | P2 MIUI 别名注入 | `PatchInstaller(P2)` |
| 4.9 无模型超时 | 步级软超时告警 + 任务级 `kill` | 父进程 |
| 4.10 不看 returncode | R5：exit code 不作证据 | `Verifier` |
| 4.11 无连接生命周期、无清理 | 收尾自检 + 清理 `/sdcard/tmp.png` 与孤儿 adb | `adapter_main` 收尾 |
| 4.12 多设备静默失败 | 启动时强制校验 `adb devices` 含目标且唯一 | `adb_env.py` |
| ⑤ 全无验证 | 三层验证 + `verify.py` 复用 | `Verifier` |
| K3 adb 硬编码 | P0 PATH 注入 | 启动时 |

---

## 9. 风险登记

| # | 风险 | 概率 | 影响 | 处置 |
|---|---|---|---|---|
| R-1 | 上游升级导致 patch 错位 | 中 | 高（静默错误结果） | §5.6 符号断言，启动即失败 |
| R-2 | `DeviceBridge` 的 async 桥接在 Windows 不稳 | 低 | 中 | 降级为同步 `adb.exe` + 复用纯函数 |
| R-3 | Type 重定向后 `input text` 中文不可用 | 高 | 中 | 中文保持 unknown；策略层拒绝非 ASCII 输入并报 `BLOCKED` |
| R-4 | 模型仍输出非 ASCII `app` 名 | 中 | 低 | P2 别名 + `Launch` 失败 → `Verify` 判 `no_effect` → FAIL |
| R-5 | 单步卡死在模型读 | 中 | 中 | 任务级 `kill`（丢上下文） |
| R-6 | 一任务一进程的启动开销 | 高 | 低 | 预留预热池（M3） |
| R-7 | 我们在 patch 层重写 `_handle_type` 后与上游语义漂移 | 中 | 中 | 只改路由不改语义（仍"清空→输入"），并在事件里记录实际 argv |

---

## 10. 明确不做

- 不做"多设备同进程并行"
- 不做"接管期间冻结设备"的强一致语义（M3 再议）
- 不做动作回滚/补偿
- 不做中文输入（保持 unknown，等产品决策是否允许装输入法）
- 不做上游 fork（除 §2 D1-D3 条件触发）
- 不做基于 stdout 的协议

---

*本文只给设计与契约，未写实现。所有挂点均标注了上游文件与行号，可在 `M2_SOURCE_AUDIT.md` 对应章节复核。*
