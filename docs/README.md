# docs/ 怎么放

六个桶，按「这份文档回答什么问题」分，不按「它是 md 还是 html」分。
新写一份文档之前先认桶，认不出来通常说明这份文档还没想清楚要回答什么。

| 桶 | 回答的问题 | 现在有什么 |
|---|---|---|
| [`architecture/`](architecture/) | 这东西是怎么搭起来的？为什么这么搭？ | `MAP.md` 逐文件索引 · `ARCHITECTURE.html` 能力视图 · `design.md` / `原则.txt` · `ENGINE_GAP.md` · `AGENT_CAPABILITY_MAP.md` · `research/` DSH 逆向研究 |
| [`contracts/`](contracts/) | 模块对外承诺了什么？ | `CLASS_CATALOG.md` / `FUNCTION_CATALOG.md`（含 `02_` / `03_` 长版）· `DEPENDENCY_GRAPH.md` · `AGENT_EXECUTION_FLOW.md` · `CLASS_INVENTORY_BY_TYPE.md` |
| [`plugins/`](plugins/) | 怎么接一个新能力进来？ | 新增 world / 内置工具 / MCP / bundle 的落点 |
| [`development/`](development/) | 接下来做什么？代码体检结果如何？ | `CODE_AUDIT_*.md` · `ROADMAP.md` · `LEARNING_ROADMAP.md` |
| [`guides/`](guides/) | 怎么用？哪里能看见？ | `screenshots/`（README 里那些图的出处） |
| [`operations/`](operations/) | 能上线了吗？怎么验收？ | `agent_readiness/`（就绪度报告、能力矩阵、差距清单、验收计划） |

## 三条硬规矩

1. **`architecture/MAP.md` 与代码同一个提交改。** 加删改任何一个 `.py`，
   同一次提交里改地图，否则 `tests/architecture/test_docs_layout.py` 会红。
   它守三件事：地图不许提不存在的文件、真实文件不许漏登记、路径不许指向旧位置。
2. **`architecture/ARCHITECTURE.html` 的数字由脚本刷。** 别手改
   `data` 块里的行数与文件数，跑 `python scripts/gen_arch.py`；
   `--check` 只报告不写，过期退出码 1（`test_arch_diagram.py` 守同一件事）。
3. **架构图只画有代码的子包。** 只有 `__init__.py` 的预留位进图就是一排空卡片，
   看不出任何信息。口径写在 `test_arch_diagram.real_packages()` 和
   `scripts/gen_arch.py:package_sizes()` 里，两边必须一致。

## 仓库根的那几份为什么不搬

`ARCHITECTURE.md`（为什么这么分层）、`DECISIONS.md`（定了什么、否决了什么）、
`README.md`（怎么跑起来）是**入口**，读者从根目录开始找，藏进 `docs/` 反而多一跳。
`docs/` 里放的是"进来之后要查的东西"。
