# workflow_library

跨应用流程的编排约定与登记。

## 当前状态

**已登记的单应用流程：6 条，全部 `unknown`，0 条 verified。**

| workflow_id | 应用 | 目标 | status | 阻断原因 |
|---|---|---|---|---|
| `taobao.search_product` | 淘宝 | 搜索关键词商品 | `unknown` | 禁止启动/点击真实应用 |
| `taobao.open_cart` | 淘宝 | 进入购物车 | `unknown` | 同上 |
| `wechat.search_contact` | 微信 | 定位联系人会话入口（不发送） | `unknown` | 同上 |
| `wechat.send_message_to_contact` | 微信 | 给联系人发消息 | `unknown` | 禁止 + 外发不可撤回 |
| `browser.open_url` | 浏览器 | 打开指定 URL | `unknown` | 禁止启动/点击真实应用 |
| `browser.web_search` | 浏览器 | 网页搜索 | `unknown` | 同上 |

**跨应用流程：0 条。** 任务书示例的「淘宝搜商品 → 微信发链接」需要跨应用编排，当前两侧都只有 `discovered`，中间链路完全未验证，不具备登记条件。

## 单条流程的组成（强制字段，由 `schemas/workflow.schema.json` 校验）

```jsonc
{
  "workflow_id": "app.action",          // 必须 app. 前缀，与 app_id 一致
  "app_id": "taobao",
  "goal": "……",
  "status": "unknown",                  // 六态之一
  "preconditions": ["……"],              // 至少 1 条
  "steps": [                            // 至少 2 步
    {"step": 1, "action": "launch_app", "target": "……", "note": "……"}
  ],
  "success_criteria": ["……"],           // 至少 1 条
  "failure_modes": ["……"],              // 至少 1 条
  "evidence": [],                       // 未验证必须为空数组
  "verified_at": null,                  // 未验证必须为 null
  "coordinate_space": "2560x1600"       // 必须显式声明
}
```

### 为什么 `coordinate_space` 是必填

因为这台设备的 `wm size` 是 `1600x2560`，而实际坐标系是 `2560x1600`（陷阱 C3）。如果流程里不写清楚用的是哪个空间，实现者极可能拿错基准，横向偏移 960px。

### 为什么 `steps` 不写死坐标

坐标属于**运行时观测结果**，不属于知识。写死坐标的流程在下次界面变化时必然失效，而且失效时很难判断是"界面变了"还是"坐标错了"。当前流程只写 `locate_xxx` 这类意图，把坐标留给执行时的 UI 树。

## 编写流程的硬规则

1. **成功判据必须可观测**：写"结果页出现与关键词相关的商品列表"，不写"命令返回 0"（陷阱 C2）。
2. **第一步之后必须有 `capture_state`**：先判 `mWakefulness`，否则可能拿到 19838 字节黑图（陷阱 C1）。
3. **破坏性步骤必须单独标注**：登录、发送、支付、下单、发朋友圈一律在 `blocked_by` 写明"禁止"而非"待验证"。
4. **流程状态与证据同步**：`status=verified` 时 `evidence` 必须非空、`verified_at` 必须非 null、`device_id` 必须填。三者缺一，`validate.py` 会 FAIL。

## 跨应用编排的预留约定（尚未实现）

未来登记跨应用流程时，`workflow_id` 使用 `cross.<场景>` 前缀，并在 steps 中用 `app_id` 标注每一步归属于哪个应用：

```jsonc
{"step": 1, "app_id": "taobao", "action": "search_product", "target": "机械键盘"}
{"step": 2, "app_id": "taobao", "action": "share_product",  "target": "com.tencent.mm"}
{"step": 3, "app_id": "wechat", "action": "select_contact",  "target": "……"}
{"step": 4, "app_id": "wechat", "action": "send_message",    "target": "……"}
```

**这类流程在当前阶段一律不允许登记为可执行**：它同时涉及两个未验证应用，且第 4 步是不可撤回的外发操作。登记条件是"两侧各自单应用流程已 verified"。

## 未来的验证顺序建议（需批准）

1. `browser.open_url` —— 副作用最小，失败最容易识别（页面内容就是判据）。
2. `wechat.search_contact` —— 不发送，只定位，属于"读"操作。
3. `taobao.search_product` —— 只搜不点，不改变账号状态。
4. 以上三条都 verified 后，再考虑跨应用场景。

`taobao.open_cart`、`wechat.send_message_to_contact` 应排在最后：前者改变账号数据，后者影响他人。
