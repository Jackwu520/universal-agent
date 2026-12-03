# Project State

> 这是项目的**断点续传文件**。每次工作开始先读它，每次工作结束更新它。
> 如果这里和代码不一致，以代码为准，然后立刻修这里。

---

## 当前坐标

| 项 | 值 |
|---|---|
| 阶段 | **Phase 0 — 架构定稿，等待确认** |
| 里程碑 | M0（地基）尚未关闭 |
| 版本 | `0.1.0.dev0` |
| 代码行数 | 约 10 行（只有包声明，刻意的） |
| 测试 | 0（Phase 0 不产测试） |
| 阻塞项 | **P-001 / P-002 / P-003 / P-004 待你确认** |
| 下一步 | 决策确认后进 Phase 1（Kernel） |

---

## 本次做了什么（2026-12-03）

1. **归档旧实现**，不是删除：`agent/`（30 文件 / 8,880 行）+ `tests/` + `main.py` + `real_run.py`
   → `_archive/v1-20261203/`。旧文档（ARCHITECTURE / DECISIONS / PROJECT_STATE / TODO / LEARNING_LOG）同归档。
   需要对比旧代码随时可以读，不必考古 git。
2. **重建 Python 环境**：旧 `.venv` 是 3.9（无 `TaskGroup`），已挪到 `_archive/v1-20261203/venv-py39`，
   新建 `.venv` = **Python 3.13.14**。
3. **重写架构文档**：`ARCHITECTURE.md` / `ROADMAP.md` / `DECISIONS.md` / `TODO.md` / `CHANGELOG.md` / `README.md`。
4. **整理研究资料**：`DSH_FEATURE_MAP.md` + `DSH_ENGINEERING/` → `docs/research/`。
5. **建立新包骨架**：`src/universal_agent/__init__.py`（只导出 `__version__`，不放假实现）。

**为什么旧代码全丢掉了**：旧实现是"边研究 DSH 边写"，形状跟着源码走（17 个平铺模块后来被塞进 4 个子包），
没有明确的分层契约，Session 与 Loop 的边界模糊。继续在它上面加 MCP/Skill 会把耦合固化。
新实现先定契约与时序，再写代码。

---

## 环境事实（复现用）

```
Python   3.13.14   .venv/Scripts/python.exe
         （解释器来源 C:\Users\admin\.workbuddy\binaries\python\versions\3.13.12）
包管理   pip（editable install: pip install -e ".[dev]"）
依赖     pydantic v2 / httpx / typer / rich ｜ dev: pytest, pytest-asyncio, ruff, mypy
模型凭据 仓库根 .env（已 gitignore）：
         UA_LLM_BASE_URL / UA_LLM_API_KEY / UA_LLM_MODEL / UA_LLM_PROVIDER
         UA_LLM_SESSION_HEADER（该网关要求会话黏性头，缺了 400）
         UA_LLM_USAGE_SCHEMA（openai: prompt_tokens 含缓存，需做减法）
参考源码 deepseek-harness-master/（只读，已 gitignore）
旧实现   _archive/v1-20261203/（只读）
```

> 注意：这个网关是 **OpenAI-compatible**，且要求 `session_id` 一类的黏性头。Phase 2 的
> `openai_compat.py` 必须支持自定义 header 与 usage 口径开关，否则接不上。

---

## 目录现状

```
ARCHITECTURE.md  ROADMAP.md  PROJECT_STATE.md  DECISIONS.md  TODO.md  CHANGELOG.md  README.md
docs/research/{DSH_FEATURE_MAP.md, DSH_ENGINEERING/}
src/universal_agent/__init__.py
pyproject.toml
runs/                    ← 旧实现跑出来的会话数据（保留，Phase 3 当迁移样本）
_archive/v1-20261203/    ← 旧实现（只读）
fang/                    ← 更早的实验副本，未归档，不要参考
deepseek-harness-master/ ← 参考源码（只读）
```

---

## 下一步（决策确认后）

1. Phase 1：`kernel/`（errors / ids / clock / cancel / events / container）+ 分层测试
2. Phase 2：`llm/`（types / adapter / openai_compat / retry / meter）+ `FakeLlm`
3. Phase 3：`session/`（events / log / store / surface / repair）+ 崩溃恢复测试

---

## 如何恢复上下文（给重启后的 AI / 新会话）

```
1. 读 PROJECT_STATE.md（本文件）→ 知道在哪
2. 读 DECISIONS.md 的"待确认"段 → 有没有卡住的决策
3. 读 ROADMAP.md 当前 Phase 的"出口" → 知道验收标准
4. 读 ARCHITECTURE.md 对应章节 → 知道契约
5. 看 src/ 与 tests/ 实际状态 → 以代码为准
6. 继续工作；收工时更新本文件
```

**不要**从 `docs/research/` 开始读——那是参考资料，不是施工图。

---

## 已知风险

| 风险 | 影响 | 应对 |
|---|---|---|
| 网关要求黏性 session header | Phase 2 可能接不上真实模型 | `openai_compat` 支持任意自定义 header；先用 FakeLlm 开发 |
| 单人对 asyncio 取消语义易写错 | 取消后日志出现半死状态 | `CancelToken` 闭集 + 取消专项测试（Phase 4 出口） |
| 压缩与 surface replace 的 seq 校验 | 写错会静默吞对话 | `sourceEventSeqs` 覆盖率强制校验 + 恢复测试 |
| 范围膨胀（想同时做 UI/MCP/World） | 内核永远到不了 M2 | 里程碑出口条件写死；P7 之前不碰前端 |
| 旧代码的"熟悉感"诱惑 | 抄回旧结构 | 旧实现只作参考，不作为起点 |

---

## 变更日志（本文件）

- 2026-12-03：Phase 0 完成，等待架构确认。旧实现归档，环境升级到 3.13。
