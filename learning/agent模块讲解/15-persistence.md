# 15 - persistence.py：JSONL 持久化与崩溃恢复（session/ 子包）

> 位置：`agent/session/persistence.py`（489 行）
> 对应 Harness：`session-persistence-jsonl`（`compression: 'none'` 路径：一行一个事件的纯文本日志）

## 一句话定位

**Session 的被动落盘器 + 崩溃恢复器**：写端逐行落地（Session 写什么它记什么，一个字节不做主），读端校验 + 修复（让磁盘备份变回内存账本）。它不理解事件的业务含义——只保证"每一行要么完整、要么不存在"。

## 五条不能省的机制（每条对应一种"能写却读不回来"的故障）

| # | 机制 | 防的故障 | 代码位置 |
|---|---|---|---|
| 1 | **惰性物化**：`create()` 不碰盘，第一次 append 才写 header | "建了会话没说话"留一堆垃圾目录 | `_ensure_open` 204 行 |
| 2 | **写失败回滚长度**：失败时截回写入前位置 | 留下半行被当 torn 丢弃——丢的是**已报成功**的数据 | `_write_bytes` 260-281 行 |
| 3 | **torn tail 丢弃而非报错**：无换行符 = 崩溃的正常产物 | 报错 = 崩溃过的会话永远打不开 | `read_log` 368 行 |
| 4 | **seq 连续性校验** | seq 是遮蔽区间地址，断号 = 压缩遮错位置 = 模型"失忆"且不报错 | `read_log` 383 行 |
| 5 | **单写者锁**：独立 `session.lock` 文件 | 两进程交错写坏行，事后无法修复 | `_FileLock` 全部 |

## 重要函数解析

### `SessionHeader`（88-100 行）

日志第一行，**不是事件、不占 seq**。四字段：`session_id` / `format_version` / `request_key` / `created_at`。`request_key` 存这里的原因：路由亲和键是**会话的属性**，重启后沿用同一个值，"同一段对话"在 provider 那边才是同一段对话——每次重启换 key 等于主动把缓存打死。

### `_FileLock`（106-157 行）

跨进程互斥，advisory lock（只在所有参与者都遵守时有效）。四个要点：

- **非阻塞**：`LK_NBLCK` / `LOCK_NB`，锁不上立刻 `SessionLockedError`——两个写入者只能有一个，排队无意义；
- **Windows 垫字节**：msvcrt 锁字节范围，文件必须非空——先写 `\0` 再锁第 0 字节（内容无所谓，只占位）；
- **锁文件独立于日志**（`with_name(LOCK_FILENAME)`）：日志可能还不存在（惰性物化），锁文件先造出来才能"文件未建、锁先到手"；
- `release` 吞 OSError：进程退出时内核自动收回锁，释放失败不该掩盖真正的错误。

### `SessionWriter`（163-312 行）—— 写端核心

**`ensure_open` / `_ensure_open`（195-229 行）**：惰性打开，三步顺序不能变——

1. `self._lock.acquire()`：**先拿锁**（锁文件独立，此刻日志还没有）；
2. 新会话 `open(path, "xb")` 排他创建（两个进程同时 create，第二个直接 `SessionExistsError`，而不是都以为自己是第一个）；已有日志 `open("r+b") + seek(END)`；
3. 写 header 行。

`except BaseException` 放锁再抛——连 `KeyboardInterrupt` 都不放过，任何退出路径都不能带锁走。`ensure_open` 公开版给恢复链用：**open() 必须立刻拿锁**（这是"写打开"不是"只读查看"，晚一秒别的进程就可能合法打开同一份日志 → 两条写入链分叉）。

**`append` / `_write_bytes` / `_rollback`（251-281 行）**：全有或全无——

```python
start = fh.tell()          # 先记下写入前的位置
fh.write(payload); fh.flush(); os.fsync(...)   # flush 交内核，fsync 才到物理盘
except BaseException:
    _rollback(fh, start)   # seek(start) + truncate + fsync，整行都不在
    raise
```

不回滚的后果很隐蔽：留下半行 → 下次加载按 torn tail 丢弃 → 丢的正是"已报过成功"的事件。**报成功却丢了，比报失败更糟。** `fsync` 可关（测试提速用），生产默认开。

**`truncate_to` / `close`（283-306 行）**：前者给恢复链截 torn tail；后者顺序是 flush+fsync → 关文件 → **然后**才放锁（反序有一段无锁写入窗口）。

### `read_log`（318-390 行）—— 读端校验

返回 `(header, events, committed_bytes, torn)`。`committed` 是最后一个完整行的末尾偏移，供截断用。判定表：

| 磁盘现象 | 判定 | 动作 |
|---|---|---|
| 整个文件无 `\n` | header 没写完 = 会话从未建立 | `SessionCorruptionError` |
| 最后一行无 `\n` 结尾 | **torn tail**（信息量为零，没写完） | `torn=True`，丢弃 |
| 完整行 JSON 坏 | **真损坏**（数据存在但不可信） | `SessionCorruptionError`，拒绝 |
| seq 断号 | **真损坏**（遮蔽地址失效） | `SessionCorruptionError`，拒绝 |
| version ≠ 当前 | 语义可能已变，猜错 = 重建出看似正常实际错误的会话 | `SessionUnsupportedError`，拒绝 |
| 未知 kind 无 ignorable | 由 codec 抛 `UnsupportedEventError` 原样上抛 | 拒绝整份日志 |

**宽容留给信息量为零的情况，严格留给信息不可信的情况。**

### `SessionStore`（396-489 行）—— 门面

- 目录布局 `<root>/<sid>/session.jsonl + session.lock`；
- **id 白名单**（61 行 `^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$`）：sid 直接变目录名，**黑名单永远漏，白名单不会**——`..` 路径穿越在门口就被拦；
- `create`：纯内存构造（惰性），header 带 `request_key=uuid4().hex[:16]`；
- `open`：恢复链（见下图），`repair=False` 只用于查看日志（不补事件不改文件，但悬空 turn 续聊会被 provider 400 拒收）；
- `open_or_create` / `list_ids`。

## 全文件功能概括

persistence 是三件套的**存储层**：codec 定语言，repair 定补法，它定**"写与读都可信"的物理保障**。写端：惰性物化、先锁后碰文件、整行落地或回滚；读端：三种尾部判定、版本/seq/未知事件四道校验、torn 截断、repair 补账。三个贯穿直觉——**全有或全无**（写入/创建/修复三层都是）、**每个宽容配一个严格**（torn 丢弃 vs 真损坏拒绝）、**锁序固定**（先锁、后碰、先关文件、再放锁）。

## 流程图

```
【运行中】                                    【崩溃后重启】
Session._append(event)                        SessionStore.open(sid)
   ├─ 内存 _events 追加                            │
   └─ sink.append(event)                          ▼
         │                                   read_log(path)
         ▼                                    ├─ header / version 校验
   _ensure_open（惰性，仅首次）                  ├─ 逐行 loads_event（codec）
   ├─ 1. 拿锁（锁文件独立）                      │    ├─ torn（无\n）→ 记账丢弃
   ├─ 2. "xb" 排他创建 / "r+b"+seek(END)        │    ├─ JSON 坏 → 拒绝
   └─ 3. 写 header 行                          │    └─ seq 断号 → 拒绝
         │                                     ▼
         ▼                               Session.restore(events)
   _write_bytes                               ├─ torn？→ writer.truncate_to(committed)
   ├─ start = fh.tell()                       ├─ 立刻 writer.ensure_open() 拿锁
   ├─ write → flush → fsync                   └─ repair=True → apply_interrupted_closers
   ├─ 成功 → 整行在盘                               ├─ 补 tool/result（两种措辞）
   └─ 失败 → 回滚到 start，抛出                     ├─ 补 step/end{INTERRUPTED}
                                                  └─ 补 turn/end{INTERRUPTED}
close(): flush+fsync → 关文件 → 放锁                    │
                                                        ▼
                                          返回可继续对话的 Session
```

## 与 DeepSeek Harness 的对应

| 本文件 | Harness |
|---|---|
| JSONL `compression: 'none'` | `session-persistence-jsonl` |
| 惰性物化 | "a created-but-never-appended session leaves nothing on disk" |
| `SessionHeader` | 会话文件 header（request_key 持久化） |
| torn tail 截断 | 同款判定（无换行符 = 崩溃正常产物） |
| 单写者锁 | dsh 的会话句柄互斥 |

## 关联模块

| 模块 | 关系 |
|---|---|
| [03-session.md](03-session.md) | 实现 `EventSink` 协议；`Session.restore()` / `attach_sink` 是恢复链的两端 |
| [13-codec.md](13-codec.md) | 所有行的序列化/反序列化都经 codec；损坏分级由其异常类型驱动 |
| [14-repair.md](14-repair.md) | `open()` 恢复链的最后一步调用 `apply_interrupted_closers` |
| [04-request.md](04-request.md) | `request_key` 存 header，重启后路由亲和不断、KV 缓存可续 |
| `real_run.py` | `SessionStore` 的真实使用方（runs/ 目录下已有多份实测日志） |
