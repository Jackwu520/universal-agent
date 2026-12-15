# 测试

98 个测试文件，按**验证强度**分 5 桶。分桶不是为了好看，是为了回答"我刚改了 X，
该跑哪一桶"。

| 桶 | 个数 | 跑它要多久 | 什么时候跑 |
|---|---|---|---|
| `unit/` | 47 | 秒级 | 改一个模块之后 |
| `integration/` | 31 | 十几秒 | 改多模块协作（循环 / 会话 / 工具链）之后 |
| `plugins/` | 5 | 十几秒 | 改装配：世界开关、MCP、技能安装之后 |
| `e2e/` | 13 | 分钟级 | 改入口 / 配置 / 需要真进程的地方之后 |
| `architecture/` | 2 | 亚秒 | 改目录结构、文档、架构图之后 |

各桶必须能**单独**运行与收集，桶之间不许互相 import 测试模块；共享装配放 `tests/fakes/`
（见下）。

```bash
pytest tests/unit            # 最快的反馈
pytest tests/architecture    # 结构与文档没有漂移
pytest                       # 全量（默认跳过 `live` 标记）
pytest -m live               # 真的调外部服务，手动跑
```

## 分桶的判据

不是凭感觉，是按依赖边界判的，可复现：

1. **`architecture/`** —— 不 import 运行时，只读文件系统与 AST。它们守的是
   "目录结构与文档没有漂移"，跑得比任何测试都快，所以放在最前面跑。
2. **`e2e/`** —— 有真实进程边界：`TestClient` / 起 HTTP 服务 / `subprocess` /
   窗口 / **真实外部服务**（`pytest.mark.live`）。这些是唯一可能因为"外网抖了"
   而红的测试。
3. **`plugins/`** —— 测"外部扩展怎么被装进来"：MCP server 挂载、技能安装、
   世界开关、provider 注册。它们跨很多模块，但测的是**接缝**。
4. **`integration/`** —— 多模块协作，全在进程内：Agent 循环、会话事实层、
   工具执行链、上下文预算、崩溃恢复。
5. **`unit/`** —— 一个模块的行为。手机世界的 15 个测试大多在这里：它们是纯逻辑
   （控件树解析、动作验证、敏感页判定），不需要真机也不需要 Agent。

判据里有一条容易误解：**用 `subprocess` 不等于 e2e**。`test_export.py` 里也可能
起进程，但那是被测代码的行为，不是测试的进程边界。这里的分桶看的是"测试自己
要不要跨进程边界去验证"，不是"被测代码有没有副作用"。

## 共享夹具

```
tests/
├── conftest.py      把 tests/ 挂上 sys.path，让各桶都能 import 下面的共享件
├── fakes/           FakeLlm 等假实现（假模型、假设备）+ loop_harness.py / product_kit.py 共享装配
├── fixtures/        mcp_echo_server.py：故意不用官方 SDK 写的假 MCP server
├── unit/ integration/ plugins/ e2e/ architecture/
```

`fakes/` 与 `fixtures/` **不是**测试桶，是共享件。别把它们搬进某个桶里——
一搬，另外四桶就得从这里 `..` 上去引用。
