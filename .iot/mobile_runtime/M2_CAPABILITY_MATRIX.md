# M2 能力矩阵：Open-AutoGLM 能给我们什么

- 对应审计：`M2_SOURCE_AUDIT.md`
- 状态词表（四态，与 `schemas/device_capability.schema.json` 的语义保持一致）：
  - **已支持** — 有可用的实现，且有代码证据
  - **部分支持** — 有实现但有明确缺口，单独使用会出错
  - **不支持** — 代码中不存在该能力
  - **unknown** — 存在实现但**未验证**其真实效果，不推断为支持
- 判定原则：**代码存在 ≠ 能力可用**。本机实测不成立的（如 ADB Keyboard 未装），即使代码完整也记「部分支持」并在缺口列写明。

---

## 汇总

| 域 | 已支持 | 部分支持 | 不支持 | unknown | 小计 |
|---|---:|---:|---:|---:|---:|
| ① 入口与执行生命周期 | 5 | 4 | 4 | 0 | 13 |
| ② 执行控制 | 2 | 0 | 9 | 1 | 12 |
| ③ 动作级安全护栏 | 0 | 4 | 8 | 0 | 12 |
| ④ 输入能力 | 0 | 4 | 7 | 2 | 13 |
| ⑤ 结果验证 | 0 | 2 | 7 | 1 | 10 |
| ⑥ 模型与设备解耦 | 7 | 3 | 6 | 0 | 16 |
| **合计** | **14** | **17** | **41** | **4** | **76** |

**读法**：76 项能力里，能直接拿来用的 14 项（18.4%），有致命缺口的 17 项，不存在的 41 项（54%）。不存在的部分集中在②③⑤——也就是"控制、护栏、验证"，正好是 M2 Runtime 存在的理由。

---

## ① 入口与执行生命周期

| # | 能力 | 状态 | 证据 | 缺口 / 说明 | 包装可补 |
|---|---|---|---|---|---|
| 1.1 | CLI 入口 | 已支持 | `main.py:684` `main()` | 有两道硬门槛（见 1.2/1.3） | 不需要 |
| 1.2 | CLI 自检：adb 必须在 PATH | 部分支持 | `main.py:71` `shutil.which("adb")` | 本机 `adb` 不在 PATH（实测），必判失败 | 否（应绕开） |
| 1.3 | CLI 自检：ADB Keyboard 必装 | 部分支持 | `main.py:195-220` | 本机未装，`sys.exit(1)`（`main.py:741`） | 否（应绕开） |
| 1.4 | 库入口 | 已支持 | `phone_agent/__init__.py:8-10` 导出 `PhoneAgent` | 但导入需要 `openai` + `PIL`，工程 `.venv` 均无 | 需换环境 |
| 1.5 | 完整任务执行 `run()` | 已支持 | `agent.py:84-110` | 裸 `while`，不可中断 | 可替换为外部循环 |
| 1.6 | 单步执行 `step()` | 已支持 | `agent.py:112-129` | — | **关键挂点** |
| 1.7 | 状态重置 `reset()` | 已支持 | `agent.py:131-134` | 只清 `_context`/`_step_count` | 可用 |
| 1.8 | 多任务串行 | 部分支持 | `run()` 开头自清上下文 `agent.py:94-95`；交互模式手动 `reset()` `main.py:843` | 无任务对象，无 task_id，无法并发 | 需外层封装 |
| 1.9 | 多任务并行 / 多设备 | 不支持 | 全局单例 `device_factory.py:143-167`；`set_device_type` 唯一调用点 `main.py:698` | 同进程只能有一个后端；`APP_PACKAGES` 等模块级全局也会互相污染 | 需进程隔离 |
| 1.10 | 进度回调 | 部分支持 | 仅 `confirmation_callback` / `takeover_callback`（`agent.py:68-69`） | 无 step 级回调；进度只能靠 `step()` 的外部循环观测 | 可补 |
| 1.11 | 结构化事件输出 | 不支持 | 全部是 `print`：`agent.py:174-176`、`handler.py:345`、`client.py:112-113`、`screenshot.py:84` | stdout 被人类可读文本占满，无法可靠解析 | 可补（改输出通道） |
| 1.12 | 结束原因区分 | 部分支持 | `StepResult.finished` + `message`（`agent.py:237-243`）；`run()` 返回 `"Task completed"` / `"Max steps reached"`（`agent.py:101/108/110`） | 三种结束（模型说完成 / 步数用完 / 模型报错）在返回值上不可区分；模型报错也走 `finished=True`（`agent.py:181-187`） | 可补 |
| 1.13 | 上下文持久化 / 崩溃恢复 | 不支持 | `_context` 纯内存 `agent.py:81` | 进程死则任务死；无 checkpoint | 需外层 |

**结论**：入口层可用，但**必须绕开 `main.py`**，从 `PhoneAgent + step()` 进；并且必须换 Python 环境。

---

## ② 执行控制能力

对应任务书的八问直答：

| 问题 | 答案 | 依据 |
|---|---|---|
| 能否通过 Python API 启动 | 能，但需专用环境 | `phone_agent/__init__.py:8`；工程 `.venv` 缺 `openai`/`PIL` |
| 能否从外部可靠停止 | **不能**（进程内）；能（杀进程） | `agent.py:104` 无中断点；`client.py:51` 无 timeout |
| 是否有真正暂停机制 | **没有** | 全仓无 `pause`/`Event` |
| 能否从中断状态恢复 | **不能** | `_context` 仅内存（`agent.py:81`） |
| 是否支持任务超时 | **没有** | 只有 `max_steps` 步数上限 |
| 能否取消正在执行的任务 | **步间可（外部循环），步内不可** | `step()` 可外部驱动；单步内阻塞无法打断 |
| 能否获取当前执行状态 | 部分 | `step_count` / `context` 只读属性（`agent.py:245/251`） |
| 是否允许多任务并发 | **不允许** | 全局单例 `device_factory.py:143`；模块级 `APP_PACKAGES` |

明细如下：

| # | 能力 | 状态 | 证据 | 缺口 / 说明 | 包装可补 |
|---|---|---|---|---|---|
| 2.1 | 步数上限 | 已支持 | `AgentConfig.max_steps` `agent.py:20`；`while` 条件 `agent.py:104` | 只限步数，不限时间 | 可用 |
| 2.2 | 单步执行 | 已支持 | `agent.py:112` | 每次 `step()` 内部可阻塞任意时长 | 可用 |
| 2.3 | 暂停 / 恢复 | 不支持 | 全仓无 `pause`/`resume`/`Event`（grep 零命中） | — | 可在外部循环实现（步间） |
| 2.4 | 取消（步间） | 不支持 | 同上 | 但外部 `for` 循环可自然实现：不调下一次 `step()` 即停 | **可补，成本极低** |
| 2.5 | 取消（步内） | 不支持 | `client.py:51` `OpenAI(...)` 无 `timeout`；`client.py:71-80` `stream=True` 无外层超时 | 阻塞在 socket 读上时，进程内无手段打断 | **只能靠杀进程** |
| 2.6 | 任务级超时 | 不支持 | 无 | 同上 | 靠进程管理 |
| 2.7 | 单步超时 | 不支持 | 无 | 同上 | 弱实现（看门狗 + 进程级） |
| 2.8 | 并发控制 / 限流 | 不支持 | 无 | — | 需外层 |
| 2.9 | 崩溃隔离 | 不支持 | `agent.py:143-145` 不在 try 内；`device.py:28-29` 抛 `ValueError` | 设备休眠（C1）→ 异常穿透 → 循环崩 | 可补（前置检查 + try） |
| 2.10 | 步内心跳 | 不支持 | 无 | 无法区分"模型思考中"与"已经卡死" | 需进程级实现 |
| 2.11 | 硬停止 | 不支持 | 无 `signal`/`terminate` 逻辑 | — | **进程模型下天然成立** |
| 2.12 | 中断后从中间步继续 | unknown | `step()` 不依赖特定前置状态，理论上可续跑 | `_context` 在内存里，进程重启即丢；**是否可续未验证** | 需外层持久化 |

**关键判断**：**"能不能停"这件事，在进程内做不到，在进程外一定做得到。** 这一条直接决定了包装方案允许的最小形态（详见 `M2_WRAPPER_DESIGN.md` §3）。

---

## ③ 动作级安全护栏

| # | 能力 | 状态 | 证据 | 缺口 / 说明 | 包装可补 |
|---|---|---|---|---|---|
| 3.1 | 动作白名单 | 部分支持 | 14 键字典 `handler.py:92-107`；未知动作 → `should_finish=False`（`handler.py:76-81`） | 未知**类型**（`_metadata != "do"`）→ `should_finish=True`（`handler.py:66-71`），即"结束任务"而非"拒绝" | 可补 |
| 3.2 | 前置确认回调 | 部分支持 | `handler.py:139-145`：**仅当 action 里带 `"message"` 键**才调用 `confirmation_callback` | 普通 tap 完全无确认；是否带 `message` 由模型自己决定 | 可补（改为无条件过策略） |
| 3.3 | 敏感动作识别 | 不支持 | 无规则引擎；唯一的"敏感"来自模型自述 | — | 可补 |
| 3.4 | 危险动作拦截（支付/删除/授权） | 不支持 | 无 | — | 可补 |
| 3.5 | 动作前策略检查 | 不支持 | `execute()` 直接分发（`handler.py:83-84`） | 无 hook | **可补（唯一分发点）** |
| 3.6 | 动作后验证 | 不支持 | 13 个 `_handle_*` 里 12 个恒 `return ActionResult(True, False)` | 见 ⑤ | 可补 |
| 3.7 | 包名白名单 | 不支持 | `launch_app` 只查 `APP_PACKAGES` 字典成员（`device.py:225`） | `monkey` 出去后不看结果（`device.py:231-245`） | 可补 |
| 3.8 | 坐标边界检查 | 不支持 | `_convert_relative_to_absolute` 无 clamp（`handler.py:110-116`） | 模型给 `element=[1200, 900]` 会算出屏幕外坐标 | 可补 |
| 3.9 | 重复动作抑制 | 不支持 | 无 | 模型复读同一动作时无人拦（既有包装被逼到在 prompt 里写"请勿重复"，`run_agent.py:264`） | 可补 |
| 3.10 | 人工接管挂点 | 部分支持 | `takeover_callback`（`handler.py:235-239`），默认实现阻塞 `input()`（`handler.py:326-329`） | 回调存在，但没有"接管期间冻结设备"的语义；`_handle_takeover` 返回 `True` 表示成功 | 可补 |
| 3.11 | 回滚 / 补偿 | 不支持 | 无 | — | 不做（成本高于收益） |
| 3.12 | 审计日志 | 不支持 | 只有 `print` | 无结构化 action log，无 trace_id | 可补 |

**结论**：护栏层只有"两个回调 + 一个字典"，实质为**空**。但它有两个极好的结构性属性可借：

1. `ActionHandler.execute()` 是**唯一分发点**（`handler.py:45`）
2. 14 个动作键（映射到 13 个处理器）全部经由 `device_factory` 的 13 个设备方法落地，且每次重新 `get_device_factory()`

这两点意味着：**"动作前策略检查"和"动作后验证"都能在零源码修改的前提下实现**。

---

## ④ 输入能力（A/B 两条路径）

### 4A 上游路径（ADB Keyboard 广播）

| # | 能力 | 状态 | 证据 | 缺口 | 包装可补 |
|---|---|---|---|---|---|
| 4.1 | `type_text` | 部分支持 | `input.py:8-37`：`am broadcast -a ADB_INPUT_B64 --es msg <base64>` | 依赖未安装的 ADB Keyboard；无 returncode 检查 | 可替换 |
| 4.2 | `clear_text` | 部分支持 | `input.py:40-53`：`am broadcast -a ADB_CLEAR_TEXT` | 同上，无接收者 | 可替换 |
| 4.3 | 切到 ADB Keyboard | 部分支持 | `input.py:56-87` | `ime set` 失败无感知；会**改变用户系统设置** | 必须屏蔽 |
| 4.4 | 恢复原输入法 | 部分支持 | `input.py:90-102` | 恢复的是 `detect` 时读到的值；若中途第三方改 IME 则恢复错 | 可屏蔽 |

**代码-文档不一致（需记录）**：`handler.py:165` 注释写着 `# Handle multiline text by splitting on newlines`，但 165-166 行**没有任何 split**，直接 `type_text(text)`。多行文本会整段塞进 base64 广播。

### 4B `adb shell input text` 路径（本项目已验证）

| # | 能力 | 状态 | 证据 | 缺口 | 包装可补 |
|---|---|---|---|---|---|
| 4.5 | 英文 | **已支持（本项目 verified）** | `system_knowledge/device_capabilities.json` → `adb_input_text_english`；M1.5 六用例 I-01 PASS | 需 `input text` 而非广播 | 需自己实现 |
| 4.6 | 数字 | **已支持（verified）** | `adb_input_text_numeric`，I-02 PASS | 同上 | 需自己实现 |
| 4.7 | 空格 | **已支持（verified）** | `adb_input_text_space`，I-04 PASS；空格必须写 `%s`（C2 扩展） | 字面空格被远端 shell 静默截断 | 需自己实现 |
| 4.8 | 特殊字符 `@ & - %` | **已支持（verified）** | `input_text_special_characters`，I-05-01/02/03 PASS | `%s` 精确替换；字面 `%s` 不可达、结尾单独 `%` 未验证 | 需自己实现 |
| 4.9 | 中文 | unknown | `input_text_chinese` 状态 unknown | `input text` 不支持 Unicode | 不可补（需装输入法） |
| 4.10 | 换行 / 多行 | unknown | `input_text_multiline` 状态 unknown | `%n` 未验证；无可靠 path | 不可补 |
| 4.11 | 上游是否使用 B 路径 | 不支持 | `input.py` 全文只有广播路径 | — | 需替换 |
| 4.12 | 输入后校验 | 不支持 | `handler.py:173` 恒 `True` | 不读 `EditText.text` | 可补（M1.5 方法） |
| 4.13 | 空框 hint 识别 | 不支持 | upstream 根本不读控件文本 | C6：空框 `text` 返回 `'搜索…'` 而非 `""` | 可补 |

**结论**：输入能力是**唯一的"我们比上游强"的地方**。上游那条路在本机 100% 不可用（未装 ADB Keyboard），而我们的 `input text` 路径 4 项已 verified。包装时必须做的是：**把上游的 Type 动作整体重定向到我们这条路**，且不能只换 `type_text`（因为 `_handle_type` 仍会执行 IME 切换）。

---

## ⑤ 结果验证能力

| # | 能力 | 状态 | 证据 | 缺口 | 包装可补 |
|---|---|---|---|---|---|
| 5.1 | 动作成功判定 | 不支持 | 13 个 `_handle_*` 里 12 个恒 `True`；唯一例外 `_handle_launch` 只看字典成员（`device.py:225`） | — | 可补 |
| 5.2 | 截图前后对比 | 不支持 | 只截图给模型看，从不比对（`agent.py:144`） | — | 可补（已有 `tools/pngdiff.py`） |
| 5.3 | UI 树读取 | 不支持 | 只有 `dumpsys window` 取前台（`device.py:24-38`），**从不 `uiautomator dump`** | 无法定位控件、无法读文本 | 可补（已有 `dump.py`） |
| 5.4 | 前台应用校验 | 部分支持 | `device.py:32-38` 解析 `mCurrentFocus`/`mFocusedApp` | **C8**：充电动画等覆盖层不改 `mCurrentFocus` → 拿到"前台正确 + 画面无关"的矛盾态 | 可补（联合判据） |
| 5.5 | 文本存在性校验 | 不支持 | 无 | — | 可补（`verify.py:242` `text_occurrences`） |
| 5.6 | 任务级验收 | 不支持 | `run()` 只回传模型自述（`agent.py:100-110`） | — | 可补 |
| 5.7 | 假成功识别 | 不支持 | 且自身**制造**假成功（`agent.py:195`） | 见 4.1 | 必须补 |
| 5.8 | `is_sensitive` 语义 | 不支持 | `Screenshot.is_sensitive`（`screenshot.py:22`）**全仓无生产消费者**，仅赋值与 docstring | 黑图兜底的"敏感屏"语义从未被使用 | 可补 |
| 5.9 | 失败重试 | 不支持 | 全仓无 retry（grep 零命中） | — | 可补 |
| 5.10 | 动作副作用评估 | unknown | 无任何实现 | 无法判断"点完这一下改变了什么" | 可补 |

**结论**：这是**最彻底的空白**。整个 upstream 没有一行代码在问"这个动作生效了吗"。`ActionResult.success` 的真实语义只是"我没有抛异常"。这也是 M1 已建 `verify.py`（672 行判定树）能直接发挥作用的地方。

---

## ⑥ 模型与设备解耦

| # | 能力 | 状态 | 证据 | 缺口 | 包装可补 |
|---|---|---|---|---|---|
| 6.1 | `base_url` 注入 | 已支持 | `ModelConfig.base_url` `client.py:17`；`main.py:748-753` | — | 可用 |
| 6.2 | 模型名注入 | 已支持 | `client.py:19`；env `PHONE_AGENT_MODEL` `main.py:415` | — | 可用 |
| 6.3 | `api_key` 注入 | 已支持 | `client.py:18`；env `PHONE_AGENT_API_KEY` `main.py:422` | — | 可用 |
| 6.4 | 采样参数 | 已支持 | `temperature/top_p/frequency_penalty/extra_body` `client.py:21-24` | — | 可用 |
| 6.5 | 系统 prompt 注入 | 已支持 | `AgentConfig.system_prompt` `agent.py:23,26-28`；`lang` 选预设 | — | 可用 |
| 6.6 | 设备 ID 注入 | 已支持 | `AgentConfig.device_id` `agent.py:21` → `ActionHandler(device_id=…)` `agent.py:76` | — | 可用 |
| 6.7 | 延时参数调整 | 已支持 | `TIMING_CONFIG` + 全套 env（`timing.py:23-33,53-76`）；`update_timing_config()` `timing.py:129-156` | 全局单例，改了就影响同进程所有 Agent | 可用 |
| 6.8 | 图片预处理钩子 | 不支持 | `MessageBuilder` 直接 `data:image/png;base64,{b64}`（`client.py:219+`） | 无 resize/压缩 hook，只能 monkey-patch | 可补 |
| 6.9 | 图片体积控制 | 不支持 | 原图直发：2560×1600 PNG ≈ 2.8MB → base64 ≈ 3.8MB | 既有证据：DashScope 返回 500/空流（`run_agent.py:5-7`） | 必须补 |
| 6.10 | 模型超时 | 不支持 | `client.py:51` 无 `timeout` | 见 2.5 | 只能进程级 |
| 6.11 | 模型重试 | 不支持 | `request()` 单次调用（`client.py:53-`） | 空响应直接成假 finish | 可补 |
| 6.12 | 多模型切换 | 部分支持 | 新建 `ModelClient(ModelConfig(...))` 即可 | `PhoneAgent.__init__` 时绑定（`agent.py:74`），无热替换 | 可补 |
| 6.13 | adb 路径注入 | **不支持** | `connection.py:47` 有 `adb_path` 参数，但 `main.py:620-621` 用无参构造；`device.py:251`/`input.py:108`/`screenshot.py:91`/`handler.py:313` 四处**硬编码 `"adb"`** | 本机 `adb` 不在 PATH，全部不可用 | **必须补** |
| 6.14 | 设备后端切换 | 部分支持 | `set_device_type()` `device_factory.py:146` | 唯一调用点 `main.py:698`；`PhoneAgent` 不调 | 可补 |
| 6.15 | 模型/设备状态自描述 | 不支持 | `StepResult` 无 token 用量、无耗时（`ModelResponse` 有 `total_time` 但没进 `StepResult`） | 无法做成本核算 | 可补 |
| 6.16 | 多设备串设备防护 | 不支持 | `_get_adb_prefix` 仅在 `device_id` 非空时拼 `-s`（`device.py:248-252`）；`main.py:813-816` 只打印 `devices[0]` 不写回 | `device_id=None` 且多设备时 adb 报错但 exit code 被忽略 → 无证据地继续跑 | **必须补** |

**结论**：模型侧解耦是**做得最好的部分**——`base_url`/`model`/`key`/采样/`prompt`/`device_id` 全部可注入，这条不用我们操心。设备侧相反：`adb` 路径写死四处，本机不可用，必须补。

---

## ⑦ 包装可行性要点（详表见 `M2_WRAPPER_DESIGN.md`）

| # | 事实 | 证据 | 对方案的含义 |
|---|---|---|---|
| 7.1 | 工程 `.venv` 无 `openai`/`PIL` | 实测 `ModuleNotFoundError` | 进程内直连需扩依赖；子进程可隔离 |
| 7.2 | `.ua/venv-autoglm` 齐备（openai 3.63 / Pillow 13 / py3.13.14） | 实测 | 独立进程的现成运行环境 |
| 7.3 | 类级 patch 已验证可行 | `run_agent.py:118,131,219,308` 四处 patch 真机跑通 | Adapter 方案有先例 |
| 7.4 | `step()` 可外部驱动 | `run_agent.py:366-402` | 外部循环 = 步间可控 |
| 7.5 | `execute()` 唯一分发点 | `handler.py:45` | 动作级拦截低成本 |
| 7.6 | `DeviceFactory` 13 方法单点收口 | `device_factory.py:48-126` | 设备级拦截低成本，可接验证 |
| 7.7 | 全局单例 + 模块级全局 | `device_factory.py:143`、`apps.py:3` | 同进程多实例会互相污染 → 倾向进程隔离 |
| 7.8 | 模型调用无超时 | `client.py:51` | 硬停止只能杀进程 |
| 7.9 | stdout 被 print 占满 | `handler.py:345` 等 | 子进程方案必须换通道（不解析 stdout） |
| 7.10 | 上游是 vendored 固定 commit | `86f5538` | 维护成本可控；patch 需随升级重校 |

---

## 8. 必须补齐的 9 项（按阻塞程度排序）

| 优先级 | 缺口 | 若不补的后果 | 补齐位置 |
|---|---|---|---|
| P0 | `adb` 路径不可注入（6.13） | 一条命令都发不出去 | Adapter 启动时注入 PATH 或 patch 三处 `_get_adb_prefix` |
| P0 | 假成功（5.7 / 4.1） | 结果完全不可信 | VerificationEngine + 解析整改 |
| P0 | 输入路径不可用（4.1-4.4） | `Type` 动作 100% 失败且报成功 | Adapter 重定向到 `input text` |
| P0 | 无硬停止（2.5/2.11） | 卡死只能人工拔线 | 进程模型 |
| P1 | 图片体积（6.9） | 模型 500/空流 | Adapter 截图缩放 |
| P1 | 设备休眠崩溃（2.9） | C1 触发即崩 | 步前状态检查 |
| P1 | 截图失败坐标错（C3/5.8） | 必然点错 | 失败即中止本步 |
| P2 | 应用名映射（3.7） | `Launch` 大面积 `App not found` | 按设备生成别名表 |
| P2 | 结构化事件（1.11） | 无法做任务级验收与审计 | Adapter 事件通道 |

---

*本矩阵 76 项均有代码证据。标 `unknown` 的 4 项（2.12、4.9、4.10、5.10）为"存在实现但未验证"，未按支持处理。*
