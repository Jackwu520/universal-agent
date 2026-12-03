# TODO

> 规则：这里只记**明知没做**的东西，每条必须写清「为什么不做 / 现在用什么顶着 / 什么时候做」。
> 代码里不允许出现 `pass`、`TODO:`、`NotImplementedError` 冒充进度。
> 一旦某条被实现，从这里删掉并写进 `CHANGELOG.md`。

---

## 阶段性缺口（按 Roadmap 会自然关闭）

| # | 缺口 | 现在用什么顶着 | 计划 |
|---|---|---|---|
| T-01 | 没有真正的沙箱隔离 | `LocalBackend` 只做路径白名单 + 超时 + 输出截断，**明确不是安全边界** | P21（Docker / bwrap） |
| T-02 | 没有 SQLite 索引 | 会话列表直接扫 `runs/*/meta.json`（会话数少时可接受） | P16 |
| T-03 | 没有 zstd / 分段存储 / 格式迁移链 | 纯 JSONL，`format_version=1`，读时留 `upgrade()` 钩子 | 有性能或格式演进需求时 |
| T-04 | 没有投影水位游标 | 每次全量 fold（正确但慢） | 上下文压力成为瓶颈时 |
| T-05 | 没有 PTC（程序化工具调用） | 多轮 tool call | 不计划 |
| T-06 | 没有 ACP / SDK / 远程协议 | HTTP API（P16） | 有外部宿主需求时 |
| T-08 | 没有 Fork | `session/end-seed` 事件类型已预留 | P19 |
| T-09 | 没有向量记忆 / RAG | 文件式项目记忆 + 按需注入 | P11 之后按需 |
| T-10 | 没有多模态输入（图/音） | 只处理文本；`ImageBlock` 类型已定义 | P18 之后 |
| T-11 | ~~没有 Web UI~~ | 已实现（P17，React + Vite，双主题） | 已完成 |
| T-12 | ~~没有 Connector~~ | 已实现声明式 HTTP Connector（P18） | 已完成 |
| T-13 | MCP 不含 OAuth 授权流 | 只支持 stdio / 无鉴权 HTTP | 接 SaaS 时 |
| T-14 | 没有多用户 / 鉴权 / 配额 | 单机单用户 | P21 |
| T-15 | 没有分布式 / 消息队列 | 进程内 asyncio 任务 | 有横向扩展需求时 |
| T-16 | 不支持插件热插拔 | entry-point 静态装配，重启生效 | 不做（见 D-010） |
| T-20 | 改名不留事件 | `PATCH /sessions/{id}` 直接改写 `meta.json`，事件流里没有 `session/title`。标题不是对话事实，删改它不应污染 surface | 需要审计标题变更时再加事件 |
| T-21 | 没有 `fork` | `parent_session` 字段已留，`session/end-seed` 未实现 | P19 |
| T-22 | 事件类型闭集 = 19 个 | 钩子/后台任务事件未落地；`todo/update`、`compaction`、`task` 已落地 | 随对应 Phase |
| T-23 | 真实 SIGKILL 恢复用例未写 | 当前用"构造崩溃后磁盘状态"覆盖同一批规则 | P4 出口补 `slow` 用例 |
| T-24 | ~~没有 CLI~~ | `ua chat/run/sessions/show/export/tools/skills`（P7 已完成） | 已完成 |
| T-26 | Job 不持久化 | 进程退出即丢；`submit(factory)` 已为"从快照重建"留位 | 有跨重启需求时 |
| T-28 | 没有补丁式编辑（`apply_patch`） | `edit_file` 要求 `old_string` 唯一匹配；大文件多处修改要传多次全文上下文 | 多文件重构成为日常操作时 |
| T-29 | 图片输入未接通 | `ImageBlock` 类型已在 llm 层定义，工具与 provider 未处理 | P18 之后 |
| T-30 | MCP 只支持 tools | resources / prompts / sampling 未实现；server→client 请求被忽略 | 有真实 server 需要时 |
| T-32 | 没有真实 World（Home/MQTT） | Mock World（内存设备）顶着，只证明链路通，不证明连接/重连/订阅可用 | World Phase 1 |
| T-33 | 工具卡不按 `output_model` 渲染 | 契约已建立，前端仍按工具名分支；观察类结果只能显示成文本 | World Phase 1 之后 |
| T-34 | World 端口没有连接生命周期 | Mock World 的状态在闭包内存里，没有 connect/close/重连/断线降级 | 接真实 MQTT 时 |
| T-35 | 截图等大对象未走附件存储 | 文本走 spill；图片若进事件流会让会话文件涨到几十 MB | 做 Mobile 时 |
| T-31 | Windows Proactor 管道噪声 | 强杀子进程后 pytest 收尾打 1–2 条 `closed pipe` 警告；退出码正常 | CPython 修复或换 Selector 循环 |
| T-32 | 审批只能"本次会话全允许" | CLI 的 `a` 是内存态；没有持久化的"永久允许"规则文件 | 与 T-18 一并定 |

---

## 待决策遗留

| # | 事项 | 说明 |
|---|---|---|
| T-17 | Anthropic 原生协议适配 | V1 只有 OpenAI-compatible（D-006）。若你需要 Claude 原生 thinking/缓存字段，需另议 |
| T-18 | 审批的"永久允许"粒度 | 现在是会话内存态（CLI 输入 `a`）；是否落成规则文件按路径/命令记忆，待定 |
| T-19 | 后台任务的进程模型 | 已定：进程内 asyncio（D-022）；跨重启续跑需要任务快照，见 T-26 |

---

## 交付前必须清理

- [ ] `fang/`、`learning/`、`home-generative-agent-main/`、`mqtt-master/`、`_reference/` 都是历史资料，
      发布前应移出仓库主干，避免误导
- [ ] `.env` 里的真实 key 在开源/分享前必须吊销重建
