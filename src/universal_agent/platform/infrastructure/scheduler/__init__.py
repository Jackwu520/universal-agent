"""统一时间调度与持久化触发体系（TASK-03）。

- `contracts.py`：调度定义 / 触发记录数据契约与纯时间计算（一次性、固定间隔、
  本地每日、本地每周；IANA 时区与 DST 边界；错过策略）。
- `store.py`：持久化（`data_dir/scheduler/{schedules,triggers}.json`）、旧
  `reminders.json` 兼容迁移与投影、触发记录终态迁移、有界保留。
- `engine.py`：单循环 `UnifiedScheduler`（恢复 → 到期推进 → 派发），
  REMINDER / TASK / HEARTBEAT 三类共用，不建设三套定时器。
- `reminders.py`：旧提醒 API 的兼容外壳，委托统一存储与引擎。
"""
