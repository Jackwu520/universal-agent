# Mobile World · 应用知识库

> 让 Universal Agent 能回答四个问题：**手机里有什么应用**、**它能做什么**、**哪些操作在真机验证过**、**哪些还不知道**。
> 本阶段（M1）只建知识，**不做真机自动化**。

---

## 1. 边界

| 做什么 | 不做什么 |
|---|---|
| 从 M0 设备档案派生应用索引 | 不重新扫描设备 |
| 从 APK 静态提取 manifest 事实 | 不启动、不点击任何真实应用 |
| 建立能力/流程骨架并标注可信度 | 不做登录、发送、购买、支付 |
| 提供只读查询接口 | 不修改 Open-AutoGLM 源码 |
| 用 JSON Schema 校验数据 | 不擅自改设备设置 / 输入法 / 屏幕方向 |

任何需要真机交互的验证，必须先出测试计划，等用户批准。

---

## 2. 数据流

```
.iot/device_profile/            ← M0，只读，唯一真源
  device_profile.json              350 条应用清单 + 设备信息 + 设备级能力 + known_traps
  raw/launcher.txt                 启动 Activity（M1 的 launch_activity 来源）
  labels.json                      APK 路径 + 名称解析来源
        │
        │  tools/extract_static.py（只读解包 APK manifest）
        ▼
apps/<id>/static_manifest.json   ← 静态事实证据（uses-sdk / 组件数 / 权限数 / 候选入口）
        │
        │  人工判断（能力候选、流程、限制）
        ▼
apps/<id>/knowledge.json         ← ★ 唯一手写知识源
        │
        │  tools/build_knowledge.py（渲染）
        ▼
apps/<id>/{app_profile,capabilities,workflows}.md
apps/<id>/verification.json
app_registry/apps.json
device_registry/devices.json
        │
        │  tools/validate.py（42 项 schema + 跨文件一致性校验）
        ▼
mobile_world_knowledge.py        ← Universal Agent 的只读入口
```

**核心原则：手写的东西只有两处** —— `knowledge.json`（结构化的能力与流程）和 `limitations.md`（人工风险判断）。其余 MD / JSON 全部由脚本渲染，避免 18 个文件之间出现"M0 说 A、知识库说 B"的分叉。

---

## 3. 目录结构

```
.iot/mobile_world/
├── README.md                     本文件
├── M1_AUDIT_REPORT.md            Phase 1 审计报告
├── M1_ACCEPTANCE_REPORT.md       Phase 6 验收报告
├── mobile_world_knowledge.py     ★ 查询接口（交付物 8）
│
├── device_registry/
│   └── devices.json              设备索引（含默认浏览器判定）
│
├── app_registry/
│   ├── apps.json                 应用索引（只收录已建档应用）
│   └── schema.json               apps.json 的校验规则
│
├── apps/
│   ├── taobao/                   淘宝 com.taobao.taobao 10.50.0
│   ├── wechat/                   微信 com.tencent.mm 8.0.66
│   └── browser/                  浏览器 com.android.browser 14.6.74
│       ├── knowledge.json        ★ 手写知识源
│       ├── static_manifest.json  APK 静态事实（脚本生成）
│       ├── app_profile.md        渲染
│       ├── capabilities.md       渲染
│       ├── workflows.md          渲染
│       ├── verification.json     渲染
│       └── limitations.md        ★ 手写风险判断
│
├── schemas/
│   ├── app_profile.schema.json
│   ├── capability.schema.json
│   ├── verification.schema.json
│   └── workflow.schema.json
│
├── system_knowledge/README.md    系统级知识（设备陷阱 → 工作流前置条件）
├── workflow_library/README.md    跨应用流程编排约定
└── tools/
    ├── extract_static.py         APK manifest 静态提取
    ├── build_knowledge.py        渲染 + 生成注册表
    └── validate.py               42 项校验
```

### 与任务书"建议结构"的 4 处调整（已明示，非擅自重构）

| # | 调整 | 理由 |
|---|---|---|
| 1 | 每个 app 增加 `knowledge.json` 作为机器唯一源，`capabilities.md` / `workflows.md` / `verification.json` 由其渲染 | 任务书要求同时有 MD（人读）和 JSON（机读）。若两者都手写，必然分叉。渲染是唯一能保证一致的做法 |
| 2 | 每个 app 增加 `static_manifest.json` | 能力标 `discovered` 必须有可追溯证据。这个文件就是证据本体 |
| 3 | 增加 `tools/` 目录 | 三个脚本需要落地位置；放在 apps 下会污染知识目录 |
| 4 | 增加 `schemas/workflow.schema.json`（任务书只列了 3 个 schema） | `get_workflows()` 返回结构化数据，若 workflow 无 schema 则 M1-05 无法覆盖它 |

**没有动的地方**：M0 的 `device_profile/` 一字未改（见验收报告 M1-01）。

---

## 4. 可信度六态（统一词表）

| status | 含义 | 本阶段是否可出现 |
|---|---|---|
| `discovered` | 已发现应用或功能入口（有静态证据） | ✅ 16 条能力 |
| `explored` | 已探索出可能的操作方式 | ❌ 无 |
| `verified` | 已在真实设备执行并验证 | ❌ **禁止** |
| `unknown` | 尚未确认 | ✅ 5 条能力 + 6 条流程 |
| `stale` | 曾验证，但版本或界面变化 | ❌ 无 |
| `invalid` | 已确认原知识不再适用 | ❌ 无 |

### 六条铁律

1. **不能因为 APK 存在就认定功能可用** —— 所以 `discovered` 不等于 `verified`。
2. **不能因为按钮存在就认定工作流成功** —— 所以流程全为 `unknown`。
3. **不能因为 ADB exit code=0 就认定操作成功** —— M0 已验证过：空白区 tap 也是 `exit=0` 但 0.000% 变化（陷阱 C2）。
4. **不允许 LLM 自行把 unknown 改成 verified** —— `validate.py` 会在校验阶段直接 FAIL。
5. **verified 必须有真机执行证据** —— 证据类型限定为截图 / 像素差 / 前台变化 / 文件比对。
6. **应用升级后应重新评估为 stale** —— 当前所有知识都绑定具体 `version_name`。

### `discovered` 的判定标准（避免滥用）

必须同时满足：**存在可指名的组件或系统级解析结果**，且该证据落盘在 `static_manifest.json` 或 M0 证据中。

反例（正确做法）：
- `add_to_cart` —— 加购按钮在详情页内部，manifest 无法定位 → 标 `unknown`，不标 `discovered`。
- `mini_program` —— 微信 manifest 中没有语义明确的小程序入口 → 标 `unknown`。

这也是为什么 21 条能力里有 5 条是 `unknown` 而不是全部 `discovered`。

---

## 5. 查询接口

```python
from mobile_world_knowledge import MobileWorldKnowledge

mw = MobileWorldKnowledge()

mw.list_apps()                          # 350 条安装清单（含是否已建档）
mw.list_apps(only_registered=True)      # 只要已建档的 3 个
mw.get_app_profile("taobao")            # 基本信息（含字段来源）
mw.get_capabilities("taobao")           # 8 条能力 + 可信度
mw.get_capabilities("taobao", status="discovered")
mw.get_workflows("wechat")              # 待验证流程
mw.get_workflow("taobao.search_product")# 按 id 精确取
mw.get_verification("taobao")           # 验证记录
mw.search_capabilities("搜索")           # 跨应用检索
mw.get_device()                         # 设备档案
mw.get_known_traps()                    # 设备级陷阱（流程前置条件）
mw.get_device_capabilities()            # 设备能力（与应用能力分层）
mw.is_installed("com.tencent.mm")       # 有没有装
mw.stats()                              # 知识库家底
```

**只读保证**：类中没有任何 `save` / `update` / `mark_verified` 方法。知识变更只能改 `knowledge.json` 后重跑渲染脚本，并经过 `validate.py`。

命令行自检：

```bash
python mobile_world_knowledge.py demo     # 回答任务书里的示例场景
python mobile_world_knowledge.py caps taobao
python mobile_world_knowledge.py search 搜索
```

---

## 6. 新增一个应用的清单

1. 在 M0 `device_profile.json` 里确认包已安装（不要凭印象）。
2. 在 `tools/extract_static.py` 的 `PILOTS` 里加 `app_id: package`，跑一次（只读解包，不启动应用）。
3. 写 `apps/<id>/knowledge.json`：能力逐条给 `capability_id` / `status` / `evidence` / `preconditions`。
   - 没有静态证据的能力，`status` 必须是 `unknown`，`evidence` 必须是空数组。
4. 写 `apps/<id>/limitations.md`：登录/权限/网络/版本/页面变化/安全操作/已知异常。
5. 把 `app_id` 加进 `tools/build_knowledge.py` 的 `APP_IDS`，跑一次。
6. `python tools/validate.py`，必须 42/42 全通过。
7. 更新 `README.md` 第 3 节目录树里的应用清单。

---

## 7. 下一步（需用户批准才能做）

当前知识库的能力与流程**全部未经真机验证**。要推进到 `verified`，需要一份测试计划，且必须遵守：

- 优先验证**无副作用**流程：`browser.open_url`、`wechat.search_contact`、`taobao.search_product`（只搜不发）。
- **永不**在未经逐次确认的情况下执行：登录、发送消息、支付、下单、发朋友圈。
- 每次验证前读 `mWakefulness`（陷阱 C1），成功后用像素差 / 前台变化取证（陷阱 C2），坐标按 `2560x1600`（陷阱 C3）。
- 验证完必须把设备恢复到验证前状态，并记录 `verified_at` + `device_id`。

详细约定见 `workflow_library/README.md`。
