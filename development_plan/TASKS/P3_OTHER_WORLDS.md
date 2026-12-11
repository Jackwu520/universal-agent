# P3 任务：其他 World 真实环境验证与能力完善

> 优先级 P3 · 目标：用真实抓取的 JSON fixture 在 CI 里回放验证，补 Computer World 契约。
> **禁止为验收连真设备；禁止把 Fake 通过说成真实通过（G4）。**

---

## P3-01 · 真机/真源契约回放（G4）

- **目标**：把 live 测试（home HA、真 provider）的关键断言整理成真实抓取的 JSON fixture，进 CI 可重复回放；每个 World 加"已验证/未验证"状态表。
- **依赖任务**：P0-01（设计已完成）。
- **涉及模块**：`app/worlds/{home,web,music,news,mobile}`、`tests/`（新增 fixture 回放测试）。
- **涉及文件**：新增 `tests/fixtures/real_world/*.json`（HA state 对象、LLM usage/SSE 分帧、RSS 条目）+ 回放测试文件；各 World README（状态表）。
- **涉及类**：无生产类修改（`HaHomeStore._to_entity` / `OpenAiCompatAdapter._parse` / `RssNewsProvider.parse_feed` 全部 **KEEP**）。
- **涉及函数**：复用现有解析函数；新增 fixture 加载与断言函数（测试代码）。
- **需要新增的接口**：无生产接口；只加测试 fixture 格式（自定 JSON schema）。
- **允许的架构变化**：只加测试代码与 fixture；不改生产解析逻辑（除非 fixture 暴露真实 bug，需单独评审）。
- **不允许修改的范围**：不改 live 测试的 skip 逻辑（A7-5：无 token 时仍 skip，不假通过）；不改 World 契约；不连真实设备抓取新数据（本任务用已有 live 测试注释里点名的坑构造 fixture，或由用户提供真实样本）。
- **测试计划**：A7-1（HA 实体 id 形状、brightness 0-255、unavailable 写法）、A7-2（200 但状态没变 → MISMATCH）、A7-3（真网关 usage/SSE/sticky header 折叠）、A7-4（每 World 状态表）、A7-5（live 诚实性）。
- **验收标准**：CI 中 fixture 回放全绿；live 测试无 token 仍 skip；状态表与实际一致。
- **回滚方案**：删除 fixture 与回放测试即可；生产代码零改动。

---

## P3-02 · Computer World 契约补齐

- **目标**：为当前空壳的 `app/worlds/computer/` 建立契约（能力声明 + 观察 + 动作 + 验证 + fake），复用 `core/execution` 作为承载，不改 builtin 工具语义。
- **依赖任务**：P3-01（验证口径一致）。
- **涉及模块**：`app/worlds/computer/`（当前只有 `__init__.py`）、`core/execution`（只读复用）。
- **涉及文件**：候选 `computer/model.py` / `caps.py` / `tools.py` / `fake.py`（新建）；`app/product/runtime.py`（注册）。
- **涉及类**：候选 `ComputerStore(Protocol)` / `ComputerSnapshot` / `FakeComputerStore`（均为候选设计）。
- **涉及函数**：候选 `build_computer_tools(store)`；复用 `LocalExecution.read_text/write_text/glob/start/run`。
- **需要新增的接口**：Computer World 内部契约（Protocol）；不新增 UA 公共接口。
- **允许的架构变化**：在既有 `computer/` 目录内新增文件（不新建包，符合结构约束）；同步 `docs/MAP.md` 与 `ARCHITECTURE.html`（实施时）。
- **不允许修改的范围**：不改 `agent/tools/builtin/{files,shell}`（避免重复开发）；不改 execution；不 import 其他 World。
- **测试计划**：契约测试 + Fake 一致性 + 分层守门（`test_worlds_do_not_import_each_other`、`test_layering`）；端到端跑一次"读文件→改文件→跑命令"（参照 `test_mock_world.py` 的 Home 闭环）。
- **验收标准**：Computer World 从"空壳 U"变为"契约 VERIFIED（Fake）"；不重复 builtin 已有能力；World 隔离测试全绿。
- **回滚方案**：删除新增文件，恢复空壳目录（builtin 工具仍可用，功能不受影响）。

---

## 阶段边界

- 本阶段**不改** home/web/music/news/mobile 的生产解析逻辑（只验证）。
- 本阶段**不**建 Mobile Runtime（属 P2）、**不**做跨 World 编排（属 P4）。
- 真实设备连接只能由用户在明确授权后进行；本阶段的"验证"是 JSON fixture 回放，不是真机。
