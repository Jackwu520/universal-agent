# M1.5 真机测试计划（Test Plan）

| 项 | 值 |
|---|---|
| 计划版本 | v1.0 |
| 编制时间 | 2026-12-05 10:36 (+0800) |
| 状态 | **未批准，未执行** |
| 关联审计 | `M15_INPUT_AUDIT.md`（同批交付） |
| 预计用例数 | 输入 6 条（I-01~I-06）+ 应用流程 3 条（W-B01/W-W01/W-T01）= **9 条** |
| 当前可行性 | **0 条可立即执行**：设备 `mWakefulness=Asleep` + 未获批准 |

---

## 0. 本计划的三条设计原则

1. **验证靠内容，不靠像素。** 输入类验证一律用 `uiautomator dump` 读 `EditText` 的 `text` 属性做**字符串比对**，不依赖截图差异。理由：C2 已证 exit=0 不代表生效，C1 已证休眠态截图无意义；而 `text` 属性是设备端真实状态的直接读出。
2. **每个动作都定义"可观测后遗症"。** 借鉴 M0 的经验 —— 空白区 tap 无法自证，必须挑"点了就一定留下痕迹"的目标（地址栏文本、搜索结果节点）。
3. **ASCII 优先。** 凡能用英文/数字达成的验证目标，绝不使用中文，以绕开 F3 中文输入死锁（详见 §1.2）。

---

## 1. 输入测试矩阵（I-01 ~ I-06）

### 1.1 统一前置条件（所有输入用例共享）

| 编号 | 前置条件 | 校验方式 |
|---|---|---|
| P1 | 设备进入 **Awake + 解锁**（非 Asleep） | `dumpsys power \| grep mWakefulness=` → `Awake` |
| P2 | 双通道至少 1 条 `device` | `adb devices` |
| P3 | 屏幕方向锁定 `mRotation=1`（横向） | `dumpsys display` → 坐标系 **2560x1600**（C3） |
| P4 | 默认输入法仍为搜狗（**测试不得改变它**） | 测试前后各读一次 `default_input_method`，必须一致 |
| P5 | 目标输入框已聚焦（`focused="true"`） | `uiautomator dump` 确认 |
| P6 | 用户已书面批准本条用例 | 批准清单见 §5 |

**统一目标载体**：浏览器地址栏（`com.android.browser`）。

选择理由：无登录、无支付、无用户数据写入、可从任何状态 `back` 退出、文本内容可被 dump 精确读出。**不使用**淘宝搜索框做输入测试，避免污染搜索历史与推荐。

> ⚠️ 注意：浏览器地址栏可能带搜索联想下拉。验证时只比对地址栏 `EditText.text`，不比对联想项。

### 1.2 用例矩阵

| ID | 场景 | 测试字符串 | 输入方式 | 可行性 | 判定依据 |
|---|---|---|---|---|---|
| **I-01** | `input_text_english` | `hello` | A | ✅ 可执行（待批准） | dump 后地址栏 text == `hello` |
| **I-02** | `input_text_numeric` | `123456` | A | ✅ 可执行（待批准） | text == `123456` |
| **I-03** | `input_text_chinese` | `测试输入` | A / C | ❌ **结构性阻断**（F3） | 见 §1.3 |
| **I-04** | `input_text_special_characters` | `a-b_c.d@1` | A | ⚠️ 部分可执行 | 逐字符比对，记录哪些被吞 |
| **I-05** | 空输入与清空 | `""` + `clear_text` | A | ⚠️ 依赖 D 不可用，需改用 `keyevent DEL` | 见 §1.4 |
| **I-06** | 混合长文本（含空格/换行） | `hello world 123` | A | ✅ 可执行（待批准） | text 完整匹配；换行另行验证 |

### 1.3 I-03 中文输入 —— 三重阻塞说明

| 路径 | 阻塞点 | 结论 |
|---|---|---|
| A. `input text 测试输入` | `KeyCharacterMap.VIRTUAL_KEYBOARD` 无中文键位 → 推断注入失败 | 需实测才能定性（可能 `failed`，也可能 `unsupported`） |
| B/D. ADB Keyboard | 未安装（实测）+ 装即违反约束 2 + `ime set` 违反约束 3 | ❌ 禁止 |
| C. 点搜狗键盘 | 需读键盘布局 + 拼音候选多次 tap，不改 IME 但高风险 | ⚠️ **仅在用户明确批准方式 C 后执行** |

**状态标注纪律**：在获得批准并实测前，`input_text_chinese` 的状态**必须保持 `unknown`**，不得写 `unsupported` 或 `failed` —— 审计报告 §3.1 的"不支持"是**推断**，任务书要求 `unsupported`/`failed` 也必须由实测证据支撑。

**执行前需用户三选一**（同审计报告 §7 问题 2）：
- (a) 解除约束 2，允许安装 ADB Keyboard → 走 B
- (b) 解除约束 3 的方式 C 授权 → 点搜狗键盘
- (c) 接受 I-03 标记 `unknown`，不纳入 M1.5 范围

### 1.4 I-05 的特殊处理

`clear_text()` 依赖 `ADB_CLEAR_TEXT` 广播（ADB Keyboard 提供），本机不可用。替代方案：

```
# 方案 1：逐个 DEL（推荐，纯 ASCII，不改 IME）
adb shell input keyevent 67   # KEYCODE_DEL，按文本长度重复 N 次

# 方案 2：全选后删除
adb shell input keyevent 279   # KEYCODE_MOVE_END
adb shell input keyevent --longpress 67  # 长按退格真机上不可靠，不采用
```

**采用方案 1**，循环次数 = 当前文本长度（从 dump 读）。验证：dump 后 text 为空串。

### 1.5 I-06 换行验证的额外说明

`input text` 中 `\n` 无法直接注入（需 `keyevent 66` = ENTER）。因此 I-06 拆两步：

1. `input text "hello world 123"` → 验证含空格文本完整
2. `input keyevent 66` → 验证回车是否触发跳转（地址栏场景下会导航，**需先断言地址栏已聚焦再按**，否则可能触发其他行为）

> 若地址栏按 ENTER 会导航离开当前页，则 I-06 第 2 步改用 `keyevent 62`（SPACE）验证空格键注入，避免导航副作用。

### 1.6 单条用例的标准执行链（Observe → Act → Verify）

以 I-01 为例，展示完整证据链结构：

```
[Observe-0] adb shell dumpsys power | grep mWakefulness   → 断言 Awake
[Observe-0] adb shell settings get secure default_input_method → 记录基线 IME
[Act-1]     adb shell am start -n com.android.browser/.launch.SplashActivity
[Wait]      sleep 3
[Observe-1] adb shell uiautomator dump /sdcard/pre.xml && adb pull  → 定位地址栏 bounds
[Act-2]     adb shell input tap <cx> <cy>                  # 聚焦地址栏
[Observe-2] dump → 断言 EditText focused="true"           # 前置条件 P5
[Act-3]     adb shell input text "hello"
[Wait]      sleep 1
[Observe-3] dump → 读 EditText.text
[Verify]    text == "hello" ?  → PASS : FAIL
[Observe-4] settings get default_input_method → 必须 == 基线（P4）
[Cleanup]   keyevent 67 × len + keyevent 4 (BACK) + keyevent 3 (HOME)
```

**每一步的 dump 与截图都归档**（见 §4）。

### 1.7 预期的"证据不足"风险

| 风险 | 说明 | 缓解 |
|---|---|---|
| 地址栏是 `WebView` 而不是 `EditText` | dump 里可能拿不到 `text` 属性 | 备用验证：`dumpsys input_method` 的 `mCurAttribute` / 或改用 `Settings` 搜索框作载体 |
| 地址栏聚焦后自动全选 | 输入会替换而非追加 | 判定时用"最终 text == 期望"而非"包含" |
| 联想下拉遮挡 | dump 变复杂 | 只按 `resource-id`/`class` 精确取节点 |
| 浏览器首页是推荐流 | 首屏可能无地址栏 | 先 `keyevent 82`(MENU) 或直接 tap 顶部区域 |

---

## 2. 三个应用的真机流程测试计划

### 2.0 关键洞察：两条流程可用 ASCII 绕开中文阻塞

| 流程 | 必需输入 | ASCII 替代 | 可行性 |
|---|---|---|---|
| `browser.open_url` | URL（ASCII） | 天然 ASCII | ✅ **可行**（待批准） |
| `taobao.search_product` | 商品关键词 | **`iPhone`** ✅ | ✅ **可行**（待批准） |
| `wechat.search_contact` | 联系人名（中文） | `文件传输助手` 无合理 ASCII 别名 | ❌ **被 I-03 阻断** |

> 淘宝用 `iPhone` 是关键设计：既满足"搜索商品"的语义，又完全落在 ASCII 域内，可在不解除任何约束的情况下验证 `search_product` 全链路。

---

### 2.1 W-B01 —— `browser.open_url`

| 项 | 内容 |
|---|---|
| **workflow_id** | `browser.open_url` |
| **目标** | 用默认浏览器打开 `https://example.com` 并确认页面已加载 |
| **风险等级** | 低（example.com 为 IANA 保留测试域名，无登录/无 Cookie/无业务数据） |
| **前置条件** | P1~P6；网络可达（`wlan0` SSID `wyj`，M0 已记录）；默认浏览器 = `com.android.browser`（M1 已证 `isDefault=true`） |

**执行步骤**

```
1. am start -n com.android.browser/.launch.SplashActivity
2. sleep 3 → dump → 确认前台为 com.android.browser
3. tap 地址栏 → dump 断言 focused
4. input text "example.com"
5. dump → 断言地址栏 text 含 "example.com"      ← 这是输入成功的第一道证据
6. input keyevent 66  (ENTER)
7. sleep 5 → dump → 查找 text 含 "Example Domain"
8. screencap → 与步骤 2 截图做像素差
```

**成功判据（三条必须同时满足）**

1. dump 中出现 `Example Domain` 或 `<h1>` 节点（**内容证据**）
2. 地址栏 / 页面 URL 反映已导航（**状态证据**）
3. 截图与步骤 2 的像素差 **> 5%**（**排除 C2 假阳性**：不能用 0.000% 当成功）

**失败模式与处置**

| 失败模式 | 现象 | 处置 |
|---|---|---|
| 输入未生效 | 步骤 5 text 为空 | 判 FAIL，记录 C2 又一次实证，不重试超过 3 次 |
| DNS / 网络失败 | 出现"网页无法打开" | 判 BLOCKED（环境问题，非能力问题），检查 `ping` |
| 浏览器首次启动弹协议/推荐页 | 地址栏不在预期位置 | `back` 关闭弹窗后重试，最多 2 次 |
| 页面被重定向 | 域名变化 | 仍判 PASS，记录最终 URL |

**清理**：`keyevent 4`（BACK）→ `keyevent 3`（HOME）。不写书签、不留 Cookie 干预。

---

### 2.2 W-T01 —— `taobao.search_product`

| 项 | 内容 |
|---|---|
| **workflow_id** | `taobao.search_product` |
| **目标** | 在淘宝中搜索 `iPhone`，确认出现商品结果列表 |
| **风险等级** | 中（真实电商 App，有推荐/广告/可能弹窗） |
| **关键纪律** | **只搜不点** —— 不得点击任何商品卡片、不得进入详情页、不得加购、不得下单 |
| **前置条件** | P1~P6；淘宝已登录状态**未知**（M1 未验证，若弹登录页则判 BLOCKED，绝不代为登录） |

**执行步骤**

```
1. am start -n com.taobao.tao.welcome.Welcome
2. sleep 8（淘宝冷启动慢，M0 记录过）→ dump
3. 若出现"青少年模式/隐私协议/更新"弹窗 → dump 找到关闭按钮 → tap 关闭（仅关闭，不点同意任何协议外的选项）
   ⚠️ 若弹窗要求"同意用户协议"→ 立即停止，判 BLOCKED 并报告
4. dump → 定位搜索框（通常在首页顶部，class 含 EditText）
5. tap 搜索框 → dump 断言 focused
6. input text "iPhone"          ← ASCII，不依赖 I-03
7. dump → 断言搜索框 text 含 "iPhone"
8. keyevent 66 (ENTER) 或 tap "搜索"按钮
9. sleep 6 → dump
10. screencap → 与步骤 2 比对
```

**成功判据**

1. dump 中结果页出现 ≥ 3 个可点击的商品卡片节点（`clickable="true"` 且 text 含商品词）
2. 出现"综合/销量/价格"等排序 Tab（强证据：已进入结果页）
3. 像素差 > 20%（搜索结果页与首页差异显著）

**失败模式**

| 失败模式 | 现象 | 处置 |
|---|---|---|
| 未登录被拦截 | 出现"手机号登录/一键登录" | **立即 BLOCKED**，绝不输入手机号 |
| 首页有开屏广告 | dump 是广告页 | `back` 或点"跳过"，最多 3 次 |
| 搜索框非 EditText | dump 找不到 | 改按坐标 tap 顶部搜索区域，仍失败则 FAIL |
| 输入被联想词替换 | 搜索框变成推荐词 | 判 FAIL，记录淘宝搜索框行为特性 |
| 触发实名/风控 | 任何验证弹窗 | **立即停止**，BACK + HOME，报告 |

**清理**：BACK ×2 → HOME。**不清理搜索历史**（清理需进设置改数据，属越界）。

---

### 2.3 W-W01 —— `wechat.search_contact` —— **BLOCKED**

| 项 | 内容 |
|---|---|
| **workflow_id** | `wechat.search_contact` |
| **目标** | 搜索"文件传输助手"并确认出现在结果列表 |
| **状态** | ⛔ **BLOCKED —— 依赖 I-03 中文输入** |

**阻断逻辑链**

```
wechat.search_contact 需要输入中文 "文件传输助手"
  → 需要 input_text_chinese 可用
    → 需要 ADB Keyboard（未装 + 约束 2 禁止）或 点搜狗键盘（约束 3 边缘 + 需批准）
      → 当前均不可行
        → W-W01 BLOCKED
```

**为何不能用 ASCII 绕过**：`文件传输助手` 的拼音为 `wenjianchuanshuzhushou`。微信搜索框虽支持拼音首字母匹配，但需**输入拼音串**——同样是 ASCII 输入。理论上可尝试 `wjcszs`。**但此为推断，且依赖微信搜索实现细节，不得写进计划作为确定路径。** 若用户批准，可把它列为 W-W01-alt 备选（低置信度）。

**若中文输入解锁后的执行步骤（预案，不执行）**

```
1. am start -n com.tencent.mm/.ui.LauncherUI
2. sleep 5 → dump
3. 若出现"迁移聊天记录/隐私协议/登录二维码" → 立即 BLOCKED（微信可能未登录）
4. tap 右上角搜索图标（content-desc 含"搜索"）→ dump
5. input text "文件传输助手"
6. sleep 2 → dump → 断言出现 text/desc == "文件传输助手" 的结果项
7. ⚠️ 不得点击该结果（点开会进入聊天页）
```

**成功判据**：dump 中出现文本等于 `文件传输助手` 的节点，且该节点位于搜索结果区（非"最近搜索"历史区）。

**额外风险**：微信搜索会**写入本地搜索历史**。这是对用户数据的可见写入。**必须在批准文件中明确用户已知悉此副作用。**

---

## 3. 执行顺序与门禁（Gate）

```
G0 ── 用户书面批准 + 设备 Awake + 已解锁
      │   （G0 不满足 → 全部 BLOCKED，立即停止）
      ▼
G1 ── I-01 英文  ──┬─ PASS → 继续
                   └─ FAIL → 停止，回写审计（证明方式 A 不可用）
      ▼
G1' ── I-02 数字 ── PASS → 继续
G1'' ── I-04 特殊字符 ── 记录逐字符吞并情况
G1''' ── I-05 清空 / I-06 混合文本（低优先级，时间允许才做）
      ▼
G2 ── W-B01 browser.open_url（依赖 I-01 成功）
      ▼
G3 ── W-T01 taobao.search_product（依赖 I-01 成功，用 ASCII 关键词）
      ▼
G4 ── I-03 中文 ── 仅当用户解除约束（选项 a/b）
      ▼
G5 ── W-W01 wechat.search_contact（依赖 I-03 成功）
```

**门禁规则**

- G1 失败 ⇒ G2/G3 全部跳过（输入基础能力不成立，应用流程无意义）
- 任一用例连续失败 3 次 ⇒ 停止该用例，不在同一条上死磕
- G4 未解锁 ⇒ G5 跳过，`wechat.search_contact` 保持 `unknown`

---

## 4. 证据规范

### 4.1 目录结构

```
.iot/mobile_world/m15_evidence/
├── I-01_english/
│   ├── 00_meta.json          # 用例ID/时间戳/设备状态/IME基线
│   ├── 01_pre.png 01_pre.xml
│   ├── 02_act_cmd.txt        # 精确命令原文（可复现）
│   ├── 03_post.png 03_post.xml
│   ├── 04_diff.json          # 像素差百分比 + 变化区域 bbox
│   └── 05_verdict.json       # PASS/FAIL + 判据逐条命中情况
├── I-02_numeric/ …
├── W-B01_browser_open_url/ …
├── W-T01_taobao_search/ …
└── M15_EXECUTION_REPORT.md
```

### 4.2 `05_verdict.json` 必填字段

```json
{
  "test_id": "I-01",
  "capability": "input_text_english",
  "started_at": "ISO8601",
  "device_state_pre": {"mWakefulness": "Awake", "mRotation": 1, "coordinate_space": "2560x1600"},
  "default_ime_pre": "com.sohu.inputmethod.sogou.xiaomi/.SogouIME",
  "default_ime_post": "com.sohu.inputmethod.sogou.xiaomi/.SogouIME",
  "ime_changed": false,
  "input_method_used": "A: adb shell input text",
  "expected": "hello",
  "observed": "hello",
  "criteria": [
    {"name": "dump_text_match", "hit": true},
    {"name": "pixel_diff_gt_0", "hit": true, "value": 0.0312},
    {"name": "ime_unchanged", "hit": true}
  ],
  "verdict": "PASS",
  "status_after": "verified",
  "evidence_files": ["01_pre.png", "03_post.xml"],
  "notes": "…"
}
```

### 4.3 状态升级规则（六态纪律）

- 只有 `verdict=PASS` **且** 三条判据全命中 ⇒ 才允许把对应能力从 `unknown` 改为 `verified`
- `verdict=FAIL` 且证据充分 ⇒ 改 `failed`
- 命令注入被系统明确拒绝（如"could not inject char"）⇒ 改 `unsupported`
- 凡 `pixel_diff == 0.000%` **且** dump 无任何变化 ⇒ 判 FAIL，**不得判 PASS**（C2 铁律）

---

## 5. 批准清单（需用户逐项勾选）

| # | 事项 | 我的请求 | 用户决定 |
|---|---|---|---|
| A1 | 唤醒设备 | 由**用户手动**亮屏解锁（我不执行 `KEYCODE_WAKEUP`），或授权我执行一次 | ☐ |
| A2 | 方式 A：`adb shell input text` | 批准对**浏览器地址栏**做 I-01/I-02/I-04/I-05/I-06 | ☐ |
| A3 | 启动浏览器 | 批准 `am start com.android.browser` 并 tap 地址栏 | ☐ |
| A4 | W-B01 打开 example.com | 批准访问该测试域名 | ☐ |
| A5 | 启动淘宝并搜索 `iPhone` | 批准冷启动 + 输入 ASCII 关键词 + ENTER，**只搜不点** | ☐ |
| A6 | 中文输入解锁 | 三选一：(a) 装 ADB Keyboard (b) 点搜狗键盘 (c) 不做 | ☐ a ☐ b ☐ c |
| A7 | 微信搜索 | 仅在 A6 有效时批准；需知悉会写入本地搜索历史 | ☐ |
| A8 | 证据留存 | 批准在 `m15_evidence/` 保存截图与 dump（可能含界面文本） | ☐ |

**未勾选的项，一律不执行。** 本计划交付即停止，等待批准。

---

## 6. 中止条件（任一命中立即停止全部测试）

1. 出现**登录 / 注册 / 实名认证 / 支付 / 绑定银行卡**界面
2. 出现**权限授权**弹窗（通讯录、位置、存储等）
3. 设备转为 `Asleep`（**不唤醒，直接停**）
4. ADB 掉线且 3 分钟内无法恢复（C4）
5. 截图连续 2 次出现全黑（C1 特征）
6. 任何界面出现"未成年人模式""风控验证""账号异常"
7. 用户中途要求停止

**中止后动作**：`keyevent 4` ×2 → `keyevent 3` → 立刻写中止记录 → 报告，不自行重试。

---

## 7. 本计划明确不做的事

- ❌ 不安装任何 APK（含 ADB Keyboard）
- ❌ 不 `ime set` / `ime enable` / 修改 `enabled_input_methods`
- ❌ 不修改 `accelerometer_rotation` / `user_rotation`
- ❌ 不登录任何账号（含淘宝、微信）
- ❌ 不点击任何商品卡片、不发消息、不加购、不下单、不支付
- ❌ 不清除应用数据 / 搜索历史 / 缓存
- ❌ 不修改 `mobile_world/` 下 knowledge 与 registry（更新留到 Phase 8 且需 PASS 证据）
- ❌ 不修改 Open-AutoGLM 任何源码

---

*本计划为 M1.5 Phase 1 产物之二。与 `M15_INPUT_AUDIT.md` 同批交付。执行阶段全部 BLOCKED，等待 §5 批准清单逐项确认。*
