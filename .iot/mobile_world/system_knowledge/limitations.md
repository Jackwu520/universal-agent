# system_knowledge / limitations

> 本文件是**手写事实源**，不由脚本渲染。记录的是"这台设备允许你怎么做、会怎么骗你"。
> 关联：`device_capabilities.json`（设备级能力手写源）、`README.md`（分层说明）、`DEVICE_CAPABILITIES.md`（派生视图）、`../../../device_profile/DEVICE_INIT_REPORT.md`（M0 只读上游）。

---

## 编号约定

| 编号 | 来源 | 主题 |
|---|---|---|
| C1 | M0 实测 | 休眠态采集"成功但接近空" |
| C2 | M0 实测 + M1.5 扩展 | `exit=0` 假成功；在 `input text` 场景下表现为**参数截断** |
| C3 | M0 实测 | 坐标系 2560x1600 ≠ `wm size` 1600x2560 |
| C4 | M0/M1/M1.5 实测 | 双 ADB server 互相顶掉 |
| C6 | M1.5 实测 | 空 EditText 的 `text` 返回 hint |
| C7 | M1.5 实测 | MIUI `com.android.settings/.Settings` 落到锁屏设置子页 |
| C8 | M1.5 实测 | 充电动画全屏覆盖层劫持 `uiautomator dump` 与截图 |
| A1 | `.ua/autoglm/run_agent.py` 实测 | 截图原样上传 → 端点 500 / 空流 |
| A2 | 上游源码 + 实测 | `</answer>` 被算进动作 → 解析失败 → 假成功 |
| A3 | 上游源码 + 实测 | `reasoning_content` 被丢弃 → 空响应 → 假成功 |
| A4 | 实测（`gui-plus`） | 带标签的 assistant 历史 → 500，或模型原样复读 |
| A5 | 实测 | 应用名映射缺中文键 → App not found |

> **编号分层**：`C*` 是**设备与 ADB 层**的事实；`A*` 是**上游 Open-AutoGLM 与模型端点层**的事实。两层不得互相外推。

> **编号校正**：`M15_EXECUTION_REPORT.md` 曾把「空格必须写 `%s`」单独记为 C5。它与 C2 是同一个根因（命令返回成功但结果不符预期）在同一场景下的具体形态，本文件将其统一收进 **C2**，不再保留 C5 编号，避免两套编号并存。

---

## C2：ADB 文本输入参数截断

**这是本轮最重要的限制。**

### 实测事实

| 命令 | 实测 EditText.text | 长度 | 结论 |
|---|---|---|---|
| `input text "hello world"` | `hello` | 5 | ❌ 空格后的内容全部丢失 |
| `input text "hello%sworld"` | `hello world` | 11（第 6 位 `0x20`） | ✅ 完整 |

### 机制

三层转义，任何一层写错都会静默截断：

```
本地 shell 去引号
  → adb 把参数用空格重新拼成远端命令字符串
    → 远端 sh 再按空格切分成 argv
      → input text 只取第一个参数
        → KeyCharacterMap 把字符映射成 KeyEvent
```

`input text "hello world"` 在链路中变成远端命令 `input text hello world`，`input text` 只消费 `hello`，`world` 被丢弃。**全过程 `exit=0`。**

### 规则

1. **空格必须写 `%s`**：`input text "hello%sworld"`。
2. **`exit=0` 不代表文本完整输入**。这是 C2 原始定义（"命令成功 ≠ 操作生效"）在文本输入场景的具体表现。
3. **后续所有输入必须通过实际文本读取验证** —— 用 `uiautomator dump` 读 `EditText.text` 做**全字符串精确比对**，不能只看返回码，不能用"包含期望子串"代替。
4. **含 shell 元字符（`&` `;` `|` `<` `>` `$` 反引号）的字符串**，在远端 shell 层也会被解析。必须为远端 shell 单独加引号，例如把整条远端命令写成 `input text 'A&B-123'`，而不是 `input text "A&B-123"`（后者本地去引号后远端会把 `&` 当后台运算符）。
5. **含 `%` 的字符串不得用 `%s` 的结论去推断**。`%` 是转义引导符，其单独行为必须独立实测（见 `input_text_special_characters`）。

### 证据

- `.iot/mobile_world/m15_evidence/I-04_space/03_post_literal.xml`（失败形态）
- `.iot/mobile_world/m15_evidence/I-04_space/03_post_escaped.xml`（成功形态）
- 上游注释互证：`tests/test_mobile_adb.py:630`（工程根 tests/，不在 vendored 副本内） → `"100%",  # % 在 input text 里有特殊含义`

---

## C6：EditText hint 混淆

### 实测事实

Settings 搜索页在**完全空白**时，`uiautomator dump` 读到的 `android:id/search_src_text`：

```xml
<class=android.widget.EditText>
  resource-id = android:id/search_src_text
  text        = '搜索…'
  focused     = true
```

`text` 属性返回的是 **hint 占位符**，不是空字符串 `""`。

### 规则

1. **不能把 hint 当作实际输入内容**。看到 `text='搜索…'` 是"空"，不是"用户输入了『搜索…』"。
2. **判断输入框初始状态必须区分 text 与 hint**。本项目的做法是：把该输入框的 hint 字符串显式登记为常量，判据写成 `text == HINT` 而不是 `text == ""`。
3. **判"输入框是否被污染"**时，基准是 `text == hint`；判"输入是否成功"时，基准是 `text == 期望串`，两者不能混用同一个比较。
4. 若某输入框 hint 与用户期望输入恰好同形（例如期望输入"搜索"），必须先清空再输入，并在报告中说明该歧义。

### 证据

- `.iot/mobile_world/m15_evidence/I-01_english/00_probe_search.xml`
- `.iot/mobile_world/m15_evidence/I-02_numeric/01_pre.xml`

---

## C7：MIUI 设置入口

### 实测事实

| 命令 | 实际落到 | 风险 |
|---|---|---|
| `am start -n com.android.settings/.Settings` | `com.android.settings/.SubSettings`，页面为**「锁屏设置」** | 页面上全是「抬起亮屏」「双击亮屏与息屏」「锁屏来通知时亮屏」等**会改变系统行为**的开关 |
| `am start -a com.android.settings.action.SETTINGS_SEARCH` | `com.android.settings.intelligence/...search.SearchActivity` | 纯搜索页，只有一个搜索框 + 联想列表，**无任何设置开关** |
| `com.android.settings/.MainSettings` | 设置首页（M0 `raw/launcher.txt` 记录的启动 Activity） | 首页有设置项列表，需精确点击 |

### 规则

1. **禁止根据 Activity 名称直接推断页面功能**。`.Settings` 这个名字看起来像首页，实际落到锁屏设置子页。
2. 本项目的输入测试载体**固定使用** `com.android.settings.action.SETTINGS_SEARCH`，不用 `.Settings`。
3. 进入任何设置类页面后，**先 dump 确认页面内容再决定是否点击**；页面含开关类控件时，只允许点击搜索框，其余一律不点。
4. 需要设置首页时，用 M0 已记录的 `com.android.settings/.MainSettings`，不要猜。

### 证据

- `.iot/mobile_world/m15_evidence/I-01_english/00_probe_settings.xml`（误入锁屏设置页时的完整 dump）

---

## C8：充电动画全屏覆盖层劫持采集

### 实测事实

I-05-01 输入 `test@example.com` 后立即采集，得到：

| 指标 | 正常态 | 本例 |
|---|---|---|
| `uiautomator dump` 大小 | 8620 字节、23 个节点 | **5079 字节、1 个节点** |
| dump 中唯一文本 | `search_src_text = 'test@example.com'` | `com.android.systemui` 的 **`快速充电`** |
| 截图大小 | 344925 字节 | 472612 字节 |
| 像素差 | 1.3% 左右 | **99.6684%**（全屏变化） |

而 `mCurrentFocus` 始终是 `SearchActivity` —— **应用窗口没变，是上面叠了一层 SystemUI 的全屏充电动画**。

`dumpsys battery` 显示 `AC powered: true, level: 17`。设备正在充电，且电量低，触发了 MIUI 的充电动画。

### 为什么危险

1. **`uiautomator dump` 只返回最顶层窗口**。覆盖层存在时，dump 里完全没有应用节点，`search_src_text` 找不到 —— 会被误判成"输入框消失/应用崩溃"。
2. **像素差会给出 99.67% 的假阳性**，看起来像"界面剧烈变化"，实际与操作无关。
3. 两者都不会报错，`exit` 全是 0。

这与 C1（休眠态空壳）不同：C1 是**数据变空**，C8 是**数据被另一层替换**。C8 更隐蔽，因为 dump 非空、截图非黑。

### 规则

1. **输入后采集若找不到目标节点，先怀疑覆盖层，不要先怀疑操作失败**。重试采集（间隔 3~4 秒）通常即可恢复。
2. **判据里必须以"能否定位到目标节点"为先决条件**。定位不到就不判 PASS/FAIL，标为证据无效并重采。
3. **充电中的设备做真机测试要预期此问题**。本项目采用的重试策略：最多 4 次、每次间隔 4 秒，一旦采到目标节点即停。
4. **污染样本必须保留**，不要删。I-05-01 的污染 dump 存为 `03_post.xml`，干净重采存为 `03_post_retry.xml`，两者都在证据目录里。

### 证据

- `.iot/mobile_world/m15_evidence/I-05-01_at_dot/03_post.xml`（被覆盖层污染的 dump）
- `.iot/mobile_world/m15_evidence/I-05-01_at_dot/03_post_retry.xml`（重采后的干净 dump）

---

## C1：休眠态采集"成功但接近空"

- `mWakefulness=Asleep` 时 `screencap` 返回约 **19838 字节**近全黑图、`uiautomator dump` 返回约 **1129 字节**空壳 XML，**两者 `exit` 均为 0**。
- 亮屏态同界面为 2687832 字节 / 25406 字节。
- **规则**：任何采集前先读 `mWakefulness`；休眠态的一切截图/UI 证据链无效，不得据此判 PASS 或 FAIL。
- **规则**：不得为"让测试能跑"而自动唤醒设备。

## C3：坐标系是 2560x1600 而非 `wm size` 的 1600x2560

- `wm size` 返回自然竖屏 `1600x2560`，但 `mRotation=1` 时实际坐标系为 **2560x1600**，app 区 2560x1564。
- **规则**：所有坐标按 `dumpsys window displays` 的 `cur=` 值算，用 `wm size` 原值横向会溢出。

## C4：双 ADB server 互相顶掉

- 项目内 adb（37.0.3）与雷电 adb（34.0.4）共用 5037 端口，任一方启动会 kill 对方 server。
- 累计发生：M0 3 次、M1 1 次、M1.5 2 次（合计 **6 次**）。
- **规则**：每次真机任务前必须 `adb devices` 双通道自检；掉线只需 `adb connect <ip>:5555` 恢复，不要重启设备。

---

## A 系列：上游 Open-AutoGLM 与模型端点

> 来源：`.ua/autoglm/run_agent.py`（439 行；不改上游源码，全部补丁只在本进程内生效）的实测记录。
> `C*` 讲的是**这台设备**；`A*` 讲的是**上游代码与模型端点**。两者不得互相外推。
> 交叉实证：`OPEN_AUTOGLM_REAL_DEVICE_EVALUATION.md`（真机评测）、`OPEN_AUTOGLM_MODEL_INTEGRATION.md`（模型适配）。

### A0 先解开两处此前的记录冲突

| 冲突 | 曾有 A 说 | 曾有 B 说 | 用证据得到的结论 |
|---|---|---|---|
| 6 次真机成功用的是哪个模型 | `qwen3.5-omni-plus` | `run_agent.py` 注释提到 DashScope `gui-plus` | **6 次全部是 `qwen3.5-omni-plus`**。脚本默认值 `MODEL="gui-plus"`，正式运行时由 `AUTOGLM_MODEL` 环境变量覆盖；`last_run.json` 的 `model` 字段即 `qwen3.5-omni-plus`。`gui-plus` 只出现在**候选模型筛选**与**补丁开发阶段**。 |
| 通用模型 + 官方提示词会不会空输出 | 会，且等于静默假成功 | 7 步 29s / 5 步 16s 正常跑完 | **两者都成立，但属于「不同模型 × 不同补丁集」**。`qwen3-vl-plus` 对官方 `<think/><answer/>` 格式 prompt **一律空输出**（截到前 100 字仍空，而空 prompt 有输出）→ `agent.py:190-195` 兜底 `finish("")` → 假成功。`qwen3.5-omni-plus` 配 P1/P2/P5 则 6 次全通过。 |

**外推边界**：`gui-plus` / `qwen3-vl-plus` 上的失败结论，不得用于推断 `qwen3.5-omni-plus` 的行为，反之亦然。

> **设备身份提醒（重要）**：以上 Open-AutoGLM 验证全部在**华为 nova 5 Pro / SEA-AL10 / `6HJ4C19925002902` / Android 10 / 1080x2340** 上完成（`OPEN_AUTOGLM_REAL_DEVICE_EVALUATION.md:4`）。本知识库 `C1`/`C3`/`C7` 的真机证据来自**另一台 MIUI 机型、2560x1600**。两台的包名体系（`com.huawei.*` vs MIUI）、分辨率、坐标系都不同，**任何一条实测结论都不可跨设备直接复用**。

### A1：截图原样上传 → 端点 500 或空流

**实测事实**：上游 `screenshot.py` 把设备原始 PNG 原样 base64（1080x2340，约 3.8 MB）发给模型；DashScope compatible-mode 端点返回 **HTTP 500 或空流**。缩到宽 540 / JPEG q75 后恢复正常。

**陷阱**：缩图会破坏坐标换算。上游用 `element/1000 * screen_width` 算真实坐标，若把 `Screenshot.width` 改成 540，坐标会整体缩小一倍，点哪都偏。`run_agent.py:107-112` 的写法是 `width=w, height=h`（**缩放前**的值）配缩放后的 base64。

**规则**

1. 「送给模型的像素尺寸」与「用于坐标换算的逻辑尺寸」必须分开传递，不得共用一个字段。
2. 截图降采样后，逻辑尺寸必须保留原图值。
3. 端点返回 500 或空流时，先怀疑请求体积，再怀疑模型能力。

**证据**：`run_agent.py:5-7`、`:98-115`；`last_run.json` 的 `shot_max_w=540`。

### A2：闭合标签被算进动作 → SyntaxError → 假成功

**实测事实**：模型把推理放 `reasoning_content`，`content` 只有 `<answer>do(...)</answer>`。上游 `_parse_response` 规则 2 在 `do(action=` 处切开，把结尾的 `</answer>` 一并算进动作字符串 → `ast.parse` 抛 `SyntaxError` → 落到 `agent.py:190-195` 的兜底 `finish(message=response.action)` → **「我不理解」变成「我做完了」**。

**规则**

1. 解析动作前先剥掉 `<think/>` `<answer/>` 标签，再按动作标记切分。
2. `finish` 的消息必须非空；**空消息的 `finish` 一律判失败**（`run_agent.py:394-398` 的 `aborted="empty_response_finish"`）。

**性质**：**结构性缺陷，与模型无关**。任何在动作表达式外包一层标签的模型都会触发。

**证据**：`run_agent.py:9-12`、`:122-131`、`:134-147`。

### A3：`reasoning_content` 被丢弃 → 空响应 → 假成功

**实测事实**：上游 `ModelClient` 只取 `delta.content`，`reasoning_content` 全部丢弃。对把答案放推理通道的模型，`content` 为空 → 空响应 → 兜底 `finish` → 假成功。

**规则**

1. 流式解析必须同时收集 `content` 与 `reasoning_content`，后者还要兼容 `delta.model_extra` 通道（`run_agent.py:175-179`）。
2. **空 `content` 必须重试**，不能直接返回空响应；`run_agent.py` 的 `EMPTY_RETRY` 默认 2。
3. 重试耗尽仍空 → 明确报「模型空响应」，不得转成任何形式的成功。

**性质**：上游客户端结构性缺陷，但**只在「把答案放推理通道」的模型上显现**。

**证据**：`run_agent.py:14-16`、`:150-219`。

### A4：带标签的 assistant 历史 → 端点 500，或模型原样复读

**实测事实（`gui-plus`）**：`agent.py:222` 把 assistant 历史拼成 `<think/>{thinking}<answer>{action}</answer>`。DashScope `gui-plus` **只要 `</think` 与 `<answer>do(..)` 同时出现就稳定 HTTP 500**（复现 2 次），单独出现任一都是 200。因此**从第 2 轮起必然失败**，流式下表现为「静默空响应」。

反过来，只发动作表达式的 assistant 历史，模型会**原样复读**（实测连续 15 步一字不差）。

**当时的解法**：不发任何 assistant 消息，把已执行动作以**文本**记入最后一条 user 消息（`run_agent.py:249-287`），既保记忆又不触发复读。

**适用边界（重要）**：任务一 #4 用「最小补丁集（仅解析+别名）」在 omni 上 7 步 30.6 s 通过（`OPEN_AUTOGLM_REAL_DEVICE_EVALUATION.md:214`）→ **A4 是 `gui-plus` 特有，`qwen3.5-omni-plus` 不需要**。

**unknown（不作规则使用）**

- 「最小补丁集」的确切构成文档未定义。`run_agent.py` 中 P1（截图缩放）与 P3（追踪客户端）是模块级无条件生效，该次运行是否真的关掉了它们，**现有证据无法确认**。
- 「标签即使只出现在 **user** 文本里也会让端点返回空」（`run_agent.py:290-295` 注释）只有单点观察，未做分组对照。

**证据**：`run_agent.py:18-26`、`:249-308`；`OPEN_AUTOGLM_REAL_DEVICE_EVALUATION.md:209-216`。

### A5：应用名映射缺中文键 → App not found

**实测事实**：上游 `config/apps.py` 共 168 条映射，其中 118 条是英文键；系统应用只注册英文名（`"Settings"`），没有「设置」。中文 prompt 下模型输出 `app="设置"` → 直接 `App not found`。

**规则**

1. 中文 prompt 必须配中文别名表；别名**只应在内存里补**（`APP_PACKAGES.setdefault`），不改上游文件。
2. 别名表必须与本机实际包名一致，**不能照抄**。`run_agent.py:224-244` 的 18 条别名几乎全是 `com.huawei.*`（华为机型）；本知识库的设备是 MIUI，同名应用包名不同，直接复用会启动失败或启错应用。
3. 应用启动的**唯一可信输入是包名**（`worlds/mobile` 侧用 `PACKAGE_PATTERN` 校验）；中文名只能作为「模型输出 → 包名」的映射结果，不能直接当参数传。

**性质**：结构性缺陷，与模型无关（只是中文 prompt 让它更容易暴露）。

**证据**：`run_agent.py:27-30`、`:224-246`。

### A 系列性质速查

| 编号 | 性质 | 是否随模型变化 |
|---|---|---|
| A1 | 端点请求体积限制 | 是，端点侧策略 |
| A2 | 上游解析缺陷 | 否，结构性 |
| A3 | 上游客户端缺陷 | 是，仅对走 reasoning 通道的模型显现 |
| A4 | 端点对请求格式的约束 | 是，`gui-plus` 特有 |
| A5 | 上游映射表缺失 | 否，结构性 |

**一句话**：A2、A5 换任何模型都要处理；A1、A3、A4 只在特定端点或特定模型上出现，**不得当作通用结论**。

---

## 输入法相关的结构性限制

| 事实 | 实测值 | 结论 |
|---|---|---|
| 默认输入法 | `com.sohu.inputmethod.sogou.xiaomi/.SogouIME` | 搜狗，未变 |
| 启用输入法 | 百度 / 讯飞 / 搜狗，共 3 个 | **未安装 ADB Keyboard** |
| `ime list -s` 是否含 adbkeyboard | 否 | 上游 Open-AutoGLM 自检必然 FAILED |
| 上游 `type_text` 唯一实现 | `am broadcast -a ADB_INPUT_B64` | 依赖上述不存在的组件 |

**结论**：`adb shell input text` 与 Open-AutoGLM `type_text` 是**两条互不相通的路径**，前者不需要输入法，后者唯一依赖输入法。二者状态不得互相继承。

---

## 本阶段明确未解除的限制

- 不安装 APK（含 ADB Keyboard）
- 不修改默认输入法或输入法配置
- 不修改任何系统设置
- 不点击搜索结果、不提交搜索
- 不自动唤醒、不自动解锁
- 不进入 Browser / 淘宝 / 微信工作流

以上任一项若需解除，必须单独申请并由用户书面批准。
