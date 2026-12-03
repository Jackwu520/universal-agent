# 09 · waterfall.py —— 洋葱式中间件

> 文件：`agent/waterfall.py`（约 58 行，零内部依赖）
> Harness 原型：Cordis 的 `ctx.waterfall(...)` 事件派发

## 全文件功能概括

把一串策略层依次套在"真正要干的事"外面，像洋葱一样：请求从外层剥进去，结果从内层包出来。只有 58 行，却是 `tool_pipeline.py` 三段管线的发动机——审批、超时、重试、计时、结果改写全靠它实现。

三条语义（每条都影响正确性）：

1. **同一个 value 贯穿所有层**：stage 拿到的是最初那份上下文，不是上一步的返回值——传数据靠就地修改上下文，不能靠返回值；
2. **不调 next() 就是否决**：否决不是抛异常，是正常返回一个决定（guard/deny/缓存的实现方式）；
3. **next() 只能调一次**：调两次 = 下游执行两遍，必须立刻报错。

和"责任链模式"的区别：责任链是"谁处理谁返回"；waterfall 是"每层都能**包裹**下游"（next() 前后都能插一脚），所以超时、重试、计时、改写才有地方放。

## 重要函数解析

### `run_waterfall(stages, value, terminal)` —— 唯一入口

- `stages`：策略层列表（安检员）；
- `value`：贯穿始终的同一份上下文（护照）；
- `terminal`：真正的动作（登机口，比如工具本体）；空 stages 时直接调 terminal = 默认放行。

### `invoke(index)` —— 内部递归

"从第 index 个安检员开始走流程"：

- `index >= len(stages)` → 层全走完，调 `terminal(value)` 收尾；
- 否则定义本层的 `next_step`，把 `(value, next_step)` 交给本层，听它发落。

### `next_step()` —— 本层的"按钮"（闭包）

- **递过去时只是函数对象，没执行**（`stages[index](value, next_step)` 里没括号）——是否按、何时按，由安检员的函数体里那一对括号 `nxt()` 决定；
- `called` 标志锁死"只能按一次"，按第二次直接 `RuntimeError`（防工具执行两遍、审批弹两次）；
- 按下 → `invoke(index + 1)` 递归去下一层。

闭包的意义：每层拿到的按钮都是**私有的**（自带 `called` 记账和自己的 `index`），互不干扰。

## 文件流程图

```
run_waterfall(stages, value, terminal)
        │
        ▼
    invoke(0)
        │
        ├── index >= len(stages)？── 是 ──▶ terminal(value)
        │                                   │（真正干活）
        │ 否                                 │
        ▼                                   │
  定义 next_step（闭包：called 锁 + 指向 invoke(index+1)）
        │                                   │
        ▼                                   │
  stages[index](value, next_step)           │
        │                                   │
        ├── 安检员调 next() ──▶ invoke(index+1) ──（递归，同上）──┐
        │                                        │              │
        │                                        └── 结果逐层往回包 ◀┘
        │              （next() 前后的代码 = 包裹：超时/计时/改写都在这）
        │
        └── 安检员不调 next() ──▶ 直接返回自己的值 = 否决（短路，下游全不执行）
```

## 关联模块

| 模块 | 关系 |
|---|---|
| [10-tool_pipeline.md](10-tool_pipeline.md) | 唯一消费者：三段管线每段各跑一个 waterfall |
| `tests/test_waterfall.py` | 三条语义的可执行规格（贯穿 value / 不调即否决 / 二次调用炸掉） |
