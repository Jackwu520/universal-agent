# 13 - codec.py：事件编解码（session/ 子包）

> 位置：`agent/session/codec.py`（319 行）
> 对应 Harness：`session-persistence/src/storage-contract.ts` —— 写入前必须证明"这个值可以无损地变成 JSON"。

## 一句话定位

**`SessionEvent ⇄ JSON dict` 的唯一翻译官**：任何模块都不许自己 `json.dumps` 一条事件，编码与解码必须写在相邻的两行里、且只有这一处。

## 为什么需要这个文件

持久化最常见的 bug 不是"写不进去"，而是**写读不对称**：

- 写的时候 tuple 变成了 list，读的时候忘了转回来；
- 写的时候 `arguments` 是 dict，读的时候变成了 str。

这类错误**写入时不暴露**——日志看起来完全正常，直到某天 compaction 拿着 list 去当区间切，才炸在一个毫不相干的地方。所以铁律是：编码与解码写在同一处、成对修改。

## 重要函数解析

### `TAG = "$t"` 与 `KNOWN_EVENT_KINDS`（50-71 行）

类型标签的键名 + 本 build 认识的全部 15 种事件类型。不在白名单里的 kind 一律走 fail-closed 分支。payload 的键都是 snake_case 语义名，不会撞上 `$t`。

### `_encode_value` / `_decode_value`（89-185 行）—— 文件核心

payload 内部**递归**编解码。`$t` 类型标签对照表：

| 标签 | 还原成 | 出现在 |
|---|---|---|
| `usage` | `TokenUsage` | `assistant/message` 的 payload |
| `tool_call` | `ToolCall` | `tool/call` 事件 |
| `call_config` | `CallConfig` | `request/header` |
| `header` | `RequestHeader`（tools 是 tuple，逐项递归） | `request/header` |
| `context` | `RequestContext` | `request/context` |
| `turn_end` | `TurnEnd`（走 to_payload/from_payload） | `turn/end` |
| `tuple` | tuple（**JSON 没有元组**，必须标记还原） | `compaction/summary` |
| （无标签） | dict / list 原样递归 | 普通嵌套结构 |
| （未来标签） | **不认识就保留原始 dict，不猜** | 前向兼容 |

为什么要标签而不是逐 kind 手写编解码？——逐 kind 写意味着"加一个字段要改两处"，漏一处的后果是那个字段**静默消失**（JSON 少一个 key，读取方拿到 None，不报错）。有了标签，新增 payload 类型只需两个函数各加一个分支，所有已有事件自动获得往返能力。代价只是日志里多几个字节的标签。

### `_encode_tool_call` / `_decode_tool_call`（191-205 行）

注意 194 行的细节：`arguments_error` **只有真出错时才写**。正常调用带一个 null 字段，会让日志读起来像"有错误但为空"——和 turn.py 里 TurnEnd.to_payload 丢掉 None 字段是同一条原则：**"没有这个字段"和"有字段但值为空"是两种语义**。

### `encode_event` / `decode_event`（229-300 行）—— 事件级编解码

`encode_event` 的分支：

- kind 不在白名单 → 说明这是恢复时保留的 raw 事件，**原样吐回原始行**（"读进来再写出去"字节不变——日志系统该有的性质）；连 raw 原件都没有 → `CodecError`；
- 正常事件 → 拼 `seq`/`kind`/`message`/`tool_call`/`surface_op`/`payload`；`protected` **只在为真时写**（false 是默认值，写出来只是噪音）；`supersedes` 同理只在非 None 时写。

`decode_event` 的分支（docstring 点题：seq 连续性由 persistence 校验，这里只做结构还原——**"这一行格式对不对"和"这段日志能不能用"是两个层次的判断**）：

- kind 未知 且标了 `ignorable: true` → 保留成 `payload={"raw": d}` 的原样事件，**写回时原样输出**。为什么不能丢弃？——seq 是 replace 遮蔽区间的地址，丢一条 seq 断号，所有遮蔽区间整体错位，静默吞掉对话；
- kind 未知 且没标 ignorable → `UnsupportedEventError`，**拒绝解释整份日志**。理由：老代码"猜"新事件，可能重建出一个看似正常、实际错误的会话；打不开只是不方便。

### `dumps_event` / `loads_event`（303-318 行）—— 行级出入口

`ensure_ascii=False` 是刻意的：日志要能被记事本直接读，转义成 `\u4e2d` 等于把"纯文本可读"这个选型的唯一好处扔掉。`separators=(",", ":")` 去掉逗号后的空格，一条事件省几个字节。

## 全文件功能概括

codec 是持久化三件套的**语言层**：定义了事件在磁盘上的唯一合法写法。它管三件事——**写读对称**（$t 标签让 tuple/TokenUsage/Header 等类型化对象无损往返）、**前向兼容**（未知 kind：ignorable 原样透传、否则拒绝整份日志）、**信噪比**（None/False 字段不写、ensure_ascii=False 保持人可读）。它不理解文件和磁盘，也不理解事件的业务含义——那些分别是 persistence 和 Session 的事。

## 流程图

```
        【写入方向】Session.append → sink.append(event)
                              │
                       dumps_event(event)
                              │
                    ┌─ kind 在 KNOWN_EVENT_KINDS？
                    │        │
                    │ 是      │ 否（raw 事件）
                    │        │
                    ▼        └─→ 吐回 payload["raw"] 原始 dict（字节不变）
              encode_event
                ├─ message     → _encode_message（tool_calls 逐个）
                ├─ tool_call   → _encode_tool_call（arguments_error 仅出错时写）
                ├─ surface_op  → {start_seq, end_seq}
                ├─ payload     → _encode_value（递归，$t 标签：usage/tuple/header/...）
                └─ protected/supersedes 仅非默认时写
                              │
                    json.dumps(ensure_ascii=False)
                              ▼
                      一行文本（不含 \n）→ persistence._write_line

        【读取方向】read_log 逐行 → loads_event(line)
                              │
                    ┌─ json 合法？ ── 否 ─→ CodecError（persistence 视作真损坏）
                    │ 是
                    ▼
              decode_event(dict)
                    ├─ 缺 seq/kind ────────→ CodecError
                    ├─ kind 未知 + ignorable → 保留 raw 事件（透传）
                    ├─ kind 未知 + 无标记 ──→ UnsupportedEventError（拒绝整份日志）
                    └─ 已知 kind → _decode_message / _decode_value 逐字段还原
                              │
                              ▼
                     SessionEvent（tuple 还原成 tuple、TokenUsage 还原成对象）
```

## 与 DeepSeek Harness 的对应

| 本文件 | Harness |
|---|---|
| `storage-contract.ts` | "写入前证明可无损 JSON 化"的契约 |
| `$t` 标签 | dsh raw 路径的类型化标记 |
| `ignorable` 透传 | Harness 同名规则（原样保留、原样写回） |
| 未知 kind 拒绝 | "拒绝解释比猜安全" |

## 关联模块

| 模块 | 关系 |
|---|---|
| [03-session.md](03-session.md) | SessionEvent 是编解码的对象；`payload` 里所有类型化对象都靠 `$t` 往返 |
| [14-repair.md](14-repair.md) | repair 补写的事件也要经过 codec 落盘 |
| [15-persistence.md](15-persistence.md) | 唯一调用者：`_write_line` 用 dumps、`read_log` 用 loads；损坏分级也由 codec 的异常类型驱动 |
| [12-llm_openai.md](12-llm_openai.md) | 对照：那是"LLM 协议的翻译官"，这是"日志格式的翻译官"——同一个思想，两个领域 |
