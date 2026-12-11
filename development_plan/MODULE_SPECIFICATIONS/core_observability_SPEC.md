# SPEC：core/observability — 日志与从事件派生的指标

> 源码快照 2026-12-11 · 2 个模块文件 · 依赖：kernel/llm/session/observability。
> 观察者不修改事实流。

---

## 1. 模块目标
提供结构化日志配置与从会话事件流**只读派生**的指标，让运行状况可查询而不污染事实层。

## 2. 职责范围
- `setup_logging`：根 logger 配置（JSON / 人类可读两种 formatter，幂等替换 handler）
- `SessionMetrics.from_events`：从 `SessionEvent[]` 派生用量等指标
- `assistant_text`：拼接 assistant 文本供导出

## 3. 非职责范围
- **不修改事件流**（不变量）
- 不写会话日志（事实在 core/session）
- 不做跨会话集中监控（那是未来 Control Plane）

## 4. 当前实现（源码核实）
文件：`logging.py`（`JsonFormatter` / `HumanFormatter` / `setup_logging`）、`metrics.py`（`SessionMetrics(StrictModel)` / `from_events` / `assistant_text`）。

测试：`test_llm_meter.py:192`（usage 投影）、`test_export.py`（assistant_text 用于导出）、`test_desktop.py`（日志落盘与崩溃钩子，desktop.py::configure_logging）。

## 5. 目标能力
保持只读派生；Control Plane 的 ProjectionReader 读的是 `core/session/projection.py` 与这里的指标，不拷贝日志。

## 6. 现有类清单
`JsonFormatter`·`HumanFormatter`·`SessionMetrics`。（均 KEEP）

## 7. 候选新增类
无。

## 8. 需要调整职责的类
全部 **KEEP**。观察层稳定。

## 9. 函数级规格

| 函数 | 签名 | 职责 / 规则 | 调用者 → 被调用者 | 异常 / 状态 | 测试 | 标记 |
|---|---|---|---|---|---|---|
| `setup_logging` | `(level='INFO', *, json_output=True, stream=None) -> None` | 配置根 logger；重复调用幂等（替换 handler 不叠加） | Runtime / CLI / Desktop 启动 | — | test_desktop | KEEP |
| `JsonFormatter.format` | `(record) -> str` | 结构化 JSON 日志行 | logging | — | test_desktop | KEEP |
| `SessionMetrics.from_events` | `classmethod(events) -> SessionMetrics` | 从事件折出用量/计数等指标（纯函数） | api `/usage` / 导出 | — | test_llm_meter | KEEP |
| `assistant_text` | `(events) -> str` | 按时间拼所有 assistant 文本（导出用） | app/product/export | — | test_export | KEEP |

## 10. 数据结构与 Schema
`SessionMetrics(StrictModel)`；日志字段稳定（D-012：字段名不可变）。

## 11. 对外接口
`setup_logging` 给三个宿主；`SessionMetrics.from_events` 给 API/导出；`assistant_text` 给 export。

## 12. 依赖关系
依赖 kernel/llm/session；被 app/product/api、export、cli、desktop 使用。不依赖 runtime。

## 13. 调用链
`Runtime/CLI/Desktop → setup_logging`；`api /usage → Runtime.usage_view → SessionMetrics.from_events`；`export.render_markdown → assistant_text`。

## 14. 异常处理
- `setup_logging` 幂等（防重复 handler 导致日志双份）
- 观察失败不影响事实流（旁路）

## 15. 安全要求
- 日志字段不含密钥（掩码由 `Runtime.settings_view` 保证）
- 只派生不写入

## 16. 单元测试
现有：test_llm_meter / test_export。

## 17. 集成测试
`test_desktop.py`：日志落盘路径、崩溃钩子接入。

## 18. 回归测试
- 日志字段稳定性（D-012）
- 指标派生与事件一致（重放同一日志得同一指标）

## 19. 验收标准
- 本模块无任何 `SessionLog.append` 调用（grep 确认不写事实）
- 重复 setup_logging 不产生重复日志行
- 既有测试全绿

## 20. 尚未确认的问题
- 跨会话聚合指标当前 UNKNOWN（只有单会话 `SessionMetrics`）；这类能力属未来 Control Plane，不提前做。
