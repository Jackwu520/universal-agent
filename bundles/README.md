# 插件组合包

一个组合包回答的是：**这套方案里装了哪些世界、哪些工具、需要哪些凭据。**

```
bundles/<name>/bundle.yaml
```

## 现在谁在读这些文件

**运行时没有任何消费者。** 这是这一层最需要说清楚的一件事——含糊过去就会变成"我以为改了 bundle 就生效了"。
本目录下的 `bundle.yaml`（以及 `config/default.yaml`、`config/logging.yaml`）都是**声明性目录/说明资产**，
运行时不会加载；它们只是"这个组合包里到底有什么"的说明与核对依据。

当前的装配是 `src/universal_agent/bootstrap/application.py` 里的 `Runtime.create()`，
它读的是 `Settings`——实际配置来自**环境变量 / profile（`profiles/*.yaml`）/ 工作区 `.env`**
（`Settings` 定义在 `src/universal_agent/config/settings.py`）。要让一个世界开起来，改的是环境变量：

```bash
# 等价于 mobile_control 里的 worlds[0]
UA_MOBILE_WORLD=adb
UA_MOBILE_SERIAL=R5CT30XXXXX
```

日志也不读 `config/logging.yaml`，而是由 `src/universal_agent/observability/logging.py` 的
`setup_logging()` 按 `UA_LOG_LEVEL` / `UA_JSON_LOGS` 驱动。

所以 bundle 现在的角色是**声明**而不是**开关**：它是"这个组合包里到底有什么"的
参考单一事实来源——用来核对 profile 有没有漏配、用来给人看、将来给插件消费层使用
（当前没有 `platform/` 目录，也没有对应插件消费实现）。

## 那为什么现在就要建

因为 `profiles/` 里的每一份方案都能对应到这里的某一包。两处说法不一致时，
`tests/architecture/test_repo_layout.py` 会红：它检查 bundle 里写的世界名是不是真的存在于
`src/universal_agent/world/`、出现的每个 `UA_*` 键名是不是真的在 `config/settings.py` 里被读到
（注意：测试只校验世界名与键名存在性，不校验字段结构）。没有这层检查，五份 YAML 会在两个月内变成五种说法。

## 五个包

| 包 | 状态 | 一句话 |
|---|---|---|
| `base` | 可用 | 最小可用：文件 / shell / 计划 / 记忆 / 只读抓取 |
| `personal_assistant` | 可用 | base + 音乐 + 新闻 + 家居（内存假设备） |
| `mobile_control` | 可用 | base + 真机 adb |
| `smart_home` | 可用 | base + MQTT / Home Assistant |
| `voice_interaction` | 可用 | base + 本机语音：按键讲话、流式识别、本地合成（唤醒词/连续对话未实现） |

## 字段

| 字段 | 含义 |
|---|---|
| `name` / `label` / `detail` | 标识与一句话说明 |
| `status` | `可用` 或 `预留`；预留表示这个组合现在跑不起来 |
| `depends_on` | 依赖的其他 bundle |
| `worlds[]` | 世界条目列表：`name` 世界名 + 开关/默认值/环境变量键（目前仅 base 与 voice_interaction 为空数组） |
| `worlds[].provider_env` | 选择该世界 provider 的**环境变量名**（不是值本身，如 `UA_MOBILE_WORLD`） |
| `worlds[].default` | 对应 provider 开关的默认值（如 `mock` / `off` / `rss` / `adb`） |
| `worlds[].required_env` | 该世界下必填、不填就跑不起来的键（目前仅 `mobile_control` 在 `worlds[0]` 内使用） |
| `worlds[].optional_env` | 该世界下一组可选键（目前仅 `smart_home` 在 `worlds[0]` 内使用，列出 MQTT/HA 连接键） |
| `tools[]` | 需要的工具组（组名与架构图里的工具清单一致；目前仅 `base` 有） |
| `requires_env` | **bundle 顶层**字段：不填就跑不起来的键列表（**不是**可选优化项） |
| `optional_env` | **bundle 顶层**字段：可选增强能力键（目前仅 `mobile_control` 使用，视觉三件套） |

### 键名不一致的现状（只做文档说明，不统一键名）

当前各 bundle 的键名并未统一，且同名键在不同层级含义不同；因为运行时没有消费者、也
没有 schema 校验，强行改名只会改变声明语义而无消费端可对齐，所以现阶段只在文档里写明：

- **`requires_env`（bundle 顶层）** 与 **`required_env`（`worlds[]` 条目内）** 是两个不同的键：
  `base` / `personal_assistant` / `smart_home` / `voice_interaction` 用顶层 `requires_env`；
  `mobile_control` 不用顶层 `requires_env`，而是在 `worlds[0]` 内用 `required_env: [UA_MOBILE_SERIAL]`。
- **`optional_env`** 在 `mobile_control` 里出现在 **bundle 顶层**（视觉三件套），
  在 `smart_home` 里出现在 **`worlds[0]` 条目内**（MQTT/HA 连接键），层级不一致。
- **`provider_env`** 只出现在 `worlds[]` 条目内，值是"开关环境变量名"；
  `smart_home` 又把 `UA_HOME_WORLD` 写进了顶层 `requires_env`，与其他包的"顶层 `requires_env` 只放凭据/必填键"语义有重叠。
- 阅读或后续消费这些 YAML 时，请按**层级 + 字段表**理解，不要把 `requires_env` 与 `required_env` 当成同一个键；
  是否统一键名留待真正出现运行时消费端时再裁决。
