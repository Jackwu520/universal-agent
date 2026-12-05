# M1 验收报告：Mobile World App Knowledge

- **阶段**：M1 - App Knowledge
- **执行日期**：2026-12-05 10:00 ~ 10:15（CST）
- **设备**：`xiaomi-nabu-c484ae7`（小米平板 5，Android 11 / API 30 / MIUI 13）
- **结论**：**8 项验收标准全部 PASS**（其中 M1-07 有一处必须披露的设备状态变化，已取证说明与本阶段无关），数据校验 **42 项全部通过**。

---

## 1. 验收总表

| 编号 | 验收内容 | 结果 | 关键证据 |
|---|---|---|---|
| M1-01 | M0 数据复用，不破坏原始数据 | **PASS** | M0 目录 29 个文件零改动，`find -newermt 09:30` 结果为空 |
| M1-02 | App Registry 应用信息有来源 | **PASS** | 3 个应用的 name/version/versionCode/launchable 与 M0 逐字段比对一致；launch_activity 在 `raw/launcher.txt` 命中 |
| M1-03 | 每个试点应用有独立知识目录 | **PASS** | 3 个目录 × 7 个文件 = 21 个文件 |
| M1-04 | 未验证内容不会被标记 verified | **PASS** | 21 条能力 / 6 条流程中 verified = **0**；校验器强制拦截 |
| M1-05 | JSON 数据可校验 | **PASS** | 5 个 Schema + 42 项校验全通过 |
| M1-06 | 查询接口能读应用、能力、工作流 | **PASS** | `MobileWorldKnowledge` 13 个只读方法，CLI 实测 |
| M1-07 | 没有擅自改变设备状态 | **PASS（含披露）** | 本阶段仅执行只读命令；设备在 M1 开始前 8 分钟已由物理电源键休眠 |
| M1-08 | 现有执行链路未被修改 | **PASS** | `.ua/` 下 10:00 之后无任何文件改动（最近均为 12-04） |

---

## 2. 逐项论证

### M1-01 M0 数据复用，不破坏原始数据 → PASS

**没有重写、没有移动、没有删除任何 M0 文件。**

```
find .iot/device_profile -type f -newermt "2026-12-05 09:30"   →  空
```

M0 全部 29 个文件的时间戳仍停留在 `09:14 ~ 09:29`（M0 生成时段）。M1 只**读**了其中 5 个：

| 被读取的 M0 文件 | 用途 | 读取方式 |
|---|---|---|
| `device_profile.json` | 应用清单 / 设备信息 / 能力矩阵 / 陷阱 | `json.load` |
| `raw/launcher.txt` | `launch_activity` 派生 | 文本正则 |
| `labels.json` | APK 绝对路径、名称解析来源 | `json.load` |
| `raw/dumpsys_package.txt` | 交叉核对 | `grep` |
| `apps_part.json` | **未使用**（审计发现 F5：与主产物重复，只认 `device_profile.json`） | — |

### M1-02 App Registry 应用信息有来源 → PASS

`app_registry/apps.json` 的每个字段都能追到上游：

| 应用 | display_name | package | version | versionCode | launchable | launch_activity（M0 命中） |
|---|---|---|---|---|---|---|
| taobao | 淘宝 | `com.taobao.taobao` | 10.50.0 | 731 | true | `com.taobao.tao.welcome.Welcome` |
| wechat | 微信 | `com.tencent.mm` | 8.0.66 | 2980 | true | `com.tencent.mm.ui.LauncherUI` |
| browser | 浏览器 | `com.android.browser` | 14.6.74 | 200610600 | true | `com.android.browser.launch.SplashActivity` |

校验器逐字段与 M0 比对（`m0.name` / `m0.version_name` / `m0.version_code` / `m0.launchable`），全部 PASS。

**没有用包名推测应用名**：`display_name` 直接来自 M0，而 M0 的名称本身是从 APK 的 ARSC 资源解析出来的（`name_source` 字段记录了是 `arsc:resolve` 还是 `manifest:literal`）。

**一处易错点已处理**：M0 `launcher.txt` 里微信的组件写作 `com.tencent.mm/.ui.LauncherUI`（相对类名简写），知识库写全名 `com.tencent.mm.ui.LauncherUI`。校验器做了简写展开后再比对，否则会误判为"证据中找不到"。

### M1-03 每个试点应用有独立知识目录 → PASS

三个应用都装了，没有 `unavailable` 情况：

```
apps/taobao/   knowledge.json  static_manifest.json  app_profile.md
               capabilities.md  workflows.md  limitations.md  verification.json
apps/wechat/   同上
apps/browser/  同上
```

**浏览器识别没有被假定为 Chrome**：

- 该机 **未安装 Chrome**（M0 的 350 条清单里没有 `com.android.chrome`）。
- 默认浏览器经系统意图解析确认为 `com.android.browser/.BrowserActivity`，`isDefault=true`，且该查询**只返回 1 个** activity。
- 另一款已安装的 `com.tencent.mtt`（QQ浏览器 19.1.5.5085）**没有**注册为 http VIEW 处理器 —— 这条事实记在 `devices.json.browsers_detected`，并注明"这不等于它不能浏览网页"。

### M1-04 未验证内容不会被标记 verified → PASS

| 层级 | verified | discovered | unknown | 合计 |
|---|---:|---:|---:|---:|
| 应用能力 | **0** | 16 | 5 | 21 |
| 应用流程 | **0** | 0 | 6 | 6 |
| 设备能力（M0，另一层） | 11 | — | 11 | 22 |

三道防线确保这条标准不靠自觉：

1. **Schema 层**：`status` 是枚举，`verified_at` 允许 `null`，但没有任何字段能凭空填出证据。
2. **校验层**：`m1-04` 检查项扫描所有能力与流程，发现 `status=verified` 直接 FAIL；`time-consistency` 检查项要求"非 verified 的项其时间戳必须为 null"。
3. **渲染层**：`capabilities.md` 顶部固定写入"本阶段不允许出现 verified"。

`discovered` 的判定也被收紧 —— 必须同时满足"存在可指名的组件或系统级解析结果"且"证据落盘"。因此：

- `taobao.add_to_cart` → `unknown`（加购按钮在详情页内部，manifest 无法定位）
- `taobao.view_product_detail` → `unknown`（465 个 activity 中未命中语义明确的 detail 组件，不凭类名猜）
- `wechat.mini_program` → `unknown`（manifest 中没有语义明确的小程序入口）

### M1-05 JSON 数据可校验 → PASS

本机**没有 `jsonschema` 库**（`import jsonschema` → ModuleNotFoundError），因此实现了一个只覆盖本工程所用关键字的校验器（`tools/validate.py`，约 340 行），支持 `type / required / properties / additionalProperties / enum / items / minItems / pattern / minimum / maxLength / uniqueItems`，**不解析 `$ref` 与组合关键字**（够用，且行为可审计）。

```
$ python tools/validate.py
检查项 42，通过 42，失败 0
```

42 项覆盖 6 类：

| 类别 | 数量 | 说明 |
|---|---:|---|
| Schema 校验 | 15 | apps.json ×1、profile 投影 ×3、capabilities ×3、workflows ×3、verification ×3、devices 结构 ×2 |
| 文件齐备 | 3 | 每个 app 7 个文件 |
| M0 一致性 | 6 | 每应用 3~4 项字段比对 |
| 可信度纪律 | 6 | 无 verified + 时间戳自洽 |
| 结构自洽 | 9 | capability_id 唯一、verification 与 capabilities 对齐、证据可追溯 |
| 汇总一致性 | 3 | registry 计数、scope 指向 M0 |

### M1-06 查询接口能读应用、能力、工作流 → PASS

`mobile_world_knowledge.py` 的 `MobileWorldKnowledge` 类，13 个只读方法：

```
list_apps / get_app_profile / get_capabilities / get_workflows / get_workflow
get_verification / search_capabilities / get_device / get_known_traps
get_device_capabilities / is_installed / stats
```

实测（`python mobile_world_knowledge.py demo`）回答任务书的示例问题：

```
[1] 淘宝 是否安装: 是 版本 10.50.0 ；微信 是 8.0.66
[2] 淘宝已知能力: search_product discovered(3条证据) / add_to_cart unknown(0条) …8 条
[3] 淘宝搜索流程: status=unknown steps=6 ；成功条件「结果页出现与关键词相关的商品列表」
[4] 微信: search_contact discovered ；send_message discovered
[5] 真机验证: 应用能力 0/21，工作流 0/6（设备级 11 项属另一层）
[6] 可能需授权: order_search ← 已登录账号且存在订单
[7] 已知陷阱: C1 休眠态黑图 / C2 exit=0 / C3 坐标系 / C4 双 ADB
```

**只读保证**：类中不存在任何 `save` / `update` / `mark_verified` / `write` 方法。知识变更只能改 `knowledge.json` → 重跑 `build_knowledge.py` → 过 `validate.py`。

### M1-07 没有擅自改变设备状态 → PASS（含披露）

M1 期间对设备执行的全部命令，逐条列在此处备核：

| 命令 | 次数 | 性质 |
|---|---:|---|
| `adb devices -l` | 3 | 查询 |
| `adb connect 192.168.191.2:5555` | 1 | 恢复无线通道（见下方披露） |
| `cmd package resolve-activity` | 2 | **只读意图解析，不启动界面** |
| `cmd package query-activities` | 2 | 查询 |
| `adb exec-out unzip -p <apk> AndroidManifest.xml` | 3 | 只读读文件 |
| `dumpsys power / window / display` | 4 | 查询 |

**没有**执行 `input`、`am start`、`settings put`、`pm install`、`screencap`、`uiautomator`。没有安装 APK，没有装 ADB Keyboard，没有改输入法、方向、任何系统设置。

#### 必须披露的一处状态差异

| 观测项 | M0 结束时（09:27:09） | M1 结束时（10:09:55） | 变化 |
|---|---|---|---|
| `mWakefulness` | Awake | **Asleep** | 有 |
| `mCurrentFocus` | `com.miui.home/...Launcher` | **`NotificationShade`** | 有 |
| 分辨率 / 旋转锁 | `2560x1600` / `acc=0,user=1` | 同左 | 无 |
| uptime | 591795.29 s | 594362.12 s | +2566.8 s（单调，未重启） |

**原因取证**：

```
mLastSleepReason=power_button
mLastSleepTime  = 73004541   (1043576 ms ago → 约 09:52:31)
mLastWakeTime   = 70907894   (3140223 ms ago → 约 09:17:33)
mScreenState    = OFF
```

- 休眠由**物理电源键**触发，发生在 **09:52:31**；
- M1 的**第一条设备命令在 10:04 左右**才执行 —— 即该休眠发生在 M1 接触设备之前约 12 分钟；
- 时间线自洽：`mLastWakeTime` 09:17:33 正是 M0 阶段做唤醒取证的时间点，说明这中间设备只被按过一次电源键。

**判定**：变化真实存在，但**不是 M1 造成的**。M1 全程没有下发任何能改变电源状态或前台 Activity 的指令。故 M1-07 记 PASS，并把差异与证据一并留档，而不是含糊地说"状态未变"。

#### 另一处披露：宿主侧 adb server 重启

执行第二条 `cmd package resolve-activity` 时，adb 打印 `daemon not running; starting now at tcp:5037` —— 说明宿主侧 server 当时未运行。新起的 server 只接管了 USB 通道，Wi-Fi transport 掉线（`devices` 只剩 `c484ae7`）。随后用**同一条 `adb connect`** 恢复，两条通道重新在线。

- 这是 M0 记录的第 5 次 C4 陷阱（双 adb 共用 5037 互相顶掉）；
- **设备侧 `tcpip 5555` 模式未受影响**，重新 connect 立即成功；
- 未更换连接方式，未改任何配置。

### M1-08 现有执行链路未被修改 → PASS

```
find .ua -type f -newermt "2026-12-05 10:00"   →  空
```

`.ua/autoglm/` 下所有文件最近修改时间均为 **12-04 22:xx**（上一阶段）。M1 没有触碰 Open-AutoGLM 源码，也没有在知识层调用它 —— `MobileWorldKnowledge` 完全独立，只读本地 JSON/MD。

---

## 3. 交付物对照任务书第十一节

| 要求 | 交付 | 位置 |
|---|---|---|
| 1. `M1_AUDIT_REPORT.md` | ✅ 13999 B，8 项审计发现 | `.iot/mobile_world/M1_AUDIT_REPORT.md` |
| 2. `mobile_world/README.md` | ✅ 9469 B | `.iot/mobile_world/README.md` |
| 3. `device_registry/devices.json` | ✅ 含默认浏览器判定 | 同目录 |
| 4. `app_registry/apps.json` | ✅ 3 个应用 | 同目录 |
| 5. `app_registry/schema.json` | ✅ 2529 B | 同目录 |
| 6. 三个试点应用知识目录 | ✅ 3 × 7 文件 | `apps/{taobao,wechat,browser}/` |
| 7. `schemas/` 下 JSON Schema | ✅ 4 个（多出 workflow.schema.json） | `schemas/` |
| 8. `MobileWorldKnowledge` 查询接口 | ✅ 14189 B，13 方法 | `mobile_world_knowledge.py` |
| 9. `M1_ACCEPTANCE_REPORT.md` | ✅ 本文件 | 同目录 |
| — 附加 | `tools/` 三个脚本 | 可复跑 |

**合计 37 个文件。**

---

## 4. 与任务书的结构偏差（已明示，未擅自重构）

| # | 偏差 | 理由 |
|---|---|---|
| 1 | 每 app 增加 `knowledge.json` 作为机器唯一源，`capabilities.md` / `workflows.md` / `verification.json` 由其渲染 | 任务书要求同时有 MD 和 JSON。两处手写必然分叉，渲染是唯一能保证一致的做法 |
| 2 | 每 app 增加 `static_manifest.json` | `discovered` 必须有可追溯证据，这个文件就是证据本体 |
| 3 | 增加 `tools/` 目录 | 三个脚本需要落地位置 |
| 4 | 增加 `schemas/workflow.schema.json` | `get_workflows()` 返回结构化数据，无 schema 则 M1-05 覆盖不到 |
| 5 | `apps.json` 只收录 3 个已建档应用，不复制 350 条全量清单 | 遵守任务书"不重复存储相同信息"；`list_apps()` 仍返回 350 条（从 M0 读） |

**已提前报告、未擅自处理**：审计报告 F1/F3/F4/F5 全部在 Phase 2 设计时处理并在 README 中说明，没有改动 M0 一个字节。

---

## 5. 未做与待批准

### 未做（任务书明令禁止）

- 未启动、未点击任何真实应用 → 所以 **0 条能力 / 0 条流程 verified**
- 未登录任何账号 → 无法判断登录态对能力的影响
- 未截图、未 dump UI 树 → 无法写精确 selector，`workflows.md` 里坐标一律留空
- 未安装任何 APK / ADB Keyboard
- 未改输入法、屏幕方向、任何系统设置

### 待批准后才能做

1. **真机探索测试计划**（下一步应先出这个，而不是直接跑）：建议顺序 `browser.open_url` → `wechat.search_contact` → `taobao.search_product`，三条都是无副作用流程。
2. **`input_text` 设备能力验证** —— 这是当前最大的空白：设备级 `input_text` 是 `unknown`，导致三条流程的第 4 步全部无法落地。上层的文字输入能力不解决，应用层验证无法推进。
3. **系统知识补采**：当前输入法、appops 授权现状、分屏/锁屏影响。

---

## 6. 遗留风险

| 风险 | 说明 | 缓解 |
|---|---|---|
| R1 知识全为静态 | 21 条能力没有一条经过真机执行，界面一改就失效 | 每条都带 `version_name`，升级后应批量置 `stale` |
| R2 `input_text` 空白 | 设备层未验证文字输入，是应用流程的硬前置 | 单独立项验证，不要混在应用验证里 |
| R3 微信规模 | 1999 个 activity，同一版本号下还会灰度不同界面 | 验证时必须同时记录界面截图指纹 |
| R4 淘宝动态渲染 | 大量页面是 Weex/动态容器，UIAutomator 可能拿不到控件 | 访问「淘宝不宜作为首个验证对象」 |
| R5 设备的"被动变化" | 本次 M1 期间设备被物理按电源键休眠，说明设备可能被他人操作 | 任何真机验证前后都要记录 `mWakefulness` + 前台 + uptime 三项，否则无法区分"我改的"和"别人改的" |

---

## 7. 复跑方式

```bash
cd .iot/mobile_world

# 1. 从 APK 静态提取（只读，不启动应用）
python tools/extract_static.py

# 2. 渲染知识文件与注册表
python tools/build_knowledge.py

# 3. 42 项校验（必须全 PASS）
python tools/validate.py

# 4. 查询接口自检
python mobile_world_knowledge.py demo
python mobile_world_knowledge.py stats
```

全流程幂等：重复执行不会改变结果（`generated_at` 字段除外）。

---

*本报告由 M1 Phase 6 生成。所有 PASS 判定均有上述可复算证据支撑，未使用"应该没问题"这类判断。*
