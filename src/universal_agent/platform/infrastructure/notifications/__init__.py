"""统一通知体系（TASK-09）。

- `contracts.py`：统一通知契约、状态机、投递记录、用户反馈、渠道/汇总配置。
- `store.py`：独立有界持久化（先持久化后投递），崩溃恢复与对账。
- `service.py`：通知生成、策略判断、可靠投递、状态记录、恢复与反馈。
- `attention.py`：统一层注意力策略（同类冷却/去重/聚合/每日建议上限）。

本包位于 `platform/infrastructure`（RANK 3），不 import agent/runtime、interfaces、
security 或上层服务。关联信息以 id/引用传入，业务动作由 bootstrap 注册的回调执行。
"""
