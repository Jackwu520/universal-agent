# Universal Agent 前端现状说明（交接给 AI · 2026-12-17）

> 用途：把前端当前状态一次性讲清楚，方便另一个 AI 接手「鲸鱼娘（案头鲸阿墨）升级」。
> 仓库工作区：`C:/Users/admin/WorkBuddy/Worktrees/industry-agent/main-0bff66d5`（主仓 `E:/industry-agent`），前端在 `frontend/`。
> 前端是纯前端 SPA（React 19 + TypeScript 7 + Vite 8），无路由库、无状态库；后端由 Python（FastAPI）提供，桌面端用 Edge `--app` 窗口打开本地产物。
> **注意：工作区里全部改动尚未 commit；`frontend/node_modules` 目前未安装在工作区（主仓 `E:/industry-agent/frontend/node_modules` 有依赖，可重建 junction 或直接 `npm install`）。**

---

## 1. 运行方式

- **桌面端**：`python -m universal_agent.interfaces.desktop.desktop` 启动 Python 后端，静态托管 `frontend/dist`，随机端口（上次为 `http://127.0.0.1:57702`），再以独立 profile 的 `msedge.exe --app=<url> --window-size=1200,820` 打开窗口（也可选 webview = 内嵌 pywebview 的壳）。
- **开发态**：`cd frontend && npm run dev`（Vite 5173），把 `/sessions /tools /skills /workspace /healthz /api` 代理到 `UA_BACKEND`（默认 `http://127.0.0.1:8000`）。生产态同源，无代理。
- **构建**：`npm run build`（= `tsc -b && vite build`）；lint：`npx oxlint src`（规则仅 `react/rules-of-hooks: error`、`react/only-export-components: warn`）。
- 依赖：`react` / `react-dom` 19、`react-markdown` + `remark-gfm` + `rehype-highlight` + `highlight.js` + `dompurify`；开发依赖 `vite 8`、`typescript ~7`、`oxlint`。

### 启动桌面端（bash）

```bash
cd <工作区>
export PYTHONPATH="<工作区>/src" UA_UI_DIR="<工作区>/frontend/dist" UA_HOME_WORLD="mqtt" UA_HOME_TOPIC_PREFIX="home_test"
E:/industry-agent/.venv/Scripts/python.exe -m universal_agent.interfaces.desktop.desktop --log-level INFO
```

---

## 2. 文件地图（`frontend/src`）

| 文件 | 行数 | 职责 |
|---|---:|---|
| `App.tsx` | 806 | 总控：会话、对话流、目标/计划、审批、文件抽屉、设置、主题、权限、`fishMood` |
| `styles.css` | 6770 | 全部样式（26 个编号章节，见 §5） |
| `components/Fish.tsx` | 710 | **案头鲸阿墨**：渲染、说话、动作、拖动吸附、饱腹/缩体、饥饿提醒、账本手势 |
| `components/fishBrain.ts` | 229 | 鱼的纯逻辑与文案池：三档频率、动作池、台词、饱腹读写/消化、吸附位置 |
| `components/QuotaCard.tsx` | 191 | 「阿墨的账本」浮卡（模型额度 + 本机累计） |
| `components/Composer.tsx` | 123 | 输入台：textarea、发送/停止、权限选择、`<Fish>`、`<QuotaCard>`、「阿墨账本」按钮 |
| `components/ProcessBlock.tsx` | 169 | 一轮思考/工具过程的折叠摘要行 + 展开体 |
| `components/Message.tsx` | — | `UserMessage` / `AssistantMessage(mode)` / `NoteMessage` / 复制按钮 |
| `components/ToolCard.tsx` | 118 | 工具调用账目卡（错误自动展开） |
| `components/SettingsDialog.tsx` | 828 | 设置对话框，四个标签：模型与额度 / 能力与工具组 / 外观 / 高级；外观里含案头鲸三档 |
| `components/FileDrawer.tsx` | 356 | 右侧滑出只读文件抽屉：文件树 + 预览 + 代码高亮 |
| `components/Sidebar.tsx` | 234 | 会话台账（新建/改名/删除/切换、工作区切换） |
| `components/Icon.tsx` | 144 | 内联 SVG 图标集 |
| `components/Markdown.tsx` / `CodeView.tsx` / `FileBadge.tsx` / `WidgetView.tsx` / `ApprovalDialog.tsx` / `GoalBar.tsx` / `TodoBar.tsx` / `PermissionPicker.tsx` | — | 渲染与对话辅助件 |
| `lib/chat.ts` | 679 | 对话 reducer：历史回放 `rebuild`、SSE 帧 `applyFrame`、`timelineOf`、轮次元数据 |
| `lib/types.ts` | 371 | 后端接口、SSE 帧、会话事件的 TS 类型 |
| `lib/api.ts` | 208 | `fetch` 封装（含离线文案）、`streamTurn`（POST SSE 手工分帧） |
| `lib/bus.ts` / `goal.ts` / `todo.ts` / `summary.ts` / `lang.ts` | — | 事件名、目标/计划解析、摘要与语言映射 |
| `home/*` | — | 「家里」页：`HomeApp`、`Dashboard`、`DeviceDetail`、`SystemStatus`、`Sparkline`、`useSamples`、`shared.ts` |
| `lib/homeApi.ts` / `homeTypes.ts` | — | 家居世界 HTTP 与类型 |
| `main.tsx` | 118 | 挂载、白屏 ErrorBoundary、`?reset=1` 清本地状态 |
| `public/whale-girl.png` | 542×620 RGBA | **阿墨当前唯一素材（单张静态抠图）**；同作 favicon |

---

## 3. 页面结构与 URL 入口

两个目的地（顶栏）：**对话** / **家里**（仅当 `GET /api/home/status` 返回 `home_world.enabled` 才出现入口）。

对话页（方案 A「净台」）：顶栏 → 左侧会话台账（≤900px 变抽屉）→ 对话列（`.chathead` 会话标题 → 消息流 → `.composer` 输入台）。对话列上还有条件出现的 目标条、计划条、错误条、审批弹窗；文件抽屉从右侧滑出；设置对话框全局一层。输入台内部自下而上：`.composer__box`（textarea + 发送/停止）→ 上面是 `<Fish>`（阿墨趴在输入框上沿）与 `<QuotaCard>`（浮卡），底部 `.composer__footer`（权限、阿墨账本按钮、快捷键提示）。

**URL 参数（App.tsx 手动读写 `history.replaceState`）**

| 参数 | 含义 |
|---|---|
| `?view=home` | 直接打开「家里」 |
| `?session=<id>` | 打开指定会话 |
| `?file=<path>` / `?browse=1` | 对话里滑出文件抽屉并预览该文件 / 开在目录树上（≤720px 忽略） |
| `?settings=model\|caps\|look\|advanced` | 打开设置对应标签（`settings=1` 等同 model） |
| `?theme=light\|dark` | 强制主题（优先于本地记忆） |
| `?permission=...` | 初始权限档 |
| `?reset=1` | 挂载前清掉 `ua.theme` / `ua.theme.chosen` / `ua.permission` 并从地址栏去掉 |

**主题**：`<html data-theme="light|dark">`，`index.html` 首帧内联脚本先定主题，规则 = `?theme=` > 亲手选过的（`ua.theme.chosen=1`）> 默认深色；`App.tsx` 的 `readTheme()` 必须与之保持一致。

**localStorage 键**：`ua.theme`、`ua.theme.chosen`、`ua.permission`、`ua.fish.mode`（`lively|quiet|off`）、`ua.fish.anchor`（`left|right|corner`）、`ua.fish.belly`（`{bowls, at}`）、旧键 `ua.fish.fed`（仅迁移用）。

---

## 4. 数据流与状态

- **接口**（`lib/api.ts`）：`GET /healthz`、`GET|POST /sessions`、`GET|PATCH|DELETE /sessions/{id}`、`POST /sessions/{id}/cancel`、`GET /sessions/{id}`、`GET /sessions/{id}/approvals`、`POST /sessions/{id}/approvals/{callId}`、`GET /tools`、`GET /worlds`、`POST /worlds/{name}`、`GET /settings`、`PATCH /settings`、`GET /usage`、`GET /skills`、`GET|POST /workspaces`、`POST /workspace/switch`、`GET /workspace/tree?path=`、`GET /workspace/file?path=`；另有 `POST /sessions/{id}/stream`（`streamTurn`，fetch 读 SSE，body `{text, permission}`）与 `GET /api/home/status`。
- **SSE 帧**（`{type, data}`）：`agent/turn-start`、`agent/step-start`、`agent/chunk`（`block-start | text-delta | reasoning-delta | tool-call-delta | block-end | usage | finish`）、`agent/assistant`、`agent/tool-start`、`agent/tool-finish`、`agent/compacted`、`agent/drift`、`agent/notice`（含合成错误帧 `{text, source:"error"}`）、`agent/turn-end`（`reason`：`completed|aborted|blocked|error…`）。
- **对话模型**（`lib/chat.ts`）：`ChatState = { items, turns: Record<number, TurnMeta>, finished }`；条目 `UserItem | AssistantItem | ToolItem | NoteItem`，过程条目都带 `turn`；`TurnMeta{id,status,reason,error,startedAt,endedAt,steps}`，`TurnStatus = running|done|error|stopped|blocked|incomplete`。历史会话（`session.jsonl` 事件）走 `rebuild()` 从 `ts` 算起止与步数；实时走 `applyFrame()`。`timelineOf(state)` 把连续同一轮的过程条目合成一段渲染为 `<ProcessBlock>`；`user` / `turn<=0` 的注记（`agent/notice`、不归属的 compaction）独立成条。
- **过程折叠规则**：运行中默认展开、`turn-end` 后自动折叠（用户手动选择随 running 状态失效）；胶囊摘要 = 状态图标 + 状态词 + `N 步 · M 个工具 · 耗时` + 展开/收起提示；`error / blocked / stopped / incomplete` 的摘要行始终可见并在摘要里显示错误文案；纯回答无过程不显示摘要行；回答气泡渲染在 `.process` 块外。`finish` 动作（发送 `finally`）把仍在 `running` 的轮兜底为 `done/error/stopped`。
- **案头鲸心情**：`App.tsx` 计算 `fishMood: FishBaseMood`，优先级 `approvals.length>0 → 'approval'` > `error → 'error'` > `toolRunning → 'tool'` > `streaming → 'streaming'` > `doneUntil > Date.now() → 'done'` > `'idle'`；成功完成后 `doneUntil = Date.now()+4200`，到点归零。传入 `<Composer fishMood=…>` → `<Fish mood=…>`。
- **权限**：`PermissionPicker` 三档（本轮跟随 body 的 `permission`，不写服务端）；`allow` 时输入台加 `composer--loose`（左缘朱砂线）。

---

## 5. 视觉设计系统

**来历**：最初是「值班簿 / Operator's Ledger」（纸面三阶 + 墨色三阶 + 松烟绿 + 朱砂 + 琥珀，宋体标题/等宽记账/黑体正文，带脊线与页边印章的台账式对话）。随后在文件末尾追加了 **§23「鲸鱼娘皮肤（maid-atelier 深海女仆）」** 整体覆盖成蓝白纸面 + 皇家蓝 + 玫红蝴蝶结 + 金饰 / 深海夜蓝，令牌本身已换成鲸鱼色；前面章节保留旧结构和类名。

**色板（`§1 令牌`）**

| 语义 | 亮色 | 暗色 |
|---|---|---|
| `--paper` / `--surface` / `--sunken` | `#eef3fb` / `#ffffff` / `#e3ecfa` | `#0c1832` / `#132548` / `#081327` |
| `--ink` / `--ink-2` / `--ink-3` | `#15264a` / `#40567f` / `#687c9f` | `#eef4ff` / `#b6c9e9` / `#7f96bf` |
| `--rule` / `--rule-2` | `#d0def3` / `#b4c8e8` | `#243c68` / `#365389` |
| `--moss`（主交互蓝）/ `--moss-soft` / `--on-moss` | `#2f5bb7` / `#e1ecff` / `#fff` | `#85b7ff` / `#18305c` / `#0b1a36` |
| `--seal`（朱砂→玫红）/ `--seal-soft` | `#c25672` / `#fae8ee` | `#f09ab0` / `#3a1f30` |
| `--amber` / `--ok` / `--danger` / `--info` | `#a3751f` / `#2a7a8f` / `#b8324b` / `#2f6fc4` | `#e9bd63` / `#7fd6c8` / `#f48fa2` / `#8cc8f5` |
| 皮肤专用 `--whale-navy / deep / blue / sky / cyan / gold / lace` | `#1b315c` `#122448` `#3f74cf` `#8fc7f0` `#3fb8c9` `#c9a25a` `#ffffff` | `#1b315c` `#0e1e3d` `#4f86d9` `#9cc7f0` `#59d8d2` `#d9b46a` `#e8f1ff` |

**字体**：`--serif`（思源宋体/华文宋体：标题与结论）、`--sans`（Noto Sans SC/苹方/雅黑：正文与 UI）、`--mono`（JetBrains Mono/Cascadia：记账数字、标签、代码）。

**styles.css 章节地图（行号为当前近似值）**

| 段 | 起始行 | 内容 |
|---|---|---|
| §1 | 16 | 令牌（字体、亮/暗色、`--whale-*`） |
| §2–3 | 121 / 242 | 基础工具类、外框布局 |
| §4–5 | 283 / 554 | 侧栏会话台账、顶栏（对话/家里 目的地标签） |
| §6–8 | 891 / 1018 / 1160 | 目标条、计划条、错误条 |
| §9 | 1181 | 对话体：脊线、头像/印章、消息气泡、Markdown 内 `.md` |
| §10–12 | 1464 / 1717 / 1910 | Markdown、工具账目卡、内联图表 |
| §13 | 1947 | **输入台与权限**（`.composer*`、`<Fish>` 基础定位与状态姿势、气泡、米粒、窄屏缩放） |
| §14–18 | 2590–3236 | 按钮/徽标、浮层对话框、设置面板、文件抽屉、文件树/查看器/代码视图 |
| §19 | 3784 | 家里（Virtual Home） |
| §20 | 4397 | 动效 |
| §21 | 5028 | 响应式（注意编号顺序） |
| §22 | 4454 | 方案 A「净台」：对话页眉、设置对话框、文件抽屉 |
| **§23** | **5393** | **鲸鱼娘皮肤覆盖层**（亮暗渐变顶栏、金线、蕾丝、侧栏深海军蓝、圆头像、气泡圆角、空态、发送钮、点阵光晕等） |
| **§24** | **5778** | **案头鲸互动**：气泡白蕾丝、9 种动作 keyframes、摸头爱心、落位回弹、拖动、三点吸附、频率设置卡片、≤720 媒体段 |
| **§25** | **6343** | **过程折叠** `.process*`：胶囊摘要行、状态色、展开体左虚线、内层 margin 归零、≤900/≤720 响应 |
| **§26** | **6514** | **阿墨的账本** `.fishcard*`：`.composer__inner{position:relative}`、「阿墨账本」按钮、浮卡、暗色边色、≤720 撑满左右 10px、≤380 隐藏按钮字 |

**改样式注意（踩过的坑）**
- §23–§26 是追加在文件末尾的覆盖层，源码顺序靠后；写新规则时别用低特异性选择器去改它们，优先在同一层追加或提高特异性。
- 媒体查询之后不要写裸定位/显示覆盖：`.sidebar{position:relative}` 只能在 `@media (min-width:901px)` 里写（否则盖掉 ≤900 的 `fixed` 抽屉）；不要给 `.msg__avatar` 写 `display:block`；不要重复 `.composer__inner` 的 padding。
- 断点：`≤900px` 侧栏变抽屉；`≤720px` 手机（文件预览关闭、鱼整体 `scale(.62)` 原点左下、过程块缩进归零）；`≤380px` 隐藏账本按钮文字；`@media (hover:none)` 常显按钮；`prefers-reduced-motion: reduce` 保留终态不播动画（鱼的逻辑层也读它：只配台词不位移）。
- 已有 keyframes：`spin`、`blink`、`breathe`、`fish-bubble-in`，以及 §24 里各动作（look / stretch / hum / beg / burp / sway / sigh / hop / spin 等，作用于整张立绘的倾斜、翻弹、位移）。
- `Icon` 可用图标名：`plus, search, x, menu, home, message, panel, sun, moon, pencil, trash, arrowUp, stop, check, refresh, expand, collapse, copy, chevronDown, chevronRight, alert, loader, sparkles, zap, sliders, folder, folderOpen, file, settings`。

---

## 6. 案头鲸「阿墨」解剖（升级重点）

### 6.1 现状一句话
一只**静态 PNG 抠图**（`/whale-girl.png`，542×620 透明底）趴在输入框上沿/屏幕右下。没有 Live2D、没有骨骼、没有音频播放（说话 = 文字气泡，逐字打出）。全部「动起来」都靠 **CSS transform/keyframes + JS 状态机 + localStorage**。

### 6.2 挂载位置与 DOM 结构
`Composer.tsx` 的 `.composer__inner` 内、`.composer__box` 之前渲染 `<Fish …>` 和 `<QuotaCard …>`。`.fish` 自身 `position:relative; height:78px; pointer-events:none`，`.fish__btn` 绝对定位 `left:6px; bottom:-10px; width:80px; height:92px; z-index:2`（探出到输入框上方）。

```html
<div class="fish fish--{shown} fish--anchor-{left|right|corner}
            [is-eating|is-petting|is-dragging|is-landing] [fish--act-{kind}]"
     data-anchor="left|right|corner" data-action="{kind|''}"
     data-belly="3.00" data-hungry="0|1"
     style="--fish-fat:1.3; --fish-amp:0.898; --fish-slow:1.13">
  <button class="fish__btn" aria-label="喂阿墨一口白米饭（饱腹 15%）" title="点一下喂白米饭 · 双击看模型额度 · …">
    <span class="fish__grow" style="transform: scale(1.300)">   <!-- 体型：fat 倍 -->
      .fish__bubbles ×4（思考气泡） · .fish__seal「批」（等批准印章） · .fish__busy（工具转圈）
      .fish__zzz（打盹） · .fish__pellet（米粒，key 绑定 belly 弹一次） · .fish__hearts（摸头爱心）
      <span class="fish__bob"><span class="fish__tilt"><img class="fish__img" src="/whale-girl.png"/></span></span>
    </span>
  </button>
  <!-- 气泡不在 btn 内：z-index:8，白蕾丝底 + 蓝边 + 小尾巴；定位随 anchor 变化 -->
  <span class="fish__bubble"><!-- <BubbleText> 32ms/字逐字显示 --></span>
  <!-- 拖动时显示三个吸附圆环 -->
  <span class="fish__docks"><i class="fish__dock--left/right/corner"/></span>
</div>
```

- 锚点：`left`（输入框左，默认）/ `right`（输入框右，`.fish--anchor-right .fish__btn{left:auto;right:6px}`）/ `corner`（**页面内** `position:fixed; right:22px; bottom:20px; z-index:40`，不是 OS 级桌宠）。窄屏 ≤720 整只 `scale(.62)` 原点左下；右/角落吸附时 `.fish__grow` 原点改 `100% 100%` 防止变大顶出屏幕；角落气泡尾巴 `right:60px`。
- 层级：`fish__btn` z2、气泡 z8、吸附提示 z9、corner 按钮 z40、账本浮卡 z35、遮罩/对话框更高。
- **JS 设置的 CSS 变量**：`--fish-fat`（1–3）、`--fish-amp`（动作幅度）、`--fish-slow`（动作慢速）、`--fish-drag-x/--fish-drag-y`（拖动位移）。

### 6.3 Props 与状态派生（`Fish.tsx`）

```ts
export type FishBaseMood = 'idle' | 'streaming' | 'tool' | 'approval' | 'error' | 'done'
interface FishProps {
  mood: FishBaseMood
  typing?: boolean          // 输入框有字：歪头看光标，不自言自语
  onPoke?: () => void       // error 时点鱼 = 扶正（清错误条）
  paused?: boolean          // 账本打开时：闭嘴 + 不做自主动作
  onQuota?: () => void      // 双击鱼：开关「阿墨的账本」
}
```
内部 `shown = mood === 'idle' ? (asleep ? 'sleep' : typing ? 'typing' : 'idle') : mood`，类名 `fish--{shown}`（CSS 姿势：`typing/streaming/tool/approval/error/done/sleep/is-eating` 各自变换立绘）。错误态点击走 `onPoke` 不喂饭；`error` 态下双击无效。

### 6.4 行为时间线与常量（全部在 `Fish.tsx` / `fishBrain.ts`）

| 项 | 值 | 说明 |
|---|---|---|
| 打字机气泡 | 32ms/字；寿命 `len*32 + 2200 + len*100` ms | `BubbleText` 逐字；`speak()` 统一出口，返回是否真说出口 |
| 同一句去重 | `LINE_COOLDOWN_MS = 45s` | `lineMemoryRef` |
| 两次主动自言自语 | `AUTO_SPEECH_GAP_MS = 40s` | |
| 空闲判定 | `IDLE_GAP_MS = 6s`（键鼠/触摸/滚动/聚焦/mood 变化都刷新 `activityRef`，并派发 `ua:fish-wake` 唤醒） | |
| 打盹 | `SLEEP_AFTER_MS = 90s` 无操作 → `asleep`，`fish--sleep` + `.fish__zzz`；暂停说话/动作/饥饿提醒；任意键鼠/滚动/聚焦/`ua:fish-wake` 唤醒 | |
| 空闲动作间隔 | `nextIdleDelay`：lively 12–35s，quiet 40–90s，heavy（`fat ≥ 2.8`）×1.2 | 有浮层/输入框聚焦/刚有操作则顺延（5s/4s/剩余） |
| 动作时长 | `ACTION_MS`：look 1800 / stretch 1500 / hop 900 / spin 1100 / hum 1900 / beg 1400 / burp 900 / sway 2600 / sigh 2000 ms，乘 `slow` | 写进 `data-action` 与 `fish--act-{kind}` |
| 长按摸头 | `PET_PRESS_MS = 620ms` | `is-petting` + 爱心 + `PET_LINES` |
| 拖动 | `DRAG_THRESHOLD_PX = 8` | `setPointerCapture`；松手就近吸附 left/right/corner 并写 `ua.fish.anchor`，`is-landing` 460ms；拖动时 `--fish-drag-x/y` |
| 单击喂饭 | 单击延迟 230ms（区分双击）；键盘 `detail===0` 立即；`detail>=2` 忽略 | 每次 +1 碗（上限 20），`setEating(true)` 米粒 + `feedLines` 台词 + `lastHungerAtRef=0` |
| 双击 | 开关账本（`onQuota`） | 原「蹦跳」已取消 |
| 鼠标跟随 | `onMouseMove` → `tiltRef` 轻微倾斜跟随，离开复位 | |
| 气泡/自主动作克制 | `mode==='off'` / `document.hidden` / `paused` / 有浮层 `overlayOpen()`（`.backdrop, .dialog, .modal__box`）/ 输入台聚焦 `composerEngaged()` / `typing` 时不说非交互台词 | `prefers-reduced-motion` 时不做位移动作，仅偶尔配台词 |

### 6.5 大脑与文案（`fishBrain.ts`）
- 三档频率 `FishMode = 'lively' | 'quiet' | 'off'`（`ua.fish.mode`，默认 lively；设置›外观›案头鲸 `role=radiogroup` 三张卡切换，写 localStorage + 派发 `FISH_MODE_EVENT = 'ua:fish-mode'`，同页即时生效、跨标签靠 `storage`；off 时清空气泡）。
- 事件台词 `EVENT_LINES`：`streaming`、`tool` 仅 lively 说；`approval`、`error`、`done` 两档都说。事件反应在 `prev !== mood` 时触发。
- 台词池：`PET_LINES`（嘿嘿/再摸摸/舒服～）、`HUNGRY_LINES`（肚子饿扁了…喂我一口嘛 / 咕噜咕噜…我饿了 / 饿得没力气了…）、`feedLines(bowls)` 四档（`≥20` 真的吃不下啦… / `≥12` 有点撑了… / `≥5` 再来一碗！ / 其余 啊呜！）、`actionLines(kind)`（仅 beg / hum / look / sigh / burp 有词）。
- `pickAction(mode, fat, bowls)`：heavy（fat≥2.8）只 `sway/sway/sigh/look`（满碗加 `burp`，否则加 `sigh`）；quiet 池 `look/stretch/hum/sway`（饿时加 `beg`）；lively 饿时 `beg,beg,beg,look,stretch`，不饿 `look,look,stretch,hop,hop,spin,hum,beg`，满碗加 `burp`。

### 6.6 饱腹、体型与「饿了」（`fishBrain.ts` + `Fish.tsx`）
- 存储 `ua.fish.belly = { bowls, at }`；旧 `ua.fish.fed` 首次读取迁移（`floor` 截整并写新键）。
- 常量：`BOWLS_TO_FULL = 20`、`FAT_PER_BOWL = 0.1`、`DIGEST_MS_PER_BOWL = 3*60_000`（3 分钟消化一碗，满 20 碗约 1 小时回到 1 倍）、`HUNGRY_BOWL = 0.04`。
- `readBelly(now)`：`clamp(bowls - max(0, now-at)/DIGEST_MS_PER_BOWL, 0, 20)`，离线时间照扣；`writeBelly`、`fatOf = 1+bowls*0.1`、`hungryOf = bowls<=0.04`、`bellyPercent = round(bowls/20*100)`。
- `Fish` state：`belly` 初始 `readBelly()`；`setInterval` 每 `BELLY_TICK_MS = 20s` 重读一次（体型匀速回落）；`visibilitychange` 时也重读；喂饭以 `readBelly(now)` 为基准 `+1` 并写回。
- 衍生量：`fat = fatOf(belly)`；`slow = 1+(fat-1)*0.42`；`amp = max(0.25, 1-(fat-1)*0.34)`；写 `--fish-fat/--fish-amp/--fish-slow`；`.fish__grow` 的 `transform: scale(fat)`；`amp` 供动作 keyframes 缩放位移幅度。
- 饿了提醒 effect：仅 `lively + mood==='idle' + !typing + !asleep + !dragging + !paused + visible` 时启动；`HUNGER_FIRST_MS = 12s` 后首查，之后每 `HUNGER_POLL_MS = 20s` 查：`document.hidden` 直接返回；`readBelly(now) > HUNGRY_BOWL` 继续等；`idleFor < IDLE_GAP_MS || overlayOpen() || composerEngaged()` 顺延；距上次提醒（`lastHungerAtRef`）`>= HUNGER_REMIND_MS = 8min` 才 `speak(chooseLine(HUNGRY_LINES))`，`speak` 返回 true 才记时。喂饭会把 `lastHungerAtRef` 清零。**注意：打盹（90s 无操作）会暂停该 effect，醒来后 12s 内补查。**
- 实测节奏：lively 在加载后 12.5s / 492.5s / 972.5s 各提醒一次；quiet 不出声只有 `beg` 动作；off 全静。

### 6.7 阿墨的账本（`QuotaCard.tsx`）
- `open/onClose` 两个 prop，由 `Composer` 的 `quotaOpen` 控制；打开时 `<Fish paused>`。
- 打开动作：双击鱼 / 点 `.composer__footer` 的 `.composer__quota`（含 `Icon sparkles` + 「阿墨账本」文字，打开时 `.is-on`、`aria-expanded`）。关闭：`pointerdown` 落在 `.fishcard, .composer__quota, .fish__btn` 之外、或按 `Esc`。
- 数据：每次打开/点刷新按钮（`tick` 自增）`Promise.all([api.settings(), api.usage()])`。
- UI：`.fishcard`（`role="dialog"`，`aria-label="阿墨的账本：模型账户额度与用量"`，绝对定位在输入台上方 `left:28px; bottom:calc(100% - 2px); width:316px; z-index:35`）→ `.fishcard__head`（印章、标题「阿墨的账本」、`.fishcard__models` 里 `.fishcard__model` 模型名 + `.fishcard__provider` 服务商胶囊、刷新、关闭）→ `remote.available` 时三窗口 `.fishcard__row`（`WINDOW_LABEL={rolling:'短窗口', weekly:'本周', monthly:'本月'}`，`.fishcard__pct` 百分比、`.bar>.bar__fill`、`.fishcard__reset` `M-D HH:MM 重置` + 非 ok 的 status；`remote.stale` 提示「刚才是上次读到的数」）否则 `.fishcard__unavailable` 显示 `remote.reason` → `.fishcard__local`（`本机累计 X tokens` 用 `compactTokens` M/k 缩写、`N 轮 · M 个会话`）→ `.fishcard__foot`。首次加载文案「翻开账本…」，错误显示 `.fishcard__error`。
- 数据事实：真实后端 `/usage` 的 `remote` 只有 opencode-go 有（三个窗口百分比 + `resets_at`，**没有余额字段**）；其他 provider 返回 `available:false` 和中文原因。`local` 字段：`input_tokens, output_tokens, cache_read_tokens, cache_write_tokens, total_tokens, sessions, turns`。
- 浮卡挂在 `Composer` 里而非 `Fish` 里：位置只跟输入台有关，不随鱼的体型/吸附点漂移。

### 6.8 设置里的入口
`SettingsDialog.tsx` › `look` 标签（外观）→「案头鲸」`h3.pane__title--spaced` + `.fishmode[role=radiogroup]`，遍历 `FISH_MODE_OPTIONS` 渲染三张 `.fishmode__opt`（活泼/安静/关闭 + desc），样式在 §24；旁边的主题卡（亮/暗）在 §16 区域。

---

## 7. 其他模块一句话
- `Sidebar`：会话台账（当前会话左侧书签竖线 + 淡底），新建/重命名/删除/切换、工作区切换器（`.workspace*`）、底部设置入口；窄屏为抽屉。
- `Message` / `Markdown` / `CodeView`：`AssistantMessage` 支持 `mode: 'full'|'answer'|'process'`（`process` 为过程内嵌态：无头像/无折叠开关/无复制，reasoning 直接摊开）；Markdown 用 react-markdown + highlight.js + DOMPurify。
- `ToolCard`：工具调用账目（状态圆点、参数、结果、错误自动展开，`.tool::before` 是脊线节点）。
- `ProcessBlock`：见 §4 折叠规则与 §5 §25 样式。
- `ApprovalDialog`：待审批列表，批准/拒绝 + 备注；`Approve` 态时鱼变 `approval`（举「批」印章）。
- `GoalBar` / `TodoBar`：`goalFromFrame` / `todosFromFrame` 解析出的目标条与计划条。
- `FileDrawer` + `FileBadge` + `CodeView`：右侧只读抽屉，文件树（`GET /workspace/tree`）、预览（`GET /workspace/file`）、代码高亮、拖宽（`fileMax`）、空态最近打开。
- `SettingsDialog`：四个 tab（`model` 模型与额度 / `caps` 能力与工具组 / `look` 外观 / `advanced` 高级）；`model` 里有 `UsageBlocks` 额度条（opencode-go 三窗口 + 本机累计）与 `WINDOW_LABEL`、`shortTime` 等逻辑；`look` 有主题卡与案头鲸三档；`advanced` 有工作区列表与工具/技能折叠清单。
- `HomeApp`：家里页（`Dashboard` 室内环境/今天/常用设备/全部设备、`DeviceDetail` 浮层、`SystemStatus` 可折叠系统状态、`Sparkline` 迷你曲线、`useSamples` 轮询采样），数据走 `homeApi.ts`。

---

## 8. 质量基线与已知问题

- **构建**：`npm run build` 通过，产物约 `dist/assets/index-<hash>.js ≈ 703 kB（gzip 226 kB）`、`index-<hash>.css ≈ 88 kB（gzip 17 kB）`；Vite 报既有「chunk > 500 kB」提示。
- **lint**：`npx oxlint src` **0 error / 8 个既有 warning**（在 `home/useSamples.ts`、`components/ToolCard.tsx`、`home/DeviceDetail.tsx`、`components/FileDrawer.tsx`、`App.tsx` 的若干行；本轮新写的 `ProcessBlock / QuotaCard / Fish / fishBrain / chat.ts` 无 warning）。
- **无单测框架**：前端验证靠临时 Playwright 脚本（已清理）。最近一次全量验证断言了：历史 3 条过程摘要与状态（`done/blocked/done`）、默认折叠与展开、流式运行中展开并在 `turn-end` 后自动折叠、回答位置、手机 `scrollWidth=390`、饱腹衰减序列与 `scale(1)` 下限、`ua.fish.fed=20` 迁移、满碗不再变大、账本开合与 29/50/47% 三行、不可用 reason、Esc/点外关闭；三档模式气泡/`beg` 行为；各页 `errors=[]`。
- **桌面壳限制（升级桌宠前必须知道）**：桌面端是 Python 后端 + Edge `--app` 窗口（或 pywebview），**不是 Electron/Tauri**，当前**无法做透明背景、全局置顶、鼠标穿透、跨窗口拖动**；`corner` 吸附只是页面内 `position:fixed`。
- **`/usage` remote**：只有 opencode-go 有公开额度接口（短窗口/本周/本月百分比 + 重置时间），没有余额数字。
- **鱼的既有设计取舍**：90s 无操作打盹（打盹期间不出声、不提醒、不动）；`prefers-reduced-motion` 下不位移只配台词；页面隐藏时暂停自主计时。
- **素材/授权**：`public/whale-girl.png` 来自 `TreapGoGo/deepseek-whale-girl` 的 `chibi.png` 裁切抠图，美术授权 CC BY-NC-SA 4.0（仅非商用，交付时保留署名）。皮肤为手写 CSS（此前用户取消从 `Small-tailqwq/dsh-deep-whale` 克隆换皮）。
- **git**：`git status` 显示大量已改/已删/未跟踪文件（本轮与之前几轮所有改动都未 commit；`Fish.tsx`、`ProcessBlock.tsx`、`QuotaCard.tsx`、`fishBrain.ts`、`SettingsDialog.tsx`、`FileDrawer.tsx`、`whale-girl.png` 等为未跟踪）。
- **最近验证截图**（`.workbuddy/preview/`）：`fold-history-light.png`、`fold-expanded-light.png`、`fold-streaming-light.png`、`fold-stream-done-light.png`、`fold-history-dark.png`、`fold-history-mobile.png`、`fold-expanded-mobile.png`、`belly-3x-light.png`、`belly-hungry-light.png`、`quota-card-light.png`、`quota-card-dark.png`、`quota-card-mobile.png`、`quota-card-unavailable-light.png`，以及早前的皮肤/互动截图 `skin-*`、`talk-*`、`whale-*`。
- **本地历史数据**：`session.jsonl` 事件结构 `{seq, ts, type, data}`；`user/message`、`turn/start{turn,permission}`、`step/start`、`assistant/message{message,usage,model}`、`tool/call`、`tool/start`、`tool/result{message,duration_ms,value,code?}`、`step/end{finish}`、`turn/end{turn,reason,error?,cancel_cause?}`、`compaction`、`todo/update`、`goal/change`、`session/created`。

---

## 9. 如果升级鲸鱼娘：接入点与建议

**保持不变的对外契约（改内部实现时尽量别动）**
1. `FishBaseMood` 六个值、`FishProps{mood, typing, onPoke, paused, onQuota}` 与 `Composer` → `<Fish>` 的传参；
2. 根节点 `data-belly / data-hungry / data-action / data-anchor`、类名 `fish--{mood}`、`fish--anchor-*`、`is-eating/is-petting/is-dragging/is-landing`（样式与测试都依赖）；
3. `speak()` 是唯一「发声」出口（现在是纯文字气泡）：加语音时在这里并入 TTS 播放，并让 `paused / off / document.hidden / overlayOpen() / typing / 45s 去重 / 30ms 逐字` 等克制规则继续生效；
4. 账本手势（双击 → `onQuota`）与 `.composer__quota` 按钮的 `aria-expanded` / `.is-on`；
5. `fishBrain.ts` 的 localStorage 键与饱腹公式（`ua.fish.belly`），以及设置里 `FISH_MODE_OPTIONS` 的三档语义。

**替换渲染层的建议**
- 最小改动：只换 `Fish.tsx` 的「立绘部分」（`.fish__grow > .fish__bob > .fish__tilt > img`），其余壳（按钮、气泡、吸附、状态类、CSS 变量）保留；用 canvas / `pixi-live2d-display` 等挂在这个容器里，读取 `--fish-fat` 做整体缩放，或直接把 `fish__grow` 留在外层继续吃 `scale(fat)`。
- Live2D 映射建议：`mood`（idle/streaming/tool/approval/error/done）与 `asleep/typing` → 表情/动作；`data-action` 的 9 种动作 → 动作组；`eating` 米粒 → 动作 + 口型；`hungry` → 低落表情；`fat` → 模型整体缩放或参数。
- 若要「会说话」：现在没有任何麦克风、ASR、TTS、音频代码与权限提示；需要自建输入入口（按压说话/常驻监听）与音频播放、口型驱动（可从 TTS 时长/音量分析，或让后端出音素时间戳）。注意 Edge `--app` 窗口内 `getUserMedia` 在 `http://127.0.0.1` 属安全上下文可用。
- 若要真正桌宠（透明、置顶、鼠标穿透、任意位置）：现有 Edge `--app` 壳做不到，需要换桌面壳（Electron/Tauri/pywebview 透明窗等）或参考 Open-LLM-VTuber 的 Electron 方案；`fishBrain` 的状态机与文案可以原样复用。
- 新素材放 `frontend/public/`；注意构建体积（JS 已约 700 kB）与 Playwright 验证时对 `data-*` 的断言。

---

## 10. 自测方法（给接手的 AI）

- 准备：`frontend` 下若没有 `node_modules`，在 `E:/industry-agent/frontend/node_modules` 可用的前提下可建 junction，或 `npm install`；构建 `npm run build`；`npx oxlint src`。
- 起一个 mock 服务（静态托管 `dist` + 模拟 `/sessions`、`/sessions/{id}` 事件数组、`/sessions/{id}/stream` SSE、`/settings`、`/usage`、`/api/home/status`）就能离线测；或直接连真实桌面端（`<工作区>/frontend/dist` 被后端托管，同源）。
- Playwright：Python 用 `E:/industry-agent/.venv/Scripts/python.exe`（系统 python 无 playwright）；Chromium 用 `C:/Users/admin/AppData/Local/ms-playwright/chromium_headless_shell-1228/chrome-headless-shell-win64/chrome-headless-shell.exe`，`launch(executable_path=…, args=["--no-sandbox"])`。
- 假时钟注意：`page.clock.install()` 后用 `page.clock.run_for(ms)` 推进；`page.wait_for_timeout` 不推进假定时器。**鱼 90 秒无操作会打盹并暂停一切自主计时/提醒**，做长时间假时钟测试时每 ~30s 在页面里 `window.dispatchEvent(new Event('pointermove'))` 保持清醒；用 2s 步进采样 `document.querySelector('.fish__bubble').innerText`（气泡逐字显示，文本会逐帧变长）。
- 截图统一放 `.workbuddy/preview/`，亮/暗用 `?theme=light|dark`，手机视口 `390×760`。
