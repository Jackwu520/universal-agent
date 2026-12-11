# 本地运行数据

## 默认不在这里

`Settings` 的默认数据目录是工作区下的 **`.ua/`**（`DEFAULT_DATA_DIR`），不是这个目录：

```
.ua/
├── sessions/       会话 JSONL（唯一事实来源）
├── attachments/    截图与附图（文件名是内容哈希）
├── skills/         装进来的技能
├── spill/          超长工具结果落盘
├── memory.jsonl    长期记忆
├── mcp.json        MCP server 声明
└── worlds.json     世界的开关状态
```

改成这个目录只要一个环境变量：

```bash
UA_DATA_DIR=./data
```

## 那这个目录是干什么的

它是**上面那套布局的可读版本**：三个子目录分别对应"会话 / 记忆 / 其它持久化"，
放进来是为了让"数据落在哪"这件事在仓库根目录就能看见。用 `UA_DATA_DIR=./data`
跑一次，`sessions/` 与 `storage/` 会被真的填上内容。

| 目录 | 装什么 | 谁写它 |
|---|---|---|
| `memory/` | 长期记忆 | `agent/context/memory/providers/store.py` |
| `sessions/` | 会话事件流 | `agent/context/session/log.py` |
| `storage/` | 世界状态等其它持久化 | `platform/bootstrap/application.py`（`worlds.json`） |

## 一个坑

**不要**把 `data/` 和 `.ua/` 混用。两者的区别只有"路径不同"，但会话文件里记的
是绝对路径引用，跨目录搬过去之后旧引用会断。换数据目录等于换一份历史。
