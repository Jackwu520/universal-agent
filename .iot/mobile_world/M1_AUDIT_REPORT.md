# M1 第一阶段：M0 成果审计报告

- **审计对象**：`.iot/device_profile/`（M0 Device Intelligence 全部产物）
- **审计时间**：2026-12-05 10:00 ~ 10:05（CST）
- **审计方式**：**只读**。未重新执行设备扫描，未覆盖任何 M0 文件，未修改原始证据。
- **审计结论**：M0 数据完整可用，可作为 M1 唯一真源；发现 **8 项**结构性问题，其中 3 项会影响 M1 设计，需在 Phase 2 一并处理。

---

## 1. 审计范围与方法

### 1.1 读了什么

| 动作 | 对象 | 说明 |
|---|---|---|
| 目录列举 | `.iot/device_profile/` 全量递归 | 29 个文件 |
| 结构解析 | `device_profile.json`（83955 B） | 14 个顶层字段逐字段展开 |
| 字段抽样 | `apps.items`（350 条）、`capabilities`（11+11+4） | 校验字段完整性 |
| 交叉核对 | `apps_part.json` / `labels.json` / `caps.json` / `facts.json` | 确认主产物由哪些中间件合成 |
| 证据复核 | `raw/` 与 `raw2/` 的 md5 | 确认两遍扫描一致性结论可复算 |

### 1.2 没做什么

- 没有跑 `pm list packages`、`dumpsys`、`screencap`、`uiautomator` —— 本阶段不重新扫描设备。
- 没有写入或修改 `device_profile/` 下任何文件（以下 `ls` 时间戳均为 09:14~09:29，本次审计未产生新时间戳）。

### 1.3 一处必要的只读补充查询（如实披露）

为回答任务书第七步"识别实际默认浏览器，不能假定是 Chrome"，执行了一条**纯包管理查询**：

```
cmd package resolve-activity -a android.intent.action.VIEW \
  -c android.intent.category.BROWSABLE -d 'https://example.com'
```

它只让 PackageManager 解析意图，**不启动任何界面、不产生任何 UI 状态**，与 `pm list packages` 同类，属只读查询。结论见 §5.1。

---

## 2. 产物清单与格式

```
.iot/device_profile/                     29 个文件，总计约 22 MB
├── device_profile.json          83955 B  ★ 主产物，JSON(indent=2, UTF-8)
├── DEVICE_INIT_REPORT.md        21872 B    人读报告，358 行
├── facts.json                    3412 B    设备事实源（身份/系统/显示/连接），纯实测值
├── caps.json                     8438 B    能力矩阵原始定义（verified/unknown/caveats）
├── apps_part.json               52963 B    中间件：350 条应用基础数据
├── labels.json                  76843 B    中间件：350 条显示名解析结果（含 error 原因）
├── apkutil.py                    8841 B    AXML + ARSC 解析器（零依赖）
├── scan_labels.py                5037 B    显示名解析驱动
├── build_profile.py              9246 B    主产物合成器
├── cap_test.py                   4094 B    tap/BACK/swipe/HOME 像素取证
├── parse_apps.py                 2534 B    应用清单解析
├── raw/                          第一遍扫描原始输出（7 个文件）
├── raw2/                         第二遍扫描（3 个文件，用于一致性比对）
└── caps/                         能力取证截图（8 个文件）
```

**格式统一性**：全部结构化数据为 JSON，UTF-8，`indent=2`，`ensure_ascii=False`（中文不转义）。无 YAML、无 CSV、无数据库。这意味着 M1 可直接用标准库 `json` 读取，不需要引入解析依赖。

---

## 3. 字段级盘点

### 3.1 `device_profile.json` 顶层（14 个字段）

| 字段 | 类型 | M1 是否复用 | 用法 |
|---|---|---|---|
| `schema_version` | str `"1.0"` | 是 | 版本门禁 |
| `generated_at` | ISO8601 | 是 | 知识时效基线 |
| `generator` | str 路径 | 否 | — |
| `device_id` | `"xiaomi-nabu-c484ae7"` | **是** | device_registry 主键 |
| `device_id_components` | obj(3) | 是 | 展示与排障 |
| `device_id_stability` | obj(6) | 是 | 支撑"ID 为何稳定" |
| `identity` | obj(7) | **是** | 双通道同源证据 |
| `system` | obj(14) | **是** | 版本兼容判定 |
| `display` | obj(19) | **是** | 坐标系（M1 工作流必须用） |
| `connection` | obj(4) | 是 | 通道说明 |
| `apps` | obj(9) 含 `items[350]` | **是** | App Registry 的上游 |
| `capabilities` | obj(6) | 是（**仅设备级**） | 与"应用能力"严格分层 |
| `known_traps` | arr[4] | **是** | 工作流前置条件 |
| `scan_integrity` | obj(10) | 是 | M1-07 设备安全基线 |

### 3.2 `apps.items[350]` —— 字段只有 5 个

```json
{"package": "com.xiaomi.scanner",
 "name": "AI扫描",
 "version_name": "15.9.30",
 "version_code": 1322032442,
 "launchable": true}
```

实测统计：

| 指标 | 数值 |
|---|---|
| 条目总数 | 350 |
| `name` 非空 | 270（77.1%） |
| `name` 为 `null` | 80（**客观缺失，非解析失败**，见 F2） |
| 可启动（`launchable=true`） | 58，其中 `name` 非空 58（100%） |
| `version_name` 缺失 | 0 |
| `version_code` 缺失 | 0 |

### 3.3 `capabilities` —— 设备级，不是应用级

```
verified: 11 项（adb_usb / adb_wifi / adb_pull / screencap /
                 keyevent_wakeup / keyevent_sleep / keyevent_home /
                 keyevent_back / input_tap / input_swipe / uiautomator_dump）
unknown:  11 项（input_text / input_longpress / input_doubletap / multi_touch /
                 start_activity_am / launch_app_via_icon / orientation_change /
                 adb_push / screenrecord / clipboard_access / secure_window_capture）
failed:    0 项
```

每条 `verified` 的结构：`{status, method, evidence, artifacts[], note}`。
**注意：这里没有 `capability_id`、`last_verified_at`、`preconditions` 三个字段** —— 任务书第五步要求应用能力必须带这三项，因此 M1 不能直接搬用 M0 的这条结构（见 F3）。

### 3.4 `known_traps`（4 条）

| ID | 内容 | 对 M1 的影响 |
|---|---|---|
| C1 | 休眠态 screencap 返回 19838 B 黑图、uiautomator 返回 1129 B 空壳，两者 exit=0 | **直接影响**：所有 workflow 的"获取当前界面"步骤必须前置 `mWakefulness` 判态 |
| C2 | `exit=0` 不代表操作生效，空白区 tap 也是 0.000% | **直接影响**：workflow 的成功判据必须写像素差/前台变化，不能写返回码 |
| C3 | 坐标系是横屏 `2560x1600`，不是 `wm size` 的 `1600x2560` | **直接影响**：所有坐标类步骤必须标注坐标系 |
| C4 | 双 ADB 共用 5037 会互相顶掉 | 运维约束，与知识层无关 |

### 3.5 `scan_integrity`（可直接作为 M1-07 基线）

```
two_pass_consistent = true
packages_vc md5: 02075abe5008ed59010baccb1e56ea34 (raw 与 raw2 相同)
launcher    md5: f27f91a67cce982b9612dbd88dbe6ead (raw 与 raw2 相同)
pre_state : Awake / com.miui.home / 1600x2560→2560x1600 / uptime 591581.11
post_state: Awake / com.miui.home / 相同 / uptime 591795.29
state_verdict: 前台 Window 哈希 354945e 相同 → Activity 未被重建
```

这组数据可以直接作为 M1 "未擅自改变设备状态"的对照基线：M1 结束时再采一次同样字段，比对即可。

---

## 4. 原始证据可复核性

| 证据 | 路径 | 可复核方式 |
|---|---|---|
| 两遍包清单 | `raw/packages_vc.txt` / `raw2/packages_vc.txt` | `md5sum` 或 `cmp`，应逐字节一致 |
| 两遍 LAUNCHER 清单 | `raw/launcher.txt` / `raw2/launcher.txt` | 同上 |
| 全量 package dump | `raw/dumpsys_package.txt`（4.6 MB） | 仅差 9 字节（对象哈希），业务字段零差异 |
| 休眠态对照 | `raw/cap_locked.png` 19838 B + `raw/cap.xml` 1129 B | 与 `raw/cap_awake.png` 2687832 B / `raw/cap2.xml` 25406 B 对照，即 C1 的证据 |
| 能力取证 | `caps/cap0~cap5.png` | 像素差可复算：0.000% / 99.444% / 5.079% |
| 显示名解析过程 | `labels.json`（350 条含 `source` / `error`） | 每条记录了是 `arsc:resolve` 还是 `manifest:literal` |

**结论：全部结论都能从落盘文件复算，不依赖"当时看到过"。**

---

## 5. 审计发现（8 项）

### F1（影响 M1 设计）`apps.items` 缺"启动入口"与"sdk 区间"

M0 只存了 `launchable: true`，**没有存启动 Activity 组件名**。

但 `raw/launcher.txt` 里有（示例）：

```
com.taobao.taobao/com.taobao.tao.welcome.Welcome
com.tencent.mm/.ui.LauncherUI
com.android.browser/.launch.SplashActivity
com.tencent.mtt/.SplashActivity
```

**这不是数据缺失，是层级不同**：M0 的定位是"这 350 个包是什么"，M1 的定位是"怎么启动它"。M1 必须自己派生 `launch_activity`，来源锁定 `raw/launcher.txt`（不重新扫描）。

同样缺 `minSdkVersion` / `targetSdkVersion`，需从 APK manifest 静态提取（任务书第七步允许）。

### F2（无需修复，但必须在文档中传递）80 个 `name=null` 是事实，不是缺陷

`labels.json` 里这些条目的 `error` 统一是 `no android:label in <application>`。抽查确认：`com.android.sharedstoragebackup` 的 `<application>` 只有 `backupAgent` / `permission` / `extractNativeLibs`，**根本没有 label 属性**；`android.aosp.overlay` 等同理。

M1 必须原样传 `null`，**不得用包名切段造名字**（那会违反任务书"M0 名称来源"与"不擅自推断"两条）。

### F3（影响 M1 设计）M0 的 capability 结构与任务书要求不兼容

| 任务书要求（应用能力） | M0 `capabilities.verified[*]` | 差距 |
|---|---|---|
| `capability_id` | 无（用 dict key 充当） | 需补 |
| `capability_name` | 无 | 需补 |
| `description` | 无 | 需补 |
| `status` | 有（但只有 verified/unknown/... 是设备级语义） | 语义需重定义 |
| `evidence` | 有，但是单个字符串 | 需改成数组 |
| `preconditions` | 无 | 需补 |
| `last_verified_at` | 无 | 需补 |

**处理方式**：M1 新建应用级 capability 结构，**不复用** M0 这条；但继承它的判定精神（证据必须是观测，不是返回码）。

### F4（影响 M1 设计）M0 没有"应用级"知识，M1 必须从零建，且不能与设备级混淆

设备能 `input tap`，不等于淘宝能被 tap 操作成功。M1 的应用能力必须与 M0 的 11 项设备能力**分表存储、分开查询**，避免上层把"设备支持 tap"读成"淘宝搜索已验证"。

### F5 `apps_part.json` 与 `device_profile.json.apps.items` 内容重复

前者是中间产物（52963 B），后者已包含同样 5 个字段。**M1 只认 `device_profile.json` 为唯一真源，不再引用 `apps_part.json`**，否则未来两边改动会出现分叉。

同理 `facts.json` / `caps.json` 是 `device_profile.json` 的上游，M1 也不应直接读，避免绕过主产物。

### F6（需 M1 补齐）M0 无"默认浏览器"概念

M0 只记录"安装了哪些浏览器"，不知道"哪个是默认"。任务书第七步要求识别默认浏览器，因此 M1 补一次只读意图解析。

### F7 `labels.json` 的 `error` 字段是可复用资产

它把"为什么这个包没有名字"逐条落盘了。M1 的 `apps.json` 可以直接标注 `name_source`，不必重跑解析。

### F8（需注意的坑）`name` 大小写与全半角未经规范化

例如 `QQ郵箱`（繁体「郵」）、`WPS Office`、`AI扫描`（无空格）。M1 若要做关键词搜索，必须同时匹配 `name` 与 `package`，并且不能假设中文名连续 —— 任务书第九步的 `search_capabilities(keyword)` 需要处理这一点。

---

## 6. 可直接复用 / 需派生 / 已确认缺失

### 6.1 可直接复用（零改动）

| 内容 | 用途 |
|---|---|
| `device_id` = `xiaomi-nabu-c484ae7` | device_registry 主键 |
| `identity.same_device_evidence`（4 条） | 设备唯一性证明 |
| `system`（14 字段） | 版本兼容判定 |
| `display`（19 字段） | 坐标系与方向 |
| `apps.items` 的 `package/name/version_name/version_code/launchable` | App Registry 上游 |
| `known_traps` C1~C4 | workflow 前置条件 |
| `scan_integrity` 前后快照 | M1-07 安全基线 |
| `labels.json` 的 `source` / `error` | `name_source` 标注 |

### 6.2 需 M1 派生（不重新扫描）

| 需要的数据 | 派生来源 | 方式 |
|---|---|---|
| `launch_activity` | `raw/launcher.txt` | 文本解析（1500 行以内，正则） |
| `minSdk` / `targetSdk` | APK `AndroidManifest.xml` | 静态解包（任务书第七步允许） |
| `default_browser` | PM 意图解析 | 只读查询 |
| 候选功能入口 | APK manifest 的组件声明 | 静态解包，仅作 `discovered` 证据 |

### 6.3 已确认缺失（记录，不推断）

| 缺失项 | 影响 | 处理 |
|---|---|---|
| 应用级能力与工作流 | M1 核心空白 | 本阶段建立骨架，全部标 `unknown`/`discovered` |
| 任何应用的真实界面截图 / UI 树 | 无法产出 verified | **不补**。任务书禁止真实交互，等测试计划获批 |
| 应用登录态 / 账号信息 | 无法判断是否需要登录 | 记入 `limitations.md` 的"待确认" |
| 应用内文案 / 控件 id | 无法写精确 selector | 记入 `workflows.md` 的"待验证" |

---

## 7. 对 M1 的三条设计约束（由审计直接推出）

1. **单一真源**：M1 只读 `device_profile.json`，不读 `apps_part.json` / `facts.json` / `caps.json`（F5）。原始证据 `raw/` 只做交叉核对。
2. **两层能力不混**：设备级（M0，11 项 verified）与应用级（M1，本阶段全为 unknown/discovered）分目录、分字段、分查询方法（F3/F4）。
3. **`null` 就是 `null`**：80 个无名包原样传空，不用包名造名（F2）。

---

## 8. 审计结论

M0 的成果质量足以支撑 M1：

- 14 个顶层字段、350 条应用、11+11 项能力、4 条陷阱、10 项完整性记录，**全部可用于 M1**；
- 所有结论有落盘证据可复算，不存在"只存在于对话里"的知识；
- 8 项发现中，F1/F3/F4 需要在 M1 结构设计时处理，F5/F2 是纪律约束，F6/F7/F8 是补齐项。

**未发现阻断性问题。可以进入 Phase 2。**

---

*本报告只读生成，未修改 `.iot/device_profile/` 下任何文件。*
