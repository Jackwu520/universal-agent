# 微信 · workflows

> 本文件由 `knowledge.json` 渲染生成，**请勿手工编辑**。
> 全部流程为**待验证**（status 均为 `unknown`），不得被上层当作可执行指令直接下发。

## `wechat.send_message_to_contact`

- **目标**：给指定联系人发送一条文本消息
- **status**：`unknown`
- **坐标系**：`2560x1600 (landscape, mRotation=1)`
- **当前阻断原因**：任务书第十节禁止执行登录/发送消息，且发送不可撤回，本阶段无法执行

**前置条件**

- [ ] 微信已安装且可启动
- [ ] 已登录且目标联系人在通讯录中
- [ ] 用户明确授权发送（外发操作）
- [ ] 设备 mWakefulness=Awake（C1）

**步骤**

| # | action | 目标/说明 |
|---:|---|---|
| 1 | `launch_app` | com.tencent.mm/.ui.LauncherUI |
| 2 | `capture_state` | 先判 mWakefulness，避免 19838B 黑图（C1） |
| 3 | `open_search` | 微信首页右上角搜索；具体坐标未实测 |
| 4 | `input_contact_name` | input text 在设备侧仍为 unknown |
| 5 | `open_conversation` | 点第一条匹配结果进入单聊 |
| 6 | `input_message` | 定位输入框并输入文本 |
| 7 | `tap_send` | 发送后必须用截图确认消息气泡出现 |
| 8 | `verify_result` | 判定依据是消息出现在会话列表，不是 exit=0（C2） |

**成功条件**

- 会话中出现刚输入的文本气泡
- 会话列表最后一条预览包含该文本

**失败模式**

- 未登录或登录失效
- 联系人重名导致选错人
- 输入框被键盘遮挡
- 发送按钮坐标漂移
- 账号被风控拦截
- 网络错误

**验证证据**：无

---

## `wechat.search_contact`

- **目标**：在不发送任何消息的前提下，定位到某联系人的会话入口
- **status**：`unknown`
- **坐标系**：`2560x1600 (landscape, mRotation=1)`
- **当前阻断原因**：任务书第十节禁止启动或点击真实应用，本阶段无法执行
- **备注**：该流程不产生外发副作用，是未来验证 send_message 之前应该先跑通的前置流程。

**前置条件**

- [ ] 微信已安装且可启动
- [ ] 已登录
- [ ] 设备 mWakefulness=Awake（C1）

**步骤**

| # | action | 目标/说明 |
|---:|---|---|
| 1 | `launch_app` | com.tencent.mm/.ui.LauncherUI |
| 2 | `capture_state` |  |
| 3 | `open_search` |  |
| 4 | `input_contact_name` |  |
| 5 | `verify_result` | 结果列表首项文本与目标联系人一致，才算定位成功 |

**成功条件**

- 搜索结果首项显示目标联系人名称

**失败模式**

- 搜索入口不可识别
- 同名联系人
- 搜索结果被公众号/小程序结果插入

**验证证据**：无

---

