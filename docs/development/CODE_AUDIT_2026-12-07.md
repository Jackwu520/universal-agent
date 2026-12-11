# 代码体检报告

> **路径说明**：本文是 2026-12-07 的**快照**，其中 `src/universal_agent/<pkg>/...` 的写法是
> 重排前的布局。现在包已归入 `core/` / `agent/` / `app/` 三层，例如
> `src/universal_agent/product/runtime.py` → `src/universal_agent/app/product/runtime.py`、
> `src/universal_agent/worlds/web/` → `src/universal_agent/app/worlds/web/`。
> 当前布局以 [`docs/architecture/MAP.md`](../architecture/MAP.md) 为准（由 `tests/test_docs_layout.py` 守着不会过期）。

> 体检时间：2026-12-07　范围：`src/`、`frontend/src/`、`tests/`、`.iot/`、仓库卫生
> 手段：ruff 0.x（pyproject 自带配置）+ mypy `strict` + pyflakes + oxlint + `tsc -b`
> + pytest 全量 + 运行中服务实测 + 磁盘/重复度扫描。**不是读一遍凭感觉，是跑出来的。**

> **修复状态（2026-12-08）**：§1.1、§1.2、§2.1、§2.2、§4.1、§3.1 已修，见
> `25de094`（文档收口）与 `0db30dc`（源码补全 + /usage 修复）。修复后 `/usage` 实测
> 返回 `sessions=54 / turns=72 / total_tokens=5,052,587`（修前全是 0）。
> 剩下未做：§3.4 的三处代码级重复（3.4.1–3.4.3）、§3.5 文档下沉、§4.2 mypy 27 处、
> §3.6 拆文件。

---

## 0. 结论摘要

先给结论，省得你翻到最后一页。

**代码本身的质量比预期高得多。** 826 个用例全绿、`tsc -b` 零错误、TS 里一个 `any` 都没有、
`src/` 里没有一个裸 `except:`、没有一处 `TODO/FIXME`、没有可变默认参数、没有死模块（104 个文件全有引用）。
这说明写的时候是守规矩的。

**问题不在逻辑，在三个地方：**

| 严重度 | 问题 | 一句话 |
|---|---|---|
| **P0** | 用量统计永远返回 0 | `log.events()` 把 property 当方法调，`TypeError` 被 `except: continue` 吞了。**55 个会话，页面显示 0** |
| **P0** | 5 个测试函数重复定义 | 复制粘贴导致前面的定义被覆盖，**那 5 个测试从来没跑过** |
| **P1** | 9,030 行一方代码没进 git | 整个 `worlds/web/`、桌面壳、Goal 子系统、代码浏览器 UI 全是 untracked |
| **P1** | 190 MB 第三方仓库没进 `.gitignore` | `git add -A` 一次就把它们提交进去 |
| **P2** | 磁盘约 1 GB，可回收 ~600 MB | `runs/` 是草稿场，`dist/` 存了上一版整份副本 |
| **P2** | 7 份 `_clip`、2 份 `ApiError`、2 份扩展名表 | 纯复制粘贴，改一处漏六处 |

---

## 1. P0：真 bug

### 1.1 `/usage` 永远返回 0（已实测复现）

**现场**

```
GET /sessions → 55 个会话
GET /usage    → {"local": {"input_tokens":0, "output_tokens":0, "total_tokens":0,
                           "sessions":0, "turns":0}}
```

55 个会话，统计里 `sessions` 是 0。

**根因**　`src/universal_agent/product/runtime.py:474`

```python
for meta in await self.list_sessions():
    try:
        log = await self.open_session(meta.session_id)
        metrics = SessionMetrics.from_events(log.events())   # ← 这里
    except Exception:  # 单个坏会话不该让整个用量页打不开
        continue
    sessions += 1
```

`SessionLog.events` 是个 **property**，不是方法：

```python
# src/universal_agent/session/log.py:119
@property
def events(self) -> Sequence[SessionEvent]:
    return tuple(self._events)
```

所以 `log.events()` 等于 `tuple(...)()` → `TypeError: 'tuple' object is not callable`。
每一轮循环都在 `from_events` 之前就抛了，然后被 `except Exception: continue` 吃掉，
`sessions += 1` 一次都没执行。

**为什么测试没抓到**：`test_usage_reports_unsupported_provider` 断言的是
`total_tokens == 0`——测试环境里 0 个会话，循环体压根不进，正好也是 0。断言写成了
"等于空"，于是"永远是空"的 bug 完美通过。**这是典型的用实现反推断言。**

**修复**

```python
metrics = SessionMetrics.from_events(log.events)   # 去掉括号
```

外加把 `except` 收紧，别让它继续当遮羞布：

```python
except Exception as exc:  # 单个坏会话不该让整个用量页打不开
    _LOGGER.warning("用量统计跳过会话 %s：%s", meta.session_id, exc)
    continue
```

顺手补一条测试：造 2 个有 token 的会话，断言 `sessions == 2 and total_tokens > 0`。
现在的断言是 `== 0`，等于没测。

> 同类风险：`src/` 里 25 处宽泛 `except`，只有这一处是"吞掉 + 静默 continue"。
> 其余都记了日志或重新抛出，这部分是干净的。

---

### 1.2 五个测试函数重复定义，前面的从不执行

ruff `F811 redefined-while-unused` 报了 5 处，全是整块复制粘贴：

| 文件 | 重复位置 | 被覆盖的原始定义 |
|---|---|---|
| `tests/test_api_ui.py` | 347 行 | 300 行 `test_settings_masks_key_and_patch_preserves_comments` |
| `tests/test_api_ui.py` | 377 行 | 330 行 `test_settings_rejects_incomplete_config_without_writing` |
| `tests/test_api_ui.py` | 387 行 | 340 行 `test_usage_reports_unsupported_provider` |
| `tests/test_worlds.py` | 220 行 | 182 行 `test_web_group_is_toggleable` |
| `tests/test_worlds.py` | 242 行 | 204 行 `test_no_web_provider_means_no_web_tool` |

两段代码**逐字相同**（含注释和空行），约 90 行。Python 后定义覆盖前定义，
所以前面那 5 个函数是死代码：`pytest` 只收集到后面那份。

**危害**：不是"多跑了一遍"，是"少跑了一遍"。以后有人只改前面那份，
测试照样绿——因为跑的是后面那份没改的。

**修复**：删掉靠后的重复块（`tests/test_api_ui.py:347-393`、`tests/test_worlds.py:220-255`），
或删掉靠前的。建议保留靠前那份，因为它和相邻测试的分组更连贯。

---

## 2. P1：数据风险（比 bug 更要紧）

### 2.1 9,030 行一方代码没进 git

```
未跟踪的源码/配置文件：63 个，共 9,030 行
未跟踪的第三方仓库文件：1,685 个
```

一方代码总量 49,484 行，也就是说 **18% 的代码只存在于这台机器的工作区里**。
`git clone` 下来的是一个缺胳膊少腿的仓库：

| 未入库的子系统 | 文件 | 说明 |
|---|---|---|
| `src/universal_agent/worlds/web/` | 7 个 | **整个 Web World**（seam / http provider / extract / tools） |
| `src/universal_agent/visual/` | 3 个 | 图表工具（chart_bar / chart_line / diagram_flow） |
| `src/universal_agent/product/desktop.py` | 662 行 | 桌面壳（pywebview + WebView2） |
| `frontend/src/workspace/` | 641 行 + | 上一轮刚做的**代码浏览器** |
| `src/universal_agent/kernel/goal.py` 等 | 6 个 | Goal 子系统（kernel / session / tools 三处） |
| `src/universal_agent/execution/{handles,output,process}.py` | 3 个 | 进程句柄层 |
| `tests/` | 11 个 | `test_goal` / `test_drift` / `test_worlds` / `test_web_*` … |
| `scripts/` | 3 个 | `build_desktop` / `run_desktop` / `mobile_swipe_agent_e2e` |
| `voice-gateway/` | 整个目录 | 语音网关子项目（含自己的 docs / tests） |

**这是当前项目最大的风险**：硬盘坏一次、或者换台机器，这 9,030 行就没了。
而且 `worlds/web/` 这种"整个 World 都没入库"的状态，意味着别人 clone 下来后
`UA_WEB_PROVIDER=http` 会直接 `ImportError`。

**修复**

```bash
git add src frontend/src tests scripts voice-gateway pyproject.toml
git commit -m "feat: 补齐未入库的 Web World / desktop / goal / 代码浏览器"
```

`voice-gateway/` 要不要入库可以单独决定（它看起来是独立实验），
但 `src/` 和 `tests/` 没有任何理由不进。

---

### 2.2 190 MB 第三方仓库没被 `.gitignore` 挡住

`.gitignore` 挡了 5 个 vendored 仓库里的 3 个，漏了 2 个：

| 目录 | 体积 | 被 ignore？ | 实际被引用情况 |
|---|---|---|---|
| `deepseek-harness-master/` | 227 MB | ✅ | `ARCHITECTURE.md` 研究材料，`docs/research/DSH_ENGINEERING` 14 篇笔记的来源 |
| `deepseek-harness-master.zip` | 62 MB | ✅（`*.zip`） | **和上面那个目录是同一份东西**，解压后没删 |
| `xiaozhi-esp32-server-main/` | 189 MB | ❌ **漏了** | 只被 `voice-gateway/docs/*.md` 提到（那 4 篇文档本身也没入库） |
| `home-generative-agent-main/` | 31 MB | ✅ | 只在 `.ua/` 的旧 trace 里出现，**已无引用** |
| `mqtt-master/` | 14 MB | ✅ | 同上，**已无引用** |
| `phoneMcp-main/` | 1 MB | ❌ **漏了** | 只被 `.ua/audit_mcp.py` 提过，**已无引用** |

**风险**：`xiaozhi-esp32-server-main` 和 `phoneMcp-main` 现在在 `git status` 里是
`??` 状态。哪天顺手一个 `git add -A`，190 MB 第三方代码就进了历史——之后想删要
`filter-branch`，整个仓库重写。

**修复**

```gitignore
# 参考仓库与压缩包（只读资料，不入库）
xiaozhi-esp32-server-main/
phoneMcp-main/
.ua-shots/
.zcode/
```

另外 `deepseek-harness-master.zip`（62 MB）和目录内容重复，建议删掉 zip——目录还在，
需要重新打包随时可以打。

---

## 3. P2：冗余（可以量化，也可以直接删）

### 3.1 磁盘：约 1 GB，可回收 600 MB+

| 目录 | 体积 | 性质 | 建议 |
|---|---|---|---|
| `runs/` | 313 MB | **草稿场**，不是会话日志 | 见 3.2 |
| `deepseek-harness-master/` + `.zip` | 289 MB | 参考仓库 + 重复压缩包 | 留目录，删 zip |
| `xiaozhi-esp32-server-main/` | 189 MB | 未被引用的参考仓库 | 挪出仓库或删 |
| `dist/` | 143 MB | 打包产物 | 见 3.3 |
| `build/` | 37 MB | PyInstaller 中间产物 | 可删，可重建 |
| `.iot/venv/` | 31 MB | PlatformIO 独立 venv | 已 ignore，保留 |
| `home-generative-agent-main/` | 31 MB | 无引用 | 删 |
| `mqtt-master/` | 14 MB | 无引用 | 删 |
| `.git/` | 7 MB | — | — |

### 3.2 `runs/` 不是会话日志，是草稿场

`runs/` 里有 73 个顶层条目，全部 `_` 开头：`_ab2.py`、`_argdocs.py`、`_cmp.py`、
`_dupesc.py`、`_loop_probe.py`、`_pt1`/`_pt2`/`_pt3`……还有 **6 个打包尝试**：

```
_pkg  _pkg2  _pkg_home  _pkg_home2  _pkgwork  _pkgwork2
```

里面躺着 200 个 `.pyd`、112 个 `.dll`（PyInstaller 的产物）、2,814 个 `.json`、430 个 `.py`。

`.gitignore` 里 `runs/` 的注释写的是"会话日志（运行时产物）"，但实际是调试脚本和
打包实验的垃圾桶。会话日志真身应该在 `.ua/`。

**建议**：`runs/` 只留最近 3 天，其余删；把 `_pkg*` 系列一次性清掉。
要保留的调试脚本挪进 `scripts/debug/` 并改名（去掉 `_` 前缀）。

### 3.3 `dist/` 存了上一版整份副本

```
57 MB  dist/UniversalAgent              ← 当前版
57 MB  dist/_prev-0.1.0                 ← 上一版，整份复制
29 MB  dist/UniversalAgent-0.1.0-win64.zip
```

`_prev-0.1.0` 是打包脚本留下的"回滚副本"，但 `dist/` 整体已在 `.gitignore` 里，
本来就不入库，留副本没有意义。删 `_prev-0.1.0` 立刻回收 57 MB。

### 3.4 代码级重复（复制粘贴）

#### (1) `_clip` 写了 7 遍

| 文件 | 行 | 实现差异 |
|---|---|---|
| `kernel/goal.py` | 118 | `strip()` + 默认 40 |
| `session/commands.py` | 122 | `strip()` + 默认 60 |
| `runtime/compact.py` | 104 | `strip()` |
| `worlds/mobile/dump.py` | 193 | `strip()`，if 展开 |
| `product/summary.py` | 136 | `" ".join(text.split())`（多一步折叠空白） |
| `tools/builtin/task.py` | 79 | 后缀是 `…（已截断…）` |
| `worlds/mobile/attribution.py` | 135 | 无 `strip()`，用模块常量 |

7 份里有 5 份是同一个函数。放 `kernel/text.py` 一个 `clip(text, limit, suffix="…", collapse=False)` 就够。
现在的问题是：以后想把省略号换成 `...`，得改 7 个地方。

#### (2) 前端两套 API 客户端

`frontend/src/lib/api.ts` 和 `frontend/src/lib/homeApi.ts` 各自定义了：

```ts
export class ApiError extends Error { ... }        // api.ts:18  /  homeApi.ts:17  逐字相同
async function request<T>(path, init): Promise<T>  // api.ts:32  /  homeApi.ts:27
```

而且两份实现**行为不一致**，后者是两个真缺陷：

| 差异 | `api.ts` | `homeApi.ts` |
|---|---|---|
| 连不上后端 | 抛 `ApiError(0, OFFLINE_HINT)`，告诉用户"关掉窗口重开" | 直接让 `fetch` 的 `TypeError: Failed to fetch` 冒出去，**用户看到一句英文** |
| `204 No Content` | `if (response.status === 204) return undefined` | **没有**，直接 `response.json()` → `SyntaxError: Unexpected end of JSON input` |
| 错误体解析 | 先取 text 再试 JSON（能处理代理返回的 HTML） | 直接 `response.json()`，HTML 错误页会抛 `SyntaxError` 而不是 `ApiError` |

Home 世界现在没有 204 接口，所以第 2 条还没炸；但第 1、3 条已经在生效——
家居页断线时用户拿到的是一句英文 `Failed to fetch`，而对话页拿到的是中文指引。

**修复**：删掉 `homeApi.ts` 里的 `ApiError` 和 `request`，改 `import { ApiError, request } from './api'`
（把 `request` 从 `api.ts` 里 `export` 出来）。

#### (3) 文件扩展名映射写了两份

| 位置 | 内容 |
|---|---|
| `frontend/src/lib/lang.ts:64` | `BY_EXT`：50+ 扩展名 → highlight.js 语言 id |
| `frontend/src/components/FileBadge.tsx:21` | `badgeCategory`：5 个分类，各带一份硬编码扩展名数组 |

`lang.ts` 里的 `langOf()` 和 `FileBadge` 里的 `extensionOf()` 又是两份同样的
"取最后一个点之后"的逻辑（连 `dot < 0 || dot === name.length - 1` 的边界判断都一样）。

结果：新增一种语言要改 2 个文件、3 处；改一处漏一处，就会出现
"徽标显示 TS 但高亮按 plaintext 处理"这种诡异现象。

**修复**：`FileBadge` 改成 `import { langOf } from '../lib/lang'`，按 `langOf(name).id`
映射到 5 个分类色，删掉自己的 `extensionOf`。

### 3.5 文档冗余又长回来了

上一轮刚把根目录 34 个 md 清到 3 个，但同类问题在下一层原样存在：

```
.iot/mobile_world/    10 个 M*_REPORT.md / M*_AUDIT.md / M*_ACCEPTANCE_REPORT.md
.iot/mobile_runtime/   4 个 M2_*.md
voice-gateway/docs/    4 个 0x-*.md（且整个目录未入库）
docs/design/           3 个（2 个未入库）
docs/research/DSH_ENGINEERING/  14 个（这是有价值的研究笔记，保留）
```

`.iot/mobile_world` 下那 10 个是 M1/M15 的一次性验收报告，和根目录被删掉的那批同性质。
**建议**：验收结论合并进 `.iot/mobile_world/README.md` 的"验收记录"一节，其余删掉。

### 3.6 单文件过大

| 文件 | 行数 | 说明 |
|---|---|---|
| `frontend/src/styles.css` | 3,684 | 一个全局样式表装整个应用（487 个选择器，19 个选择器重复定义，12 组属性块重复 4–7 次） |
| `src/.../worlds/mobile/caps.py` | 2,393 | 手机世界 12 类动作挤在一个文件 |
| `src/.../worlds/mobile/verify.py` | 1,199 | |
| `src/.../worlds/mobile/adb.py` | 1,153 | |
| `src/.../product/runtime.py` | 1,041 | 组装所有 World / MCP / Connector |

不急着拆，但 `styles.css` 建议按域切开（`styles/chat.css`、`styles/home.css`、`styles/workspace.css`），
因为它是唯一一个"改动冲突率极高"的文件——两个人同时改前端几乎必然冲突。
重复的 12 组属性块（`background: var(--bg-hover); color: var(--text);` 出现 7 次）
可以提成 `.is-active` 之类的工具类。

---

## 4. P3：规范类（都能自动修）

### 4.1 ruff：22 个

```
10  I001  unsorted-imports        [*] 自动修
 5  F811  redefined-while-unused  ← 就是 §1.2 那 5 个重复测试，要手工删
 3  F401  unused-import           [*] 自动修
 2  UP017 datetime-timezone-utc   [*] 自动修
 1  UP012 unnecessary-encode-utf8 [*] 自动修
 1  F841  unused-variable         [*] 自动修
```

`[*]` 的 16 个可以直接：

```bash
.venv/Scripts/ruff.exe check src tests --fix
```

剩下的 5 个 F811 按 §1.2 手工删。

明细里两处值得单独看：

- `src/universal_agent/visual/charts.py:96` —— `width, height = 600, 250`，`width` 再没被用过，
  因为折线图把右边界硬编码成了 `right = 640`。不影响渲染，但这个 `width` 是个**假参数**，
  看代码的人会以为改它能让图变宽。
- `src/universal_agent/worlds/web/providers/http.py:26` —— `WebProvider` 导入未使用。
  它是协议，靠结构化子类型自动满足，导入只为"读代码时能对照"。加个 `# noqa: F401` 或删掉。

### 4.2 mypy `strict`：27 个，集中在 3 个文件

| 文件 | 数量 | 性质 |
|---|---|---|
| `visual/charts.py` | 21 | `ToolDefinition(..., **common)` 里 `common` 是 `dict[str, object]`，展开后每个参数都对不上。类型系统在这里完全失效——**真正的问题是 `**common` 这个写法**，改成显式 kwargs 或 `_tool(...)` 工厂函数，21 个错一起消失 |
| `execution/handles.py` | 3 | ① `set[asyncio.Future[object]] = {done_wait}`，`Task[bool]` 与 `Future[object]` 不协变，改成 `set[asyncio.Future[Any]]`；② **`def list(self) -> list[ExecHandle]`**——类里有个方法叫 `list`，注解里的 `list` 会被解析成这个方法本身，`typing.get_type_hints()` 会炸。改 `builtins.list` 或把方法改名 `items()` |
| `product/runtime.py` | 3 | ① `definitions` 从 `tuple` 变 `list`（324 行）；② `HttpFetchProvider` 缺 `WebProvider.search` 成员（352 行，见下）；③ **§1.1 那个 bug**（474 行） |

**`runtime.py:352` 值得单独说**：mypy 报

```
Argument 1 to "register" of "WebSeam" has incompatible type "HttpFetchProvider";
expected "WebProvider"
note: "HttpFetchProvider" is missing following "WebProvider" protocol member: search
```

`WebSeam.register()` 接收的是 `WebProvider` 协议，协议要求 `search` 方法，
但 `HttpFetchProvider` 只实现了 `fetch`。现在没炸，是因为**代码里还没人调 `provider.search`**。
一旦有人按协议去调 `search`，就是 `AttributeError`。这是"类型检查提前发现的未来 bug"，
属于 mypy 帮上忙的典型例子。

修法二选一：给 `HttpFetchProvider` 补 `search`（抛 `WebError` 声明不支持），
或者把协议拆成 `FetchProvider` / `SearchProvider` 两个。

### 4.3 oxlint：8 个 warning，0 error

| 规则 | 数量 | 位置 |
|---|---|---|
| `react(set-state-in-effect)` | 5 | `App.tsx:164,219`、`home/Dashboard.tsx:151,157,182`、`home/DeviceDetail.tsx:62`、`home/useSamples.ts:43` |
| `react(only-export-components)` | 3 | `App.tsx`、`ToolCard.tsx:27`、`components/Icon.tsx` |

`set-state-in-effect` 不是错误，是"会多渲染一轮"。5 处都在"数据拉回来之后同步状态"，
属于可接受用法，但 `App.tsx:219` 那处（URL 里的 `?session=` → `openSession`）值得改成
`useMemo` 派生或直接初始化，因为它会在首帧多跑一次会话加载。

`tsc -b` 零错误，TS 里零 `any`——这部分没有可挑的。

---

## 5. 修复清单（按性价比排序）

| # | 动作 | 成本 | 收益 |
|---|---|---|---|
| 1 | `log.events()` → `log.events`，并给 `except` 加日志；补一条真断言测试 | 5 分钟 | 用量页从"永远 0"变成能用 |
| 2 | 删掉 2 段重复测试块（`test_api_ui.py:347-393`、`test_worlds.py:220-255`） | 5 分钟 | 5 个测试开始真正执行 |
| 3 | `git add src frontend/src tests scripts` 并提交 | 10 分钟 | 9,030 行代码不再裸奔 |
| 4 | `.gitignore` 补 `xiaozhi-esp32-server-main/`、`phoneMcp-main/`、`.ua-shots/`、`.zcode/` | 2 分钟 | 堵住 190 MB 误入库 |
| 5 | `ruff check --fix`（16 个自动修） | 1 分钟 | import 排序、时区别名统一 |
| 6 | 删 `dist/_prev-0.1.0`、`deepseek-harness-master.zip`、6 个 `runs/_pkg*` | 3 分钟 | 回收 ~180 MB |
| 7 | `homeApi.ts` 复用 `api.ts` 的 `request` / `ApiError` | 20 分钟 | 家居页断线提示变中文，顺带修 204 崩溃 |
| 8 | `FileBadge` 复用 `langOf` | 15 分钟 | 扩展名映射单点维护 |
| 9 | `_clip` 抽到 `kernel/text.py` | 20 分钟 | 7 → 1 |
| 10 | `charts.py` 的 `**common` 改工厂函数 | 30 分钟 | mypy 错从 27 降到 6 |
| 11 | `handles.py` 的 `def list` 改名 | 10 分钟 | 去掉 `get_type_hints` 地雷 |
| 12 | `.iot/mobile_world` 10 个验收报告合并进 README | 15 分钟 | 文档回到可控 |

前 6 条加起来不到半小时，把 P0 和 P1 全清掉。

---

## 附：本次体检的原始数据

```
一方代码        49,484 行 / 207 文件（src 23,518 + frontend 9,371 + tests 14,829 + .iot/mobile_world）
未入库一方代码   9,030 行 / 63 文件
pytest          826 通过 / 4 跳过 / 0 失败
tsc -b          0 错误
oxlint          8 warning / 0 error（38 文件）
ruff            22 错误（16 可自动修）
mypy strict     27 错误 / 3 文件（104 文件受检）
裸 except:       0
TODO/FIXME       0
TS any           0
死模块           0（104 个 src 文件全部有引用）
```
