# TEST_AUDIT — 测试执行结果与质量情况

> 执行环境：Windows · Python 3.13.12 · pytest 9.2.0 · venv `.venv`
> 执行时间：2026-12-11 18:0x，全量单次运行
> 原始证据：`.ua/junit_v7.xml`（junit 格式，pytest 自己写出，不受收尾清理影响）
> **本阶段没有修改、跳过、标记任何测试用例来让结果变绿。**

---

## 1. 执行结果

```bash
.venv/Scripts/python.exe -m pytest -q --junit-xml=.ua/junit_v7.xml
```

| 指标 | 数值 |
|---|---|
| 用例总数 | **1,046** |
| 通过 | **1,046** |
| 失败 | **0** |
| 错误 | **0** |
| 跳过 | **0** |
| 总耗时 | **142.3 s**（墙钟约 145 s） |
| 退出码 | 进程被沙箱清理钩子拦（见 §6），但 junit 里 `failures=0 errors=0` |

> **判红绿只认 junit 的 `failures` / `errors`，不认退出码。**
> `.ua/pytest_v5.log`（上一轮）末尾有 `exit=0` 也是同一现象：pytest 跑完了，收尾删临时目录被安全策略拦。

---

## 2. 按桶拆分

| 桶 | 用例 | 占总数 | 耗时 | 占比耗时 | 失败 | 跳过 |
|---|---:|---:|---:|---:|---:|---:|
| `unit` | 623 | 59.6% | 5.7 s | 4.0% | 0 | 0 |
| `integration` | 162 | 15.5% | 10.8 s | 7.6% | 0 | 0 |
| `plugins` | 64 | 6.1% | 4.9 s | 3.4% | 0 | 0 |
| `e2e` | 152 | 14.5% | **119.3 s** | **83.8%** | 0 | 0 |
| `architecture` | 45 | 4.3% | 1.6 s | 1.1% | 0 | 0 |
| **合计** | **1,046** | 100% | **142.3 s** | 100% | **0** | **0** |

### 两条值得注意的分布

1. **`e2e` 用 14.5% 的用例吃掉了 83.8% 的时间**（平均 0.78 s/例）。它是子进程级测试
   （真起的 CLI / 真 adb 替身 / 真 uvicorn），慢是必然的。若要提速，只能减少 e2e 的进程数，
   不能靠"改小超时"——那会让它变成 flaky。
2. **`architecture` 45 例只花 1.6 s**，但它守的是最容易烂的东西（分层、地图、架构图、仓库布局）。
   投入产出比最高的一组。

---

## 3. 分桶是怎么分的（判据，不是感觉）

| 桶 | 判据 |
|---|---|
| `unit` | 纯函数或单类，无 IO、无子进程、无事件循环之外的协作 |
| `integration` | 多模块协作，进程内（真 JsonlStore、真 builder、真 executor） |
| `plugins` | 扩展点装配：MCP 接线、Skill 安装、World 注册、`worlds.json` 开关 |
| `e2e` | 起子进程或真网络（CLI、uvicorn、adb 替身、崩溃恢复） |
| `architecture` | 元测试：读源码做断言，被断言的代码本身不被执行 |

> **"用了 subprocess 不等于 e2e"** 这条判据写在 `tests/README.md` 里。
> 反过来也成立：`test_recovery.py` 用真 `JsonlStore` 落盘再重读，它在 `integration`，
> 因为它验的是存储层语义，不是"产品能不能跑起来"。

---

## 4. 覆盖率：本阶段没有可信数字

`.venv` 里**没有安装 `pytest-cov`**：

```
$ python -c "import pytest_cov"
ModuleNotFoundError: No module named 'pytest_cov'
```

按纪律"不允许凭空补全"，这里**不给行覆盖率百分比**。

替代指标（可复现）：统计每个坐标被多少个测试文件 `import`（AST 解析，不认注释）。

| 坐标 | 引用它的测试文件数 | 判读 |
|---|---:|---|
| `extensions/capabilities` | 37 | 最受保护 |
| `agent/intelligence` | 36 | — |
| `agent/kernel` | 34 | — |
| `security` | 31 | — |
| `extensions/worlds` | 26 | mobile 一家贡献 6 个文件 |
| `agent/context` | 19 | — |
| `platform/bootstrap` | 12 | 装配路径 |
| `platform/infrastructure` | 12 | — |
| `platform/configuration` | 11 | — |
| `agent/runtime` | 8 | **偏低**：loop 是核心，只有 8 个文件直接测它（e2e 里间接覆盖） |
| `interfaces` | 6 | API / CLI 主要在 e2e 里跑 |
| `extensions/integrations` | 3 | MCP 只有接线测试，协议细节靠 `fixtures/mcp_echo_server.py` |
| `platform/services` | 1 | 只有 `test_kernel_container.py`（对应"未接线"结论） |
| `platform/events` | **0** | 空占位，无可测 |
| `platform/plugins` | **0** | 空占位，无可测 |

**这张表不能当覆盖率读**：一个测试文件可以只 import 一个坐标却测得很浅，
也可以像 e2e 那样不 import 却把整条链路跑一遍。它的用途是**定位"完全没有测试碰过"的地方**——
只有 `platform/events` 与 `platform/plugins` 两处，而它们本来就没有实现。

---

## 5. 没有测试保护的重要功能

按"重要"筛，不是按"没测"筛：

| 功能 | 现状 | 风险 |
|---|---|---|
| **`agent/runtime/agent_loop/loop.py` 的分支覆盖** | 有 8 个测试文件 import 它，但 847 行的主循环里"重试 / 取消 / 漂移 / 压缩触发"这些分支主要靠 e2e 间接覆盖 | 中：改循环语义时容易只跑通 happy path |
| **`repair.py`（崩溃修复）** | 有 8 处测试调用，**但生产不接线** | 高：测试保护的是一个没人走的功能，看起来"恢复是绿的" |
| **`TokenMeter`** | 1 处测试 | 高：记账口径没有端到端断言 |
| **`JobManager`** | 有测试，生产不接线 | 中：同上 |
| **`ServiceContainer`** | 8 个用例（`test_kernel_container.py`），生产 0 调用 | 低：删掉也不影响功能 |
| **MCP 协议细节**（分页、非文本内容块、超时差异） | 3 个文件 + 一个 echo server | 中：真实 server 的行为差异覆盖不到 |
| **桌面端 `interfaces/desktop`** | 663 行，无独立测试（需 GUI） | 中：改动无回归保护 |
| **`platform/configuration` 的 54 个 `UA_*` 键** | 11 个文件引用；`test_repo_layout` 只验"键被读到"，不验"值生效" | 中：默认值写错不会被抓 |

---

## 6. 无法执行 / 环境相关的部分

| 项目 | 情况 |
|---|---|
| `@pytest.mark.live` 用例 | **0 个**。`pyproject` 注册了 `live` 标记、`addopts` 里写着 `-m 'not live'`，但**没有任何用例打这个标记** |
| 真实 LLM 网关冒烟 | 因此**不存在**。README 里"`pytest -m live` 真实网关冒烟"目前指向一个空集合 |
| `scripts/mobile_*.py`（4 个） | 需要真 adb 设备，**不是测试**，CI 不跑。它们的存在不代表有回归保护 |
| 沙箱清理钩子 | 每次 pytest 结束清理临时目录 >50 文件会被拦（`SAFE_DELETE_BULK_CONFIRM_REQUIRED`），表现为"命令失败但测试已通过"。这是环境问题，不是测试失败 |

> 关于 `live`：这不是"测试失败"，而是**测试缺失**。
> 一条命令（`grep -rn "@pytest.mark.live" tests | wc -l` → `0`）就能复现。
> 它影响的是"接真实模型会不会炸"这类问题只能靠人肉跑 CLI 发现。

---

## 7. 测试资产

| 资产 | 内容 |
|---|---|
| `tests/conftest.py` | 把 `tests/` 挂进 `sys.path`（不加 `tests/__init__.py`，否则要求每层都是包） |
| `tests/fakes/fake_llm.py` | 假 LLM：按脚本吐 chunk，用来测循环而不用网络 |
| `tests/fixtures/mcp_echo_server.py` | 一个真的 stdio MCP server，测协议而不是 mock 协议 |
| `tests/README.md` | 5 桶判据 + 可复现要求 |

**用例最集中的文件**（说明风险也集中）：

| 文件 | 用例数 |
|---|---:|
| `unit/test_mobile_caps.py` | 80 |
| `unit/test_mobile_verify.py` | 69 |
| `e2e/test_mobile_adb.py` | 63 |
| `unit/test_mobile_vision.py` | 32 |
| `unit/test_music.py` | 31 |
| `unit/test_mobile_input_launch.py` | 30 |

前 6 名里 5 个是 mobile world——**这与"mobile 占 46% 代码量"是一致的**，
不是"测试偏科"，而是投入倾斜的自然结果。

---

## 8. 本节结论

1. **1,046 例全绿、0 跳过、0 失败**，结果可复现（junit 为证）。
2. **没有覆盖率数字**，因为没有 `pytest-cov`。想拿真数字，第一步是装它，不是猜。
3. **最重要的一条不是"测试通过"，而是"有两处测试在保护没人调用的代码"**
   （`repair` / `JobManager`）——这会让"测试全绿"产生虚假安全感。
4. **`live` 标记是空的**，`pytest -m live` 什么都不会跑。
5. 唯一"无测试"的两个坐标（`platform/events`、`platform/plugins`）也是唯一"无实现"的两个坐标，
   逻辑自洽，不算缺口。
