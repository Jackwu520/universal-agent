# Changelog

格式参考 [Keep a Changelog](https://keepachangelog.com/)，版本遵循 SemVer。

## [Unreleased]

### Added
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
