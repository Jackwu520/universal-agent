# Changelog

格式参考 [Keep a Changelog](https://keepachangelog.com/)，版本遵循 SemVer。

## [Unreleased]

## [0.1.0.dev0] - 2026-12-03

Phase 1–3 落地：内核可用、能连真实模型、会话可持久化与修复。

### Added
- `kernel/`：`AgentError` 族（闭集错误码 / `to_json()`）、`NewType` 标识、
  `Clock` 注入、`CancelToken`（幂等 / 父子级联 / 可取消 sleep）、
  `TypedEventBus`（`emit` 隔离 / `serial` 传播 / `waterfall` 可改写）、
  `ServiceContainer`（惰性单例 / 子作用域 / 逆序释放 / 环检测）。
- `llm/`：7 种 stream chunk、5 种 finish、`fold_chunks()` 折叠器、
  OpenAI-compatible SSE 适配器（usage 双口径 / tool_call 增量拼装 / 错误分类 / 黏性头）、
  `LlmRegistry`（部署名与协议名分离 / 调用代冻结）、`stream_with_retry`（仅零 chunk 时重试）、
  `TokenMeter`。
- `session/`：事件信封 + 14 类事件闭集、`JsonlStore`（torn tail 物理截断 / 中间损坏拒绝 /
  未知类型 fail-closed / seq 连续性校验）、`SessionLog`（创建 / 加载 / 追加 / 检查点 flush）、
  `fold_surface`（replace 遮蔽 + 来源追溯）、`repair`（补 `turn/end`、synthetic `tool/result`、
  关闭未完成 step）、8 个默认投影。
- `tests/`：85 例（kernel / llm / session / recovery / layering），`FakeLlm` 脚本化替身，
  `pytest -m live` 真实网关冒烟。
- `tests/test_layering.py`：AST 扫描 import 方向，且扫描器自身有测试。

### Changed
- 最低 Python 版本 3.11 → **3.12**（PEP 695 命名递归类型，见 D-005）。
- `DECISIONS.md`：P-001~P-004 转为已确认（按推荐方案）。

### Removed
- `_archive/v1-20261203/`：旧实现（8,880 行）按指令删除；仍可从 `dcce11c` / `bd0640b` 取回。

### Added（历史）
- `ARCHITECTURE.md`：系统形状定稿（DSH 机制解剖 → Python 等价设计、分层硬约束、turn/step 时序、
  存储与恢复矩阵、权限三旋钮、扩展接缝、测试策略）。
- `ROADMAP.md`：22 个 Phase + 5 个里程碑，每阶段带出口条件。
- `DECISIONS.md`：4 项待确认架构决策（P-001~P-004）+ 12 项已决实现决策（D-001~D-012）。
- `TODO.md`：19 条明知缺口与临时方案。
- `src/universal_agent/` 包骨架（仅版本声明）。
- Python 3.13 虚拟环境与 `pyproject.toml`（pydantic v2 / httpx / typer / rich；dev: pytest / ruff / mypy）。

### Changed
- 旧实现（`agent/` 8,880 行 + `tests/` + `main.py` + `real_run.py`）整体归档到 `_archive/v1-20261203/`，
  不作为新实现的起点。
- 研究资料统一迁入 `docs/research/`。

### Removed
- 无（没有删除任何用户代码，全部为移动归档）。

---

## [0.0.0] - 2026-12-01 ~ 2026-12-03

- 参考实现研究阶段（旧 v1 实现，已归档）。
