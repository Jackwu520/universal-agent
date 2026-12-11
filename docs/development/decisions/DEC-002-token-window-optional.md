# DEC-002 · 预算口径：字符为默认，token 窗口为可选叠加

> 编号：DEC-002 · 日期：2026-12-11 · 批准人：用户（选项 A）· 状态：**APPROVED**
> 关联：`TASK-004`（原 P1-02，G7）· 来源：P1-02 任务书与代码现状不符

---

## 1. 背景

`P1_AGENT_CORE.md` 的 P1-02 要求"发请求前就知道要压"，实现方式是给 `TokenMeter` 加 `estimate()`。

但核对源码后发现两件事：

1. `TokenMeter` **没有任何调用方**（全仓 grep 零命中），只有 `record` / `_pressure` / `snapshot`。
2. 真正在管上下文的是**字符**口径：`AgentConfig.max_chars=160_000`、`compact_at=0.6`、`compact_keep=0.35`，`_messages()` 按 `len(text)` 裁剪并写 `context/trimmed`。

也就是说，P1-02 若照文档做，会把第二套度量硬塞进一个纯字符预算的系统。

## 2. 问题

token 估算与字符预算如何共存？选错会出现两个互相矛盾的预算：压缩按字符触发、发请求按 token 判断。

## 3. 备选方案

| 方案 | 影响 | 结论 |
|---|---|---|
| A. 字符为默认，token 窗口可选叠加（`0 = 关闭`） | 默认行为零变化；声明窗口后才提前压 | **采纳** |
| B. 整体换成 token 估算 | 动 `_messages` 裁剪、压缩阈值、`max_prompt_chars` 与 15 项预算测试，属大规模重构 | 否决（本阶段不做） |
| C. 只给字符估算加保守系数 | 不新增度量，但代码类内容 1 token≈3~4 字符，估乐观了照样被 400 打回，等于没修 G7 | 否决 |

## 4. 最终方案（A）

1. **默认口径不变**：未声明 `context_window_tokens` 时，压缩仍由 `compact_at × max_chars` 触发，`_messages()` 仍按字符裁剪。行为必须与现状**逐字一致**（有回归测试守）。
2. 新增可选配置 `AgentConfig.context_window_tokens: int = 0`（0 = 关闭）。
3. `> 0` 时：发请求前用 `TokenMeter.estimate(messages, tools)` 估算；超过 `window × 0.9`（预留 10% 给输出与估算误差）→ 强制压缩一次，压完重建 request 再发。
4. **每个 turn 最多强制一次**；压缩失败则放弃，退回既有 `CONTEXT_OVERFLOW` → `force` 压缩重试路径，不得形成循环。
5. **估算偏保守**（宁可多压不可溢出）：有本轮上一次 `usage` 时，取 `max(启发式估算, 上次 prompt tokens)` 作为下界。
6. 不引入 `tiktoken` 等新依赖；系数用模块常量，便于以后按 provider 校准。

## 5. 影响范围

- 改变：`AgentConfig` 多一个默认值字段；`Agent` 内部多一个 `TokenMeter` 实例并逐步 `record`（此前该组件是死代码）。
- 不改变：`max_chars`、`compact_at`、`compact_keep`、`_messages` 裁剪语义、`Compactor` 阈值算法、`context/trimmed` 事件格式。
- 未配置窗口时：零事件、零额外压缩、零额外模型调用。

## 6. 后续约束

1. token 判定**只用于提前触发压缩**，不得替代字符裁剪——两套度量职责不重叠。
2. 若未来要统一为 token 单口径，须另开决策（等价于方案 B），不得在实现里悄悄替换。
3. 估算精度须由真实 provider 校准（归 P3 真机契约回放），本阶段只保证"保守不溢出"。
