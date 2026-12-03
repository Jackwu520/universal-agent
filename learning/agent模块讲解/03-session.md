# 03 · session.py —— 事件日志：整个架构的哲学核心

> 文件：`agent/session.py`（约 300 行，依赖 `llm.py` 的消息类型 + `request.py` 的 header 折叠）

## 一句话定位

一个 **append-only 事实日志**：发生过的事只追加、永不改写；"模型看到什么"由纯函数 `derive_messages()` 从日志投影出来。压缩 = 遮蔽，不是删除。

> 相关阅读：[00-总览.md](00-总览.md) 的"主线 1"；测试规格见 `tests/test_session.py`。

## 为什么是"事件日志"而不是 `list[Message]`？

这是整个文件最根本的动机，值得展开：

`list[Message]` 把**记录**（发生过什么）和**视图**（模型看到什么）混在一个数据结构里。一旦想做上下文压缩，你只能删旧消息 → **改写历史** → 后果是：

- **replay（回放）失效**：无法从头重演一遍会话；
- **resume（恢复）失效**：进程重启后无法恢复到一致状态；
- **调试失效**：出问题时找不到"当时到底发生了什么"；
- **审计失效**：无法回答"模型为什么做出那个决定"。

事件日志的解法：**历史永远不改写**。压缩不是删除事件，而是**追加一条遮蔽指令**，把某段序列从模型视图里藏掉。原事件仍在日志里——可以回放、可以撤销、可以审计。

这就是 Harness compaction 的核心机制 `surfaceOp: replace`。

## 核心概念逐个讲

### 1. `SessionEvent` —— 日志的最小单位（frozen 不可变）

```python
@dataclass(frozen=True)
class SessionEvent:
    seq: int                                  # 日志内自增序号
    kind: str                                 # 事件类型
    message: Message | None = None
    tool_call: ToolCall | None = None
    surface_op: ReplaceOp | None = None       # 遮蔽指令
    payload: dict | None = None               # header/context 等附加数据
```

`frozen=True` 是**用类型系统保证 append-only**：追加之后想改也改不了（除非绕过 dataclass 直接改 `__dict__`）。六种 `kind` 及其语义：

| kind | 记录什么 | 进模型视图吗 |
|---|---|---|
| `user/message` | 用户输入 | 是 |
| `assistant/message` | 模型输出（可能带 tool_calls 和 surface_op） | 是 |
| `tool/call` | **模型请求执行**这个事实 | **否**（模型已通过 assistant.tool_calls 知道自己请求过什么） |
| `tool/result` | **执行结算后**的结果 | 是（role="tool"，带 tool_call_id） |
| `request/header` | 请求头快照（本次请求的配置/工具集） | 否 |
| `request/context` | 路由元信息（provider/model/system 指纹） | 否 |

**`tool/call` 与 `tool/result` 分开记录**是刻意保留的 Harness 特性：前者是执行流水线的入口事实（审计/重试都需要），后者才是写给模型看的事实。事实要按"谁关心"分层存放。

### 2. `ReplaceOp` —— 压缩的秘密武器

```python
@dataclass(frozen=True)
class ReplaceOp:
    start_seq: int
    end_seq: int
```

它声明："我从 start_seq 开始接管到 end_seq 为止的视图"。它**不删除任何东西**——只影响投影结果。写入口是：

```python
def append_summary_with_replace(self, summary, start_seq, end_seq):
    self._surface_generation += 1        # 视图版本号 +1（见下文）
    return self._append(SessionEvent(
        seq=self._next_seq(),
        kind="assistant/message",
        message=Message(role="assistant", content=summary),
        surface_op=ReplaceOp(start_seq, end_seq),
    ))
```

日志长度只增不减。

### 3. `derive_messages()` —— 纯投影算法

不变式：**不改日志、无副作用、可重复调用**。算法分三步：

```
第一遍：收集所有 replace 指令
    → hidden：被遮蔽的 seq 全集
    → summary_at[start_seq]：摘要应出现在哪个位置（同一起点多次 replace，最新的生效）

第二遍：按 seq 顺序遍历投影
    - 若本 seq 是某 replace 的起点 → 先插入摘要（即使起点本身也被遮蔽，摘要也要出现在这个历史位置）
    - 被遮蔽 → 跳过
    - 摘要事件本体 → 跳过（它已在起点处出现过了）
    - 其余 → 正常输出 message

第三遍：兜底——start_seq 超出日志范围的摘要追加在末尾（防御性代码）
```

细节彩蛋：摘要出现的位置是 **start_seq 而不是摘要事件自己的 seq**——它要"顶替"被遮蔽区间的历史位置，这样时间线才连贯。而同一起点被多次 replace 时，"append-only 日志中最新指令生效"，天然形成版本语义。

### 4. `surface_generation` —— 视图版本号

每次执行 replace 遮蔽就 +1。它的意义：**视图历史被改写了，请求字节前缀不可能再复用** → 必须开新 series。`core.py` 的 `_record_request_header()` 靠比较这个值决定是否写 `reason="series"` 的 header。它是 session.py 与 request.py / 前缀缓存之间的桥。

### 5. 增量折叠缓存 `_header_fold`

`request_header()` 只折叠**新增的事件**（`_header_fold_seq` 记录已折叠到哪），而不是每次全量重扫日志。这是性能优化，正确性由 `fold_request_header()` 是纯函数保证。

## 三条不变式（tests/test_session.py 逐条守住）

1. 事件只追加，seq 严格自增（= 日志长度），任何方法都不修改已有事件；
2. `derive_messages()` 是纯投影：不改日志、无副作用、可重复调用；
3. 被遮蔽的事件仍在日志中（`events` 属性返回全量快照），只是模型看不到（`visible_seq_set()` 可验证）。

## 与 DeepSeek Harness 的对应

| 本文件 | Harness |
|---|---|
| `SessionEvent` / `_append` | `packages/core/session` 的 `session.append(kind, ...)` |
| `derive_messages()` | `deriveMessages()` |
| `ReplaceOp` | `surfaceOp: {op:'replace', startSeq, endSeq}` |
| `append_summary_with_replace` | `commitCompactionBody()` |
| `_header_fold` / `_header_fold_seq` | `headerFold` / `headerFoldSeq` |
| `surface_generation` | surface 版本判断（Harness 同款"变化即开新 series"） |

细微差异（代码注释里诚实标注了）：Harness 在 `reason='series'` 时不写 startsSeries 字段；我们显式置 True，让"每个 series 边界都带标记"成为统一不变式，消费方不用记特例。

## 关联模块

| 模块 | 关系 |
|---|---|
| [01-llm.md](01-llm.md) | 事件里的 `message`/`tool_call` 都是 llm.py 定义的数据结构 |
| [04-request.md](04-request.md) | `fold_request_header()` 在这里被增量调用；`request/context` 事件的 payload 存 `RequestContext` |
| [05-context.md](05-context.md) | session 的投影结果 `derive_messages()` 是 ContextBuilder 的原料——**记录→投影→视图**三级流水线 |
| [06-core.md](06-core.md) | Agent 是唯一的写入者：所有 append_* 都在 `run()` 里被调用；读取 `surface_generation` 决定 series 重置 |
| `main.py` | 演示 ① 事件日志全貌、② 投影结果、⑤ 压缩遮蔽前后对比 |
| `tests/test_session.py` | 三条不变式的可执行规格 |
