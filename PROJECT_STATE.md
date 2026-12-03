# Project State

> 这是项目的**断点续传文件**。每次工作开始先读它，每次工作结束更新它。
> 如果这里和代码不一致，以代码为准，然后立刻修这里。

---

## 当前坐标

| 项 | 值 |
|---|---|
| 阶段 | **Phase 3 完成；Phase 4（Agent Loop）待开工** |
| 里程碑 | M0 ✅ ｜ M1（一次完整 turn）未达成——差 Agent Loop |
| 版本 | `0.1.0.dev0` |
| 源码 | 23 个模块 / 约 3.4k 行（含注释与文档字符串） |
| 测试 | **85 例全绿**（含 1 例真实网关冒烟，默认跳过） |
| 静态检查 | `ruff check` 0 问题 ｜ `mypy --strict` 0 问题 |
| 阻塞项 | 无（P-001~P-004 已按推荐采纳） |
| 下一步 | Phase 4：inbox + agent driver + turn/step |

---

## 本次做了什么（2026-12-03，第二轮）

1. **按指令删除旧实现**：`_archive/v1-20261203/`（agent 30 文件 / 8,880 行 + 旧 tests + 旧 venv）
   已物理删除。旧代码仍可从 git 历史取回（`dcce11c` / `bd0640b` 两个快照）。
2. **Phase 1 Kernel**：错误族（闭集码 + 可序列化）、`NewType` 标识、时钟注入、
   `CancelToken`（幂等 / 父子级联 / 可取消 sleep）、`TypedEventBus`（emit / serial / waterfall 三档语义）、
   `ServiceContainer`（惰性单例 / 子作用域 / 逆序释放 / 环检测）。
3. **Phase 2 LLM**：7 种 stream chunk、5 种 finish、`fold_chunks()` 折叠器、
   OpenAI-compatible SSE 适配器（usage 双口径、工具参数增量拼装、延迟 usage、错误分类）、
   registry（部署名 vs 协议名）、retry（只在零 chunk 时重试）、token meter。
4. **Phase 3 Session**：事件信封 + 14 类事件闭集、JSONL store（torn tail 截断 / 中间损坏拒绝 /
   未知类型 fail-closed / seq 连续性）、`fold_surface`（replace 遮蔽）、崩溃修复矩阵、8 个投影。
5. **真实网关验证**：`pytest -m live` 通过——流式、黏性 session header、usage 记账都对上了。
6. **分层守门**：`tests/test_layering.py` 用 AST 扫描反向 import，且扫描器自身有测试。

---

## 环境事实（复现用）

```
Python   3.13.14   .venv/Scripts/python.exe
         （最低要求提到 >=3.12，原因见 D-005：PEP 695 命名递归类型）
安装     .venv/Scripts/python.exe -m pip install -e ".[dev]"
测试     .venv/Scripts/python.exe -m pytest            # 85 例
真实模型 .venv/Scripts/python.exe -m pytest -m live    # 需 .env 凭据，1 例
静态     .venv/Scripts/python.exe -m ruff check src tests
         .venv/Scripts/python.exe -m mypy src/universal_agent
```

`.env`（gitignore）：`UA_LLM_BASE_URL` / `UA_LLM_API_KEY` / `UA_LLM_MODEL` / `UA_LLM_PROVIDER`
/ `UA_LLM_SESSION_HEADER` / `UA_LLM_USAGE_SCHEMA` / `UA_LLM_MAX_TOKENS` / `UA_LLM_TIMEOUT`。
该网关是 OpenAI-compatible，**缺 `session_id` 黏性头会 400**，适配器已支持。

---

## 代码现状

```
src/universal_agent/
├── kernel/   errors · ids · clock · cancel · events · container
├── llm/      types · fold · adapter · openai_compat · registry · retry · meter
└── session/  events · store · log · surface · repair · projection
tests/        9 个测试文件 + fakes/fake_llm.py
```

**还没写**：`runtime/`（agent loop / inbox / prompt / context）、`tools/`、`policy/`、
`execution/`、`extensions/`、`memory/`、`product/`、`world/`、`observability/`。
不是遗漏，是 Roadmap 顺序：没有 loop 之前写工具层只会写出没人调用的 API。

---

## 下一步（Phase 4 施工顺序）

1. `runtime/inbox.py`：双队列（next-turn / next-step）+ `claim` / `return_claims` / `splice`。
2. `runtime/agent.py`：三态 phase（idle / running / maintenance）+ `kick()` / `turn()` / `step()`。
3. `runtime/turn.py`：`TurnEndReason` 7 元闭集 + max-tokens sticky。
4. 取消贯通：`CancelCause` → `turn/end{aborted}` → 半截 `assistant/message{interrupted}` 落盘。
5. `test_agent_loop.py`：断言**事件序列**（不是文本），覆盖 streaming / steering / 取消 / 多 turn。

Phase 4 的验收是 M1：FakeLlm 下跑出
`turn/start → step/start → assistant/message → step/end → turn/end`，且断电可恢复。

---

## 如何恢复上下文（给重启后的 AI / 新会话）

```
1. 读 PROJECT_STATE.md（本文件）→ 知道在哪
2. 读 DECISIONS.md 顶部"已确认"表 → 四项已定，别再问一遍
3. 读 ROADMAP.md 当前 Phase 的"出口" → 知道验收标准
4. 读 ARCHITECTURE.md 对应章节 → 知道契约（§5 数据模型 / §6 turn 时序）
5. 看 src/ 与 tests/ 实际状态 → 以代码为准
6. 继续工作；收工时更新本文件 + CHANGELOG
```

**不要**从 `docs/research/` 开始读——那是参考资料，不是施工图。

---

## 已知风险

| 风险 | 影响 | 应对 |
|---|---|---|
| Agent Loop 的取消语义最难写对 | 取消后日志出现半死状态 | Phase 4 出口强制四项取消测试；`Cancelled` 是 BaseException |
| surface replace 的 seq 校验 | 写错会静默吞对话 | 区间必须真实存在 + 有测试；压缩（P10）前不产生 replace |
| 范围膨胀（想同时做 UI/MCP/World） | 内核永远到不了 M1 | 里程碑出口写死；P7 之前不碰前端 |
| 旧代码的"熟悉感"诱惑 | 抄回已删除的结构 | 只从 ARCHITECTURE 的契约出发；旧码仅在 git 历史里 |
| 事件类型闭集导致旧版读不了新日志 | 未来版本不兼容 | 升版本时写迁移；`v` 字段已留 |
