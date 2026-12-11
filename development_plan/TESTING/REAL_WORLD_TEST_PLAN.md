# 真实环境验证计划（PHASE 0-F）

> 快照 2026-12-11 · **本轮禁止执行**（任务书第七节：不修改真实设备、不安装依赖）。
> 本计划定义未来"什么算真实验证、怎么留证据、怎么避免假通过"。

---

## 1. 判定原则

| 原则 | 说明 |
|---|---|
| Code exists ≠ VERIFIED | 代码存在只是 IMPLEMENTED |
| Fake pass ≠ Real pass | Fake/Mock 通过只证明契约一致 |
| Upstream has ≠ We have | Open-AutoGLM/dsh 有的能力不算本项目能力 |
| No evidence = UNKNOWN | 不猜、不推断 |
| Live 诚实性 | 无 token/无设备时整组 skip，**不假通过**（A7-5） |

---

## 2. 真实验证分层（按证据强度递增）

| 层 | 方法 | 是否连真实环境 | 本轮可执行 | 证据 |
|---|---|---|---|---|
| R0 Fake | FakeMobileStore / MockHomeStore | 否 | 是（已大量覆盖） | 契约一致性，非真实能力 |
| R1 Fixture 回放 | 真实抓取的 JSON/XML 在 CI 回放 | 否（用历史真实样本） | **否（本轮只设计）** | 真实口径可重复验证 |
| R2 Live 组 | `pytest -m live` 连真实服务/设备 | 是 | 否（禁止） | 需 token/设备，默认 skip |
| R3 人工 E2E | 用户手动跑真实任务并留证据 | 是 | 否（禁止） | 截图/XML/日志/verdict 全套 |

**推荐路径**：优先把 live 测试里点名的坑固化成 R1 fixture（P3-01），进 CI 可重复；R2/R3 仅在用户明确授权后进行。

---

## 3. 逐 World 真实验证清单

### 3.1 Home（HA / MQTT）

| 坑（live 测试注释点名） | 验证方法 | 证据 | 状态 |
|---|---|---|---|
| 实体 id 形状 | R1 fixture：真实 HA state 对象 | JSON fixture + `_to_entity` 断言 | UNKNOWN（待 fixture） |
| brightness 0-255 与百分比口径 | R1 fixture | 输入 255 → 映射断言 | UNKNOWN |
| `unavailable` 写法 | R1 fixture | `_mark_unavailable` 断言 | UNKNOWN |
| 200 但状态没变 → MISMATCH | R1 fixture（A7-2） | `_await_state` 超时 → MISMATCH | UNKNOWN |
| 真 HA 连接 | R2 `test_home_ha_live.py`（需 token） | live 日志 | 默认 skip |
| 真 MQTT broker | R2 `test_home_mqtt.py` skipif | live 日志 | 默认 skip |

### 3.2 Mobile（真 adb 设备）

| 能力 | 现状 | 真实验证方法 | 状态 |
|---|---|---|---|
| 控件树 dump | `adb.py::_dump_xml` 瞬时失败重试 | R2 真机：多机型 dump 稳定性 | UNKNOWN |
| 坐标系（旋转/密度/wm size Override） | `_oriented`/`_parse_size` 有单测 | R1 真实 XML fixture + R2 横竖屏切换 | UNKNOWN |
| 屏幕状态（熄屏/锁屏） | `_parse_screen_state`/`_parse_keyguard` | R1 power/policy dump fixture | UNKNOWN |
| 输入（中文/特殊字符） | M15 已有 I-01~I-05 证据目录 | 复用 `.iot/mobile_world/m15_evidence/*` 的 pre/post XML + verdict | 部分证据存在（R1 级） |
| 三轴验证（tap/swipe/launch） | verify.py 69 项 Fake | R2 真机前后快照 + verdict | UNKNOWN |
| 敏感操作拒绝 | 16 项 Fake | R2 确认设备未触碰 | UNKNOWN |
| Open-AutoGLM 真实接入 | M2 审计 76 项仅 14 可用 | 需 K1-K6 环境 + 独立进程；用户授权 | UNKNOWN |

**已有证据可复用**：`.iot/mobile_world/m15_evidence/`（I-01 english、I-02 numeric、I-04 space、I-05 特殊字符）含真实 `01_pre.xml` / `03_post.xml` / `04_diff.json` / `05_verdict.json` 与 PNG 截图，属 R1 级真实样本；`.iot/mobile_world/m2_evidence/` 含 keyguard 38 nodes / launcher 196 nodes 等真实 dump。**这些是历史真实抓取，可作为 fixture 来源，但需确认与当前代码口径一致**。

### 3.3 Web / Music / News

| World | 真实验证点 | 方法 | 状态 |
|---|---|---|---|
| Web | 中文站点 charset 回退、私网拦截、截断 | R1 httpx 真实响应 fixture + R2 真网 | 真网 UNKNOWN |
| Music | 跑马灯标题还原（酷狗 `歌手 - 歌名`）、窗口枚举 | R1 真实窗口标题 fixture | 真播放器 UNKNOWN |
| News | RSS RFC822/Atom 两种时间、聚类、配额轮转 | R1 真实 RSS 文档 fixture | 真源 UNKNOWN |
| LLM provider | usage 字段/SSE 分帧/sticky header | R1 真网关抓包 fixture（A7-3） | 默认 skip |

### 3.4 Computer

- 本地 shell/文件的 R2 验证已在 `test_desktop.py::selftest` / `_probe_through_server` 做（本进程与 server loop 各跑一组命令）——这是**真实本地执行**，但平台相关（Windows bash/cmd 差异由 `_syntax_hint` 处理）。
- World 级契约仍 MISSING（P3-02 补）。

---

## 4. 真实验证的操作规程（未来执行时）

1. **先离线**：R0/R1 全绿后才允许 R2；无 fixture 证据不连设备。
2. **授权**：R2/R3 必须由用户明确授权；本任务书禁止连真实设备。
3. **留证据**：每次真机操作保存 pre/post 快照（XML + PNG）、命令痕迹（`_trace_call` 类）、verdict、时间戳、设备标识。
4. **不修改设备**：验证用只读/可逆操作；如需写操作，用测试账号/隔离环境，事后恢复。
5. **诚实标注**：未验证就写 UNKNOWN；不把 live skip 说成通过。
6. **口径一致**：真机结果与 Fake 契约不一致时，修 Fake 或修契约，**不放宽断言**。

---

## 5. 证据目录约定

建议统一放 `tests/fixtures/real_world/`（未来建立，本轮不创建真实数据）：

```
tests/fixtures/real_world/
├── home/  ha_state.json  ha_brightness.json  ha_unavailable.json
├── mobile/  (复用 .iot/mobile_world/m15_evidence/* 的 XML/diff/verdict)
├── llm/  usage_sample.json  sse_frames.txt
├── web/  response_zh.html
├── music/  window_titles.txt
└── news/  rss_sample.xml
```

每个 fixture 附 `SOURCE.md`：抓取时间、来源/设备、脱敏说明、对应断言。

---

## 6. 验收表（真实验证状态，本轮全部"未执行"）

| 阶段 | 日期 | 环境/设备 | 执行人 | 证据路径 | 结论 |
|---|---|---|---|---|---|
| R1 fixture 回放 | — | — | — | — | 未实施（P3-01） |
| Home live | — | — | — | — | 未执行（禁止） |
| Mobile 真机 | — | — | — | — | 未执行（禁止） |
| 真 provider | — | — | — | — | 未执行（禁止） |
| 桌面 E2E | — | — | — | — | 未执行（禁止） |

**空表是诚实的**：它表示这些验证**未执行**，不是"忘了填"。
