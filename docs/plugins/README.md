# 怎么把一个新能力接进来

先分清三件事，走错门的返工成本都很高：

| 你想加的东西 | 该放哪 | 判断依据 |
|---|---|---|
| 操作某一类**外部系统**（手机、车机、打印机、数据库） | `extensions/worlds/<name>/` | 它有**自己的状态**、自己的失败模式、自己的风险默认值 |
| 不碰外部系统、跟"操作什么"无关的工具 | `extensions/capabilities/tools/definitions/` | 它只是读写本机文件、起进程、算东西 |
| 别人写好的服务，用协议接 | `extensions/integrations/` | 有现成 server（MCP）或现成 HTTP 契约（Connector） |

**分不清就看风险**：一个工具的风险等级取决于"它操作的东西坏了会怎样"。
`read_file` 坏了是读不到；`mobile_tap` 坏了是点到了付款按钮。后者要一个 world 来承载
自己的判定规则，前者不需要。

---

## 一、加一个 world

三个子包，按「看不看得见」和「怎么送达」切，一个 world 里最多就这三样：

```
extensions/worlds/<name>/
├── resources/     纯数据与纯函数：状态模型、解析器、词表。全部能离线测
├── services/      能做的事：capability 定义 + 动作后的判定 + 该 world 特有的硬规则
└── providers/     怎么送达：唯一接触 subprocess / socket / 第三方 SDK 的地方
```

`services/caps.py` 里定义 `<Name>Store` Protocol，**只描述能看什么、能做什么**；
`providers/` 提供实现（真机一个、内存假设备一个）。这样"命令发出去了"没法伪装成
"操作成功了"——判定在 services 层，不在 provider 层。

四条硬约束（前三条由 `tests/architecture/test_layering.py` 机器检查）：

1. world 不许 import `agent/runtime`、`agent/context`、`platform/bootstrap`——
   世界不该知道 Agent 怎么跑；
2. world 之间**不许互相 import**，包括"就借用一下那个模型"；
3. world 只能向下依赖 `agent/kernel`、`extensions/capabilities`、`agent/intelligence`、`security`；
4. 装配只改一处：`platform/bootstrap/application.py` 里的 `WorldGroup` 列表。
   别在 world 内部自己往注册表里塞工具。

最少要写的文件：

- `extensions/worlds/<name>/__init__.py` —— 包 docstring 说明"它操作什么、边界在哪"，
  并 re-export `build_<name>_tools` / Provider 类；
- `extensions/worlds/<name>/resources/model.py` —— 数据契约；
- `extensions/worlds/<name>/services/caps.py` —— Store Protocol + capability；
- `extensions/worlds/<name>/providers/` —— 至少一个 `fake.py`，没有它就没法在 CI 里测；
- `platform/bootstrap/application.py` —— 一个 `WorldGroup`；
- `bundles/<某个产品>/bundle.yaml` —— 声明"这个产品要装世界"（见下）；
- `docs/architecture/MAP.md` —— 逐文件登记，`test_docs_layout.py` 会拦。

## 二、加一个内置工具

放 `extensions/capabilities/tools/definitions/`，然后在
`extensions/capabilities/tools/definitions/` 里登记 schema。两件事必须同时做：
只写实现不登记 = 模型永远看不见；只登记不写实现 = 调用时报错。

风险等级在 schema 里写死（`DangerLevel.READ/WRITE/DESTRUCTIVE`），
**不要在函数体里再判一次"要不要问用户"**——审批只在 `security/policy/` 一处。

## 三、接一个 MCP server / Connector

- MCP（stdio）：`extensions/integrations/mcp/`。工具自动发现、自动注册，
  不需要写 Python。
- Connector（声明式 HTTP）：`extensions/integrations/`，一个 TOML/JSON 声明
  端点与参数映射，不写代码。

两种情况都**不改** `agent/` 下任何东西。这是"能力皆接缝"的验收标准：
接完如果动了 Agent 本体，说明接缝开错了位置。

## 四、bundle 是什么、现在谁在读

`bundles/<name>/bundle.yaml` 声明一个产品要装哪些世界与工具：

```yaml
name: base
worlds: []
tools: [files, shell, goal, todo, memory, skills, visual]
requires_env: []
```

**现在没有任何代码读它。** 它是声明，不是配置——真正的装配在
`platform/bootstrap/application.py`，真正的开关是 `profiles/<name>.yaml` 里的
`UA_*` 环境变量。`bundles/README.md` 里写明了这件事，`tests/architecture/test_repo_layout.py`
守住"bundle 里写的世界名必须真实存在"，仅此而已。

要让 bundle 真的生效，得先有一个 `bundles/loader.py` 把它翻成 `WorldGroup` 列表——
这是刻意没做的事，不是漏了。
