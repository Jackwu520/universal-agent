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
| T-07 | 没有 Subagent / Team | 单 Agent | P19 |
| T-08 | 没有 Fork | `session/end-seed` 事件类型已预留 | P19 |
| T-09 | 没有向量记忆 / RAG | 文件式项目记忆 + 按需注入 | P11 之后按需 |
| T-10 | 没有多模态输入（图/音） | 只处理文本；`ImageBlock` 类型已定义 | P18 之后 |
| T-11 | 没有 Web UI | CLI + curl | P17 |
| T-12 | 没有 Connector | MCP 可覆盖大部分场景 | P18 |
| T-13 | MCP 不含 OAuth 授权流 | 只支持 stdio / 无鉴权 HTTP | 接 SaaS 时 |
| T-14 | 没有多用户 / 鉴权 / 配额 | 单机单用户 | P21 |
| T-15 | 没有分布式 / 消息队列 | 进程内 asyncio 任务 | 有横向扩展需求时 |
| T-16 | 不支持插件热插拔 | entry-point 静态装配，重启生效 | 不做（见 D-010） |
| T-20 | 会话不能改名 | 只保留创建时的 title；没有 `session/title` 事件 | P16（UI 需要时） |
| T-21 | 没有 `fork` | `parent_session` 字段已留，`session/end-seed` 未实现 | P19 |
| T-22 | 事件类型闭集 = 14 个 | 审批/压缩/任务/钩子等事件在各 Phase 落地时增补 | 随对应 Phase |
| T-23 | 真实 SIGKILL 恢复用例未写 | 当前用"构造崩溃后磁盘状态"覆盖同一批规则 | P4 出口补 `slow` 用例 |
| T-24 | 没有 CLI / 无法手动体验 | 只能跑测试；Phase 7 才有 `ua run` | P7 |

---

## 待决策遗留

| # | 事项 | 说明 |
|---|---|---|
| T-17 | Anthropic 原生协议适配 | V1 只有 OpenAI-compatible（D-006）。若你需要 Claude 原生 thinking/缓存字段，需另议 |
| T-18 | 审批的"永久允许"粒度 | V1 按「工具 + 会话」记；是否要按路径前缀 / 命令模式记忆，P8 再定 |
| T-19 | 后台任务的进程模型 | V1 进程内 asyncio；shell 长命令用子进程 handle。跨重启续跑需要 checkpoint，P14 再定 |

---

## 交付前必须清理

- [ ] `fang/`、`learning/`、`home-generative-agent-main/`、`mqtt-master/`、`_reference/` 都是历史资料，
      发布前应移出仓库主干，避免误导
- [ ] `.env` 里的真实 key 在开源/分享前必须吊销重建
