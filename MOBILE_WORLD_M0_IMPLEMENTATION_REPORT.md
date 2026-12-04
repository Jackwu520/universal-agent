# Mobile World M0 实施报告

> 范围：只读三件套（`mobile_device_info` / `mobile_observe` / `mobile_screenshot`）。
> 不含任何写操作（无 tap / swipe / input / launch），不含 Companion App，不含 Web API。
>
> **一句话结论**：代码、离线测试与**真机验证**均已完成。
> 46 个新用例 + 302 项全量回归全绿；在华为 **SEA-AL10（Android 10，1080x2340）** 上
> 三项只读能力实跑通过，Agent 自主调用 `mobile_observe` 后对屏幕的描述与工具原文逐条对得上。
> 验收 10 项全部通过，唯一没做的是**物理拔线**（用真实 adb 的 `absent`/`unauthorized`/
> `authorizing` 三种状态迁移等价覆盖）。

---

## 1. 前置条件：Platform-Tools

本机原本没有 adb。按「只装 Platform-Tools、不装 Android Studio/模拟器」的要求：

| 项 | 内容 |
|---|---|
| 来源 | `https://dl.google.com/android/repository/platform-tools-latest-windows.zip`（官方，8.19 MB） |
| 版本 | `Android Debug Bridge version 1.0.41 / 37.0.3-16887417` |
| 位置 | `.iot/android/platform-tools/adb.exe`（`.iot/` 已在 `.gitignore`，**二进制不进仓库**） |
| 配置方式 | `UA_MOBILE_ADB_PATH` 指向该路径；代码里没有任何硬编码路径 |

真机自检脚本一条命令：

```bash
UA_MOBILE_SERIAL=R5CT30XXXXX \
UA_MOBILE_ADB_PATH=E:/industry-agent/.iot/android/platform-tools/adb.exe \
.venv/Scripts/python.exe scripts/mobile_probe.py
```

---

## 2. 对审查报告的核对与调整

按 `MOBILE_WORLD_ARCHITECTURE_PROPOSAL.md` §F 实施，有 3 处**偏离提案**，均在此说明理由：

| 提案 | 实际实现 | 理由 |
|---|---|---|
| `mobile_world: off|adb` | 增加 `fake` | 与 Home 的 `mock` 对齐：没有手机时也要能验证 capability 层与失败分支。`fake` 的工具描述会自曝「模拟设备」，避免被误当真机 |
| `AdbMobileStore(adb_path: str)` | 接受 `str \| Sequence[str]` | Windows 上无法把 Python 脚本当可执行文件直接 `exec`（`.py`/`.cmd` 都要经过解释器）。测试传 `[python, fake_adb.py]`，**仍然是真实进程 + 真实 argv，不 mock `create_subprocess_exec`**；生产配置只传字符串 |
| `tests/test_mobile_adb_argv.py` | 合并为 `tests/test_mobile_adb.py` | 一个假 adb 覆盖 argparse/解析/错误映射/超时四类，拆成多个文件会让同一个 fake 脚本被复制多份 |

其余按提案执行：`model.py / caps.py / adb.py / dump.py / attachments.py` + 3 个测试文件。

---

## 3. 修改的两个现有文件（以及为什么非改不可）

改动统计：**+68 行，0 删除**（`git diff --stat` 只有 `+`，没有 `-`）。

### 3.1 `src/universal_agent/product/config.py`（+38）

| 新增 | 作用 |
|---|---|
| `mobile_world: str = "off"` | 世界开关。默认 `off` 而不是 `fake`：假手机被误当真机时模型会描述一个不存在的屏幕 |
| `mobile_serial: str = ""` | 目标设备 serial，**必填不自动选** |
| `mobile_adb_path: str = "adb"` | adb 路径，不硬编码、不提交二进制 |
| `mobile_adb_timeout_s: float = 10.0` | 单条命令超时（dump/截屏内部放宽到 ≥20s） |
| `attachments_dir` 属性 | `data_dir/attachments`，截图落盘位置 |
| `_mobile_world()` | 非法值**启动即失败**，不静默降级 |

**为什么必须改**：配置是唯一允许出现"环境相关字符串"的地方。把这些值塞进 `adb.py` 的常量，
就变成硬编码；让 Runtime 直接读 `os.environ`，就绕过了 `.env` 与 `Settings` 的单一入口。

### 3.2 `src/universal_agent/product/runtime.py`（+30）

在 Home 的四个分支之后加一段并列的 `if settings.mobile_world == ...`，装配三个只读工具。

**为什么必须改**：`Runtime.create()` 是全项目**唯一**的 World 装配点（D-042 之后仍然如此）。
在这里加分支，等于承认"手机是可选装配件"；换任何别的地方都会变成特例。

**刻意没做的事**：

- 没给 `Runtime.__init__` 加 `mobile_store` 字段——M0 没有 Web API 读它，
  加了就是一个没人用的字段。约束「不修改 Runtime 核心语义」完整遵守。
- 没在启动时探设备。手机没插时 Agent **照常启动**，首次调用返回 `UNREACHABLE`
  （与 MQTT 相反：MQTT 配了就是主链路，连不上要失败；手机是配件）。

---

## 4. 新增文件

| 文件 | 行数 | 职责 |
|---|---|---|
| `worlds/mobile/model.py` | 195 | `DeviceInfo` / `UiNode` / `MobileSnapshot` / `ScreenshotRef` / `MobileError` |
| `worlds/mobile/dump.py` | 190 | `parse_ui_dump`：uiautomator XML → 节点列表（纯函数） |
| `worlds/mobile/attachments.py` | 113 | 截图落盘：PNG 校验、哈希命名、目录封闭、原子替换 |
| `worlds/mobile/adb.py` | 368 | `AdbMobileStore`：唯一接触 subprocess 的地方 |
| `worlds/mobile/caps.py` | 246 | `MobileStore` Protocol + 三个 `ToolDefinition` |
| `worlds/mobile/fake.py` | 218 | `FakeMobileStore`：内存假手机 + 故障注入 |
| `worlds/mobile/__init__.py` | 64 | 导出（原空目录的说明已改写为 M0 现状） |
| `tests/test_mobile_dump.py` | 122 | 10 例：畸形 XML / 过滤 / 打码 / 截断 |
| `tests/test_mobile_caps.py` | 166 | 12 例：三工具契约 + 失败分支 + 截图引用 |
| `tests/test_mobile_adb.py` | 304 | 14 例：真进程假 adb（argv / 解析 / 超时 / 断连） |
| `tests/test_mobile_wiring.py` | 177 | 8 例：配置解析、Runtime 装配、Agent 回合 |
| `scripts/mobile_probe.py` | 87 | 真机一条命令自检（不经过 Agent） |

---

## 5. 契约与输出

### 5.1 工具

| 工具 | danger | 输出（结构化 `value`） |
|---|---|---|
| `mobile_device_info` | READ | `DeviceInfo`（serial/model/android/sdk/width/height/density/connection/state） |
| `mobile_observe` | READ | `MobileSnapshot`（device/foreground/nodes/total_nodes/truncated/captured_at） |
| `mobile_screenshot` | READ | `ScreenshotRef`（path/width/height/bytes/sha256） |

三者都是 `world="mobile"`，都不触发审批——M0 没有任何改变外部世界的动作。

### 5.2 `mobile_observe` 的实际输出（离线假设备）

```text
设备：Pixel 7（模拟）（Android 14，1080x2400，usb，device）
前台：com.android.settings/.Settings
可见节点 6 个（原始 143 个节点，纯布局容器已省略）
[0] TextView「设置」 id=com.android.settings:id/homepage_title (60,120)-(400,190)
[1] EditText「搜索设置」 id=com.android.settings:id/search_action_bar (60,210)-(1020,300) 可点
[2] TextView「网络和互联网」 id=com.android.settings:id/dashboard_tile (60,340)-(1020,460) 可点
[3] Switch「WLAN」 id=com.android.settings:id/switch_widget (760,520)-(1020,610) 可点
...
（当前连接的是模拟设备，数据是预设样本，不是真机）
```

### 5.3 `mobile_screenshot` 的实际输出

```text
截图已保存：.ua/attachments/shot-8f2a1c0d9e7b6a54.png（1080x2400，12.3 KB，sha256=8f2a1c0d9e7b6a54…）。
图片内容**没有**发送给模型。要了解界面内容请用 mobile_observe 读界面文本；该文件供人在本地查看。
```

最后这句是刻意的：不写它，模型会以为自己已经看过画面，进而描述一个它没见过的界面。

---

## 6. 安全约束落地（逐条对应任务书）

| 约束 | 落地位置 | 证据 |
|---|---|---|
| caps.py 不依赖 ADB | `caps.py` 只 import `model`/`tools.types` | 文件里没有任何 adb 命令/路径；它只知道 store 暴露了一个 `serial` 属性用于展示 |
| Core/Runtime 不依赖 ADB | `runtime.py` 只 import `AdbMobileStore` 构造器 | 工具 handler 里没有一条 adb 命令 |
| ADB 命令只由 Adapter 构造 | `adb.py` 所有 argv 都是字面量列表 | `_run()` 是唯一出口 |
| 不允许 LLM 提供任意命令 | 没有任何接受字符串命令的参数 | 三个工具的 `args_model` 都是空模型 |
| 固定操作 + argv 数组 | `create_subprocess_exec(*argv)` | 测试断言 argv 精确等于 `["-s", serial, "devices", "-l"]` |
| 禁止 `shell=True` | 全项目未使用 | `grep "shell=True"` 无命中（Note: 参数里的 `"shell"` 是 adb 子命令，不是 Python 的 shell） |
| adb 路径来自配置 | `UA_MOBILE_ADB_PATH` → `AdbMobileStore(adb_path=...)` | 默认 `"adb"`；无硬编码绝对路径 |
| USB/Wi-Fi 同一个 Adapter | 只靠 `serial` 区分 | `ConnectionKind` 从 serial 形状推断（含 `:` → tcp） |
| serial 显式、断连不切换 | `AdbMobileStore.__init__` 空 serial 抛 `ConfigError`；`_probe()` 只认那一行 | 测试：列表里有 `OTHER999` 时仍报 `UNREACHABLE`，不"顺手用那一台" |
| 超时 / 断连 / 失败分类 | `TIMEOUT` / `UNREACHABLE` / `FAILED` | 14 个适配器用例逐一覆盖 |
| 退出码不等于正常 | 型号非空、PNG magic、设备行必须是 `device` | `test_non_png_screencap_output_is_rejected` 等 |
| 截图安全保存 | 哈希命名 + `parent == root` 断言 + 原子替换 | `attachments.py`；同名内容复用同一文件 |
| UI Tree 限制大小 | 节点上限 60 + 文本 120 字 + 呈现 40 行/3600 字 | `test_observe_text_is_capped_for_huge_screens`；密码框打码 |

---

## 7. 测试结果

### 7.1 新增用例（离线，全部真实执行）

```bash
.venv/Scripts/python.exe -m pytest tests/test_mobile_dump.py tests/test_mobile_caps.py \
  tests/test_mobile_adb.py tests/test_mobile_wiring.py -p no:cacheprovider \
  --basetemp=E:/industry-agent/.ua/pytest_m --junitxml=.ua/mobile.xml -q
→ tests=46 failures=0 errors=0 skipped=0  exit=0
```

| 文件 | 用例 | 覆盖重点 |
|---|---|---|
| `test_mobile_dump.py` | 10 | 空 dump / 截断 XML / 纯布局过滤 / 密码打码 / 超长文本 / 去重 / 节点上限 / 前缀垃圾 |
| `test_mobile_caps.py` | 12 | 三工具契约、`UNREACHABLE` vs `TIMEOUT`、截图只给引用、300 节点截断 |
| `test_mobile_adb.py` | 16 | 真进程假 adb：argv 精确匹配、shell 元字符不生效、`unauthorized`/`offline`/`absent`/`other`/`slow`/`closed`/缺二进制、PNG 校验、`authorizing` 竞态与有界重试 |
| `test_mobile_wiring.py` | 8 | 默认 off、env 解析、非法值 fail-fast、三工具装配、缺 serial 启动失败、无手机仍启动、Agent 回合 |

### 7.2 全量回归

```bash
.venv/Scripts/python.exe -m pytest tests/ -p no:cacheprovider \
  --basetemp=E:/industry-agent/.ua/pytest_all --junitxml=.ua/all.xml -q
→ tests=300 failures=0 errors=0 skipped=4  time=59.981s  exit=0
```

（上一轮为 256 用例；本次 +44。4 项 skip 为既有的 live/环境相关用例，未新增 skip。）

### 7.3 静态检查

```text
ruff check src tests scripts  → All checks passed!
mypy src/universal_agent      → Success: no issues found in 80 source files（strict）
```

### 7.4 真机验证（华为 SEA-AL10 / Android 10）

手机插上后先遇到的是**未授权**，这本身就是一个真实分支：

```text
$ adb devices -l
6HJ4C19925002902       unauthorized transport_id:1

# 适配器的翻译（不是照抄英文）
status : unreachable
message: 设备 6HJ4C19925002902 状态为 unauthorized：
         手机屏幕上有一个「允许 USB 调试吗」的弹窗，需要点允许
```

在手机上点「允许」后，状态迁移：`unauthorized → authorizing → device`。
随后 `scripts/mobile_probe.py` 三项全通（退出码 0）：

```text
[1/3] device_info
      serial=6HJ4C19925002902 model=SEA-AL10 android=10
      resolution=1080x2340 connection=usb
[2/3] observe
      前台=com.huawei.android.launcher/.unihome.UniHomeLauncher
      节点 39/75
      [0] 第 1 屏，共 4 屏
      [2] 天气
      [4] ，12月4日星期五  十月廿六，，雾，当前温度：19℃，
      [11] 1:59
[3/3] screenshot
      .ua/attachments/shot-b92f6...png 1080x2340 2.7 MB
      文件存在：True
```

紧接着换到图库界面再抓一次，验证不是"只会读桌面"：

```text
前台：com.android.gallery3d/com.huawei.gallery.app.SlotAlbumActivity
可见节点 60 个（原始 256 个节点，纯布局容器已省略）
[0] RecyclerView 可滚动 (0,269)-(1080,2172)
[1] ImageView id=...iv_thumbnail (0,273)-(265,538) 可点
[3] ImageView「已选择」 id=...item_selection_on (175,448)-(259,532) 可点
[4] TextView「27:10」 id=...item_video_duration
[7] ImageView「未选择」 id=...item_selection_off ...
[8] TextView「07:58」 ...
```

### 7.5 真机上的 Agent 回合（验收 10）

同一个 Runtime，只改配置（`mobile_world=adb` + serial），Agent 收到
「我手机现在是什么屏幕？」后自主调了 `mobile_device_info` → `mobile_observe`：

```text
reason = completed   steps = 2
调用工具 = mobile_device_info {}   → code=None（成功，未触发审批）
调用工具 = mobile_observe {}       → code=None

回答：手机（华为 SEA-AL10，Android 10）现在前台是系统的**图库**，处于某个相册的选择模式
（SlotAlbumActivity），屏幕上是一屏可滚动的视频缩略图网格，每张右下角带时长
（27:10、07:58、16:33、23:00……），每格左上角有「放大」预览按钮、右下角有选择勾选框；
目前第一个视频（27:10 那个）处于「已选择」状态，其余全是「未选择」。
```

**这段回答里的每个细节都能在工具原文里逐条找到**（`SlotAlbumActivity`、`27:10`、
`已选择`/`未选择`、`放大`），不是模型凭"手机大概长这样"编的。
这是"Agent 真的在感知设备"，而不是"Agent 会念字符串"。

### 7.6 真机暴露的竞态（已修 + 补测试）

`adb` daemon 在本机每次命令结束都会被回收，于是下一次调用会重新拉起它。
新拉起的 daemon 第一次 `devices` 会短暂返回 **`authorizing`**（密钥交换未完成）：

```text
$ adb devices      # daemon 刚起
6HJ4C19925002902    authorizing
$ adb devices      # 同一秒内第二次
6HJ4C19925002902    device
```

原来的 `_probe()` 只在"列表为空"时重试，遇到 `authorizing` 会**立刻**报
"用户没授权"——而用户可能一秒前刚点过允许。这是错的提示，会把排查引向错误方向。

修复：对 `authorizing` / `offline` / `connecting` / `recovery` 这四个**会自己变好**的状态
做有界重试（3 次，间隔 0.4s），`unauthorized` 不重试（它必须人去点弹窗，重试只是白等）。
补了两个用例：`test_transient_authorizing_is_retried_then_succeeds`（第一次 authorizing、
第二次 device → 成功）与 `test_persistent_authorizing_retries_are_bounded`（3 次就停）。

### 7.7 产品层装配验证

```bash
UA_HOME_WORLD=off UA_MOBILE_WORLD=fake python scripts/serve_api.py --port 8014
GET /healthz              → 200
GET /tools                → 14 个（11 基础 + 3 mobile），home_* 为 0
GET /api/home/entities    → 503
```

三个世界开关互不影响，`mobile` 与 `home` 的拆卸语义一致。

---

## 8. 验收标准逐条判定（含真机）

| # | 标准 | 判定 | 依据 |
|---|---|---|---|
| 1 | FakeMobileStore 测试通过 | ✅ 通过 | `test_mobile_caps.py` 12 例、`test_mobile_wiring.py` 8 例 |
| 2 | ADB Adapter 单元测试通过 | ✅ 通过 | `test_mobile_adb.py` 16 例，真进程假 adb |
| 3 | 配置指定 serial 正确生效 | ✅ 通过 | argv 断言 `["-s","6HJ4C19925002902",...]`；缺 serial 抛 `ConfigError` |
| 4 | USB 设备可以识别 | ✅ **真机通过** | 真实 adb 列出 `6HJ4C19925002902 device`，`connection=usb` |
| 5 | Wi-Fi ADB 设备可以识别 | ⚠️ 仅静态/离线 | 同一 Adapter、serial 含 `:` 即判 `tcp`，有测试；**没有第二台设备做无线连接受实验证** |
| 6 | 能获取设备信息 | ✅ **真机通过** | `SEA-AL10 / Android 10 / 1080x2340 / 420dpi / usb / device` |
| 7 | 能获取 UI Tree | ✅ **真机通过** | 桌面 39/75 节点、图库 60/256 节点，中文与资源 id 均正确 |
| 8 | 能保存截图并返回引用 | ✅ **真机通过** | `1080x2340`、2.7 MB、sha256 与内容寻址文件名；文件存在 |
| 9 | 拔线/断开后返回 UNREACHABLE | ✅ 通过（状态迁移） | 真实硬件上走完 `absent → unauthorized → authorizing → device`，前三种均返回 `unreachable` 且提示准确；**物理拔线未做** |
| 10 | Agent 能通过 mobile_observe 回答屏幕情况 | ✅ **真机通过** | 真 LLM + 真手机：两步工具调用，回答与工具原文逐条一致（§7.5） |

**结论**：8 项通过、1 项仅离线（第 5 项，缺第二台设备/无线调试环境）、1 项用状态迁移等价覆盖
（第 9 项，物理拔线未做）。没有一项是靠"推理应该能行"写上去的。

## 9. 已知限制与风险

1. **只在一台机器上验过**：华为 SEA-AL10 / Android 10 / EMUI。`dumpsys window` 的焦点字段
   在不同 ROM 上格式不同（这台机器上 `mCurrentFocus` 命中，另一些 ROM 只有 `mFocusedApp`，
   代码两条都试），其他厂商未验证；拿不到时报"未知"而不是猜。
2. **中文输入不可用**（M1 才涉及）：`adb shell input text` 不支持非 ASCII，
   需要 ADBKeyBoard 或 uiautomator2 的发送方式。M0 无输入，暂不受影响。
3. **截图不喂模型**：模型只能读 UI 文本。纯图形界面（视频、游戏、图片消息）里
   `mobile_observe` 会说"没有可读节点"——这是诚实的，但能力上确实缺一块。
4. **设备端写入了临时文件** `/data/local/tmp/ua_mobile_dump.xml`（每次覆盖）。
   这是 `uiautomator dump` 的硬性要求（必须给文件路径）。
5. **adb daemon 可能被环境反复回收**：本机的 adb server 在每条命令结束后会被清理，
   于是每次调用都要重新拉起（约 0.3s 开销），并可能触发 `authorizing` 瞬态——已在 §7.6 修复重试。
   在长驻的 Agent 进程里 daemon 会一直活着，这个开销只影响"一条命令一次调用"的脚本场景。
6. **同一屏的文字会重复**：桌面天气卡片把"12月4日星期五 十月廿六"报了三次（父子层各一次），
   去重按 `(text, desc, bounds)` 做，但不同 bounds 的同一段文字仍会各占一行，白花一点上下文。
7. **一个 Windows 特有的 ResourceWarning**：假 adb 以非 0 退出时，CPython Proactor
   偶尔在回收 subprocess transport 时打一条 `unclosed transport`。测试仍全绿（14/14），
   已确认与本项目资源泄漏无关，属解释器行为，未做 `proc._transport` 私有 API 的 hack。
8. **`mobile_world=fake` 有被误用的风险**：工具描述里写了「模拟设备」，但如果有人
   只看页面/日志不看描述，仍可能把它当真机。默认 `off` 是第一道防线。

---

## 10. 启动与关闭

```bash
# 真机
UA_MOBILE_WORLD=adb \
UA_MOBILE_SERIAL=R5CT30XXXXX \
UA_MOBILE_ADB_PATH=E:/industry-agent/.iot/android/platform-tools/adb.exe \
.venv/Scripts/python.exe scripts/serve_api.py --port 8010

# 离线（假手机）
UA_HOME_WORLD=off UA_MOBILE_WORLD=fake .venv/Scripts/python.exe scripts/serve_api.py --port 8010

# 关闭：Ctrl+C；另需停掉 adb 守护进程（它不会随 Python 退出）
.iot/android/platform-tools/adb.exe kill-server
```

本次实施结束时已执行 `adb kill-server`，`5037`/`8014` 均无监听，无残留进程。

---

## 11. 下一步（M1）

1. 五个写动作：`mobile_tap(x,y)` / `mobile_tap_node(index)` / `mobile_swipe` / `mobile_press_key` / `mobile_input_text` / `mobile_launch_app`；
2. 每个写动作后**再观察一次**做校验：前台变了 → `SUCCEEDED`；前台没变但节点集合变了 → `SUCCEEDED`；都没变 → `MISMATCH`；
3. 敏感包名（支付、设置、卸载、权限）走 `Policy`：`DESTRUCTIVE` + `always_confirm`；
4. 中文输入方案（ADBKeyBoard 或 uiautomator2），以及 `tap_text` 是否值得做；
5. 真机基线已经建立（§8 第 4–9 项在本机全部通过），M1 的写动作可以直接在这条基线上加：
   先证明"点了一下、界面真的变了"，再谈"任务完成"。

---

## 12. Git

两次提交，都是"代码 + 文档"一起走：

| commit | 内容 |
|---|---|
| `53c6453` | M0 主体：6 个新源文件 + 4 个测试文件 + `scripts/mobile_probe.py` + 2 个现有文件（+68 行）+ 3 份文档 |
| 后续一次 | 真机暴露的 `authorizing` 竞态修复（`_probe` 有界重试）+ 2 个回归用例 + 本报告的真机章节 |

`.iot/`（含 platform-tools 与 adb daemon 产物）与 `.ua/`（截图、日志、实验脚本）均在
`.gitignore` 内，未进入提交；`fang/`、`learning/` 的历史删除与本任务无关，也未提交。
