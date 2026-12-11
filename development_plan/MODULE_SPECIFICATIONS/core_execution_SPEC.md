# SPEC：core/execution — 一切副作用的唯一出口

> 源码快照 2026-12-11 · 5 个模块文件 · 依赖：kernel/llm/execution；不得依赖 tools。
> 不变量 3：一切副作用只能从 execution/ 出去；tools 不知道是本地、容器还是远端。

---

## 1. 模块目标
提供路径监狱、可取消子进程、输出上限与可观察句柄，让本地文件/命令副作用有唯一、可审计的出口。

## 2. 职责范围
- `ShellRunner` / `FileSystem` Protocol（`base.py`，执行环境抽象）
- `Workspace`：根目录 + 越界检查（路径监狱）
- `LocalExecution`：read/write/list/glob + `start()`/`run()`（超时杀进程树、如实报 timed_out）
- `ExecHandle` / `ExecRegistry`：正在跑的命令的句柄（读输出/等/杀/关闭）
- 输出截断与解码（`output.py`：`truncate_middle` 保头尾、`StreamDecoder`）

## 3. 非职责范围
- 不知道是哪个工具调用（原则：execution 不认识 tools）
- 不判权限（在 core/policy + ToolExecutor）
- 不写会话日志（在 core/session）

## 4. 当前实现（源码核实）
文件：`base.py`（ExecResult/ShellRunner/FileSystem）、`local.py`（ExecError/Workspace/LocalExecution）、`handles.py`（_Stream/ExecHandle/ExecRegistry）、`output.py`（truncate_middle/StreamDecoder）、`process.py`（spawn/terminate）。

测试：`tests/test_tools.py:112`（路径监狱）、`test_tools.py:236/259/296`（shell 超时转后台/后台任务）、`test_tools.py:312`（shell 取消）、`test_desktop.py`（selftest 在本进程/server loop 跑命令）。

## 5. 目标能力
保持路径监狱与子进程治理；Computer World 若补契约（P3），复用本模块作为承载，不改本模块接口。

## 6. 现有类清单
`ExecResult`·`ShellRunner`·`FileSystem`·`OutputSlice`·`_Stream`·`ExecHandle`·`ExecRegistry`·`ExecError`·`Workspace`·`LocalExecution`·`StreamDecoder`。（均 KEEP）

## 7. 候选新增类
无。Container/远端执行（若未来需要）通过实现 `ShellRunner`/`FileSystem` Protocol 注入，**不改本模块**。

## 8. 需要调整职责的类
全部 **KEEP**。本模块是项目最稳定的部分之一，不需要调整。

## 9. 函数级规格（核心）

| 函数 | 签名 | 职责 / 业务规则 | 调用者 → 被调用者 | 异常 / 状态 | 测试 | 标记 |
|---|---|---|---|---|---|---|
| `Workspace.resolve` | `(path: str) -> Path` | 路径监狱：越界拒绝；相对根解析 | 所有 file/shell 工具 → — | 越界 → ExecError | test_tools:112 | KEEP |
| `Workspace.switch` | `(root) -> Path` | 换根返回旧值（失败时调用方据此回滚） | Runtime.switch_workspace | 白名单校验在上层 | test_profiles/test_tools | KEEP |
| `LocalExecution.read_text` | `async (path, *, limit=200000) -> tuple[str, bool]` | 读文件 + 截断标志 | builtin/files → workspace.resolve | — | test_tools | KEEP |
| `LocalExecution.write_text` | `async (path, text) -> int` | 写文件，返回字节数 | builtin/files | 越界 → ExecError | test_tools | KEEP |
| `LocalExecution.start` | `async (command, *, cwd=None) -> ExecHandle` | 起命令立刻返回句柄 | builtin/shell → spawn → ExecRegistry.add | — | test_tools:259 | KEEP |
| `LocalExecution.run` | `async (command, *, cwd=None, timeout_s=None, cancel=None) -> ExecResult` | 启动并等结束；超时杀进程树，如实报 timed_out | builtin/shell → start/wait/kill | Cancelled 不被吞 | test_tools:236/312 | KEEP |
| `ExecHandle.read` | `(stdout_offset=0, stderr_offset=0, limit=None) -> tuple[OutputSlice, OutputSlice]` | 分页读输出，返回下一次 offset | builtin/shell_output → — | — | test_tools | KEEP |
| `ExecHandle.wait` | `async (*, timeout_s=None, cancel=None) -> bool` | 等结束；超时不杀（区别于 run） | builtin/shell → — | Cancelled | test_tools | KEEP |
| `ExecHandle.kill` | `async () -> None` | 终止进程树并等落定；幂等 | builtin/shell_kill / registry | — | test_tools | KEEP |
| `ExecRegistry.add` | `(handle) -> bool` | 满员先挤结束的；仍满返回 False（不抛） | LocalExecution.start → — | — | test_tools:296 | KEEP |
| `truncate_middle` | `(text, limit) -> tuple[str, bool]` | 保头尾切中间（错误在尾、进度在中） | output 渲染 / spill | — | test_tools | KEEP |
| `spawn` / `terminate` | `async (command, workdir) / (proc)` | 非交互式 shell 进程 / 终止整树 | LocalExecution | 平台差异（Windows/macOS） | test_tools | KEEP |

## 10. 数据结构与 Schema
- `ExecResult(stdout, stderr, returncode, timed_out)`；`ExecResult.ok()`
- `OutputSlice(text, offset, dropped)`；`ExecHandle.status()` / `elapsed_s()`
- `Workspace(root)`：统一用 `/` 显示（Windows 反斜杠进模型上下文会多一次转义）

## 11. 对外接口
`Workspace` / `LocalExecution` 给 `agent/tools/builtin/{files,shell}` 与 `app/product/runtime.py`；`ExecRegistry` 给 Runtime（会话结束整批收掉后台任务）与 shell 工具。

## 12. 依赖关系
依赖 kernel（CancelToken/AgentError/ErrorCode）；被 agent/tools/builtin、app/product/runtime、app/product/desktop 使用。禁止 import tools。

## 13. 调用链
```
builtin/files handler → LocalExecution.read_text/write_text → Workspace.resolve（路径监狱）
builtin/shell handler → LocalExecution.run/start → spawn → ExecHandle → ExecRegistry.add
builtin/shell_output → ExecRegistry.get → ExecHandle.read → truncate_middle
builtin/shell_kill → ExecRegistry.kill → ExecHandle.kill → terminate
Runtime.close → ExecRegistry.close_all → 整批收尾
```

## 14. 异常处理
- 路径越界 → `ExecError`（AgentError 子类，ErrorCode 闭集）
- 子进程根本没被允许启动 → `_blocked_hint` 明确劝止重试（shell.py:78）
- shell 语法撞 cmd.exe → `_syntax_hint` 给改法（shell.py:117）
- 超时 ≠ 杀掉重跑；`ExecHandle.wait` 超时不杀，由 `run` 决定

## 15. 安全要求
- 路径监狱：所有文件工具必须经 `Workspace.resolve`，不许自己拼 path
- 子进程超时杀整树；输出上限（默认 30000 字符）
- `Workspace.switch` 白名单校验在 `Runtime.switch_workspace`（UI 不是越权读文件的口子，D-052）
- 专有目录 `.ua/` 只允许专有工具写（不变量 5）

## 16. 单元测试
现有：test_tools 中路径监狱、shell 超时转后台、后台任务、取消。

## 17. 集成测试
`test_desktop.py::selftest` / `_probe_through_server`：同一组命令在本进程与 server loop 各跑一次，验证执行环境一致。

## 18. 回归测试
- 路径越界始终拒绝（含 `..`、绝对路径、符号链接场景）
- 超时如实报 `timed_out`，不误报成功
- 取消优先于超时

## 19. 验收标准
- grep 确认 builtin/files/shell 无自己拼绝对路径（都经 Workspace）
- 所有副作用出口都在本模块（或 World store）
- 既有测试全绿

## 20. 尚未确认的问题
- 容器/远端执行实现 UNKNOWN（Protocol 存在但只有 LocalExecution 一个实现）
- `StreamDecoder` 在非 UTF-8 场景的回退策略需读源码细节确认
