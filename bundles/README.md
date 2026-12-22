# 插件组合包

一个组合包回答的是：**这套方案里装了哪些世界、哪些工具、需要哪些凭据。**

```
bundles/<name>/bundle.yaml
```

## 现在谁在读这些文件

**没有人。** 这是这一层最需要说清楚的一件事——含糊过去就会变成"我以为改了 bundle 就生效了"。

当前的装配是 `platform/bootstrap/application.py` 里的 `Runtime.create()`，它读的是
`Settings`（也就是 `UA_*` 环境变量）。要让一个世界开起来，改的是环境变量：

```bash
# 等价于 mobile_control 里的 worlds[0]
UA_MOBILE_WORLD=adb
UA_MOBILE_SERIAL=R5CT30XXXXX
```

所以 bundle 现在的角色是**声明**而不是**开关**：它是"这个组合包里到底有什么"的
单一事实来源——用来核对 profile 有没有漏配、用来给人看、将来给 `platform/plugins` 消费。

## 那为什么现在就要建

因为 `profiles/` 里的每一份方案都能对应到这里的某一包。两处说法不一致时，
`tests/architecture/test_repo_layout.py` 会红：它检查 bundle 里写的世界名是不是真的存在、
凭据键是不是真的被 `Settings` 读到。没有这层检查，五份 YAML 会在两个月内变成五种说法。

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
| `worlds[]` | 世界名 + 开关用的环境变量 + 默认值 + 必填/可选凭据键 |
| `tools[]` | 需要的工具组（组名与架构图里的工具清单一致） |
| `requires_env` | 不填就跑不起来的键（**不是**可选优化项） |
