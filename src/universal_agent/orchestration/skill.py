"""内置编排技能：给 Agent 看的操作手册（不是给人看的教程）。

以 `path=None` 的内置技能常驻 `SkillRegistry`：出现在 L0 技能目录里，模型按需
`load_skill("orchestration")` 加载；用户输入 `/orchestration` 也可直接选择。
内容只描述**怎么用**（何时建任务、怎么派发/查看/发消息/答复/上报），不重复源码注释。
"""

from __future__ import annotations

ORCHESTRATION_SKILL_NAME = "orchestration"

ORCHESTRATION_SKILL_MD = """---
name: orchestration
description: 多智能体编排操作手册（给 Agent）：在群聊里建任务、指派参与者、查看派发、发消息、答复 worker 提问，以及 worker 上报/提问/收件箱用法
---

# 多智能体编排操作手册（给 Agent）

你在**群聊会话**里可以用一套编排工具驱动其他参与者（外部 CLI 或内置成员）：

- 协调者工具（群聊顶层对话可用）：`orchestration_task_create`、`orchestration_status`、
  `orchestration_message_send`、`orchestration_answer`；
- worker 工具（你被派发为某个任务的 worker 时可用）：`orchestration_report`、
  `orchestration_ask`、`orchestration_check`、`orchestration_send`。

同一套动作也有 CLI 等价命令（`ua orchestration ...`），工具与 CLI 读写同一份编排台账。

## 协调者怎么做

1. **先看再动**：`orchestration_status()` 看当前运行的任务、待答提问、门禁与最近消息。
2. **建任务**：`orchestration_task_create(spec="...", title="...", assignee="cli:codex")`。
   - `spec` 是 worker 拿到的完整任务文本，写清目标、范围与验收标准；
   - `assignee` 填参与者引用（参与者 id 如 `cli:codex`，或名字）；**填了 assignee 且任务
     就绪（依赖都完成）后，监督器会自动派发**（通常 1 秒内，不是立即）；
   - 不填 `assignee` 的任务不会自动派发，仅作为待规划事项；
   - `deps` 填任务 id 列表：依赖全部完成后任务才从 `pending` 变 `ready`；`task_id` 可自定义；
   - 需要拆子任务时用 `parent_id` 关联父任务。
3. **发消息**：`orchestration_message_send(subject="...", body="...", to="...")`
   - `to` 留空 = 发给整个编排运行（群组）；也可填参与者引用、`dispatch:<id>`、`run:<id>`、`@all`；
   - `type=worker_done` 不能发群组地址；
   - 发给 `waiting` 派发的消息：若它有待决提问，先答复该提问，唤醒时会一并投递未读消息。
4. **答复提问**：worker 中途提问后派发转为 `waiting` 并给你发 `question` 消息。
   - 直接答：`orchestration_answer(question_id="q_...", answer="...")`；
   - 或线程回复：`orchestration_message_send(subject="...", body="答复内容", reply_to="<question 邮件 id>")`
     —— 自动作为答复写入并触发唤醒；
   - 答复后监督器/唤醒循环会唤醒**同一个 worker** 续跑同一任务（把答复与等待期间收到的消息注入
     续跑回合），你不必重新建任务或重新派发。
5. **写任务需评审**：`mode=write` 的派发成功后，任务回到 `ready`（`result` 是上一轮结论），
   不会自动进入 `completed`；评审通过才完结（可用 `gate`/后续任务承接），需要返工就再派发。

## worker 怎么做（被派发后）

- 收尾：用 `orchestration_report(outcome="succeeded"|"failed"|"blocked", summary="一句话结论", files=[...])`
  上报并结算；或者按末尾【收尾汇报协议】写收尾块——**二选一，先到者生效**，重复上报会被拒绝
  （已结算），无需重试。**不要把收尾当普通消息发。** 失败/受阻时如实填 `failed`/`blocked`。
- 中途确认：`orchestration_ask(question="...", options=["A","B"], timeout_s=300)` 会阻塞等待
  协调者答复，拿到后继续本次回合。超时后问题保持待答、派发保持 `waiting`：本轮可先收尾（或写
  收尾块），答复到达后会被唤醒续跑同一任务——不要臆造答复。
- 收消息：`orchestration_check()` 读取协调者/群聊发给你的消息（默认读取即标已读；`peek=true`
  只看不标；`ack=true` 同时确认收到）。
- 发进展：`orchestration_send(subject="...", body="...", type="status"|"escalation")`，默认发协调者；
  也支持 `to="dispatch:<id>"` / `"@all"` / 同运行参与者 / 协调者地址。
- `orchestration_report` / `orchestration_ask` / `orchestration_check` / `orchestration_send` 只在
  你被派发为 worker 时可用；在普通对话里调用会得到明确的阻断错误。

## 状态与故障语义

- Run：`active` / `completed` / `failed`；Task：`pending` → `ready` → `dispatched` →
  `completed` / `failed` / `blocked`；Dispatch：`dispatched` / `waiting` →
  `completed` / `failed` / `circuit_broken`。
- 派发失败/中止后任务回到 `ready`，监督器按退避自动重试，连续失败达到上限即熔断（`failed`）。
- 已结算的派发不可再上报、不可再投递消息；重复答复同一提问同一内容幂等，不同内容会冲突报错。
- 工具返回的 `code` 告诉你下一步：`TOOL_NOT_FOUND`（id 不存在/不属于当前会话或运行）、
  `TOOL_INVALID_ARGUMENTS`（参数或地址不合法，按提示改）、`TOOL_BLOCKED`（当前上下文不允许，
  例如非群聊会话/非 worker）、`TOOL_FAILED`（状态冲突或执行失败，先 `orchestration_status` 看现状）。
"""

__all__ = ["ORCHESTRATION_SKILL_MD", "ORCHESTRATION_SKILL_NAME"]
