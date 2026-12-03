# Day 1 · MQTT 最小闭环

今天只做一件事：

```
Python Publisher  ──▶  Mosquitto Broker  ──▶  Python Subscriber
```

发送一条：`{"device_id": "living_room_sensor", "temperature": 26.3}`

跑通了再往下走。QoS / Retain / Last Will / Client ID 都留到跑通之后小步展开。

---

## 1. 安装什么

| 装什么 | 扮演什么角色 |
| --- | --- |
| **Mosquitto** | Broker（消息中转站），单独一个进程 |
| **paho-mqtt** | Python 的 MQTT 客户端库，`pip` 装 |

## 2. 为什么装 Broker

发布者不需要知道谁在订阅，订阅者也不需要知道谁在发布。两边只约定一个 **topic 名字**，Broker 负责转发。

这件事在 Agent 场景里很关键：设备掉线、重启、换 IP，Agent 不用改代码。后面做"事件驱动 Agent"时，正是靠这个解耦让设备主动喊 Agent 一声。

> 先记住这个直觉，具体好处跑完实验再回来想。

## 3. Windows 下怎么装

### Mosquitto（Broker）

1. 打开 https://mosquitto.org/download/
2. 下载 Windows 安装包（`.exe`，选 64 位）
3. 双击一路默认安装，默认落在 `C:\Program Files\mosquitto`
4. 安装器一般会把它加进 PATH；若没有，手动把 `C:\Program Files\mosquitto` 加入系统 PATH，**重开终端**生效

验证：`mosquitto -h` 能打印版本帮助即算装好。

> 如果你装了 Chocolatey，也可以 `choco install mosquitto`，效果一样。别两个都装。

### paho-mqtt（Python 客户端）

```bash
python -m pip install "paho-mqtt>=2.0"
```

验证：

```bash
python -c "import paho.mqtt; print(paho.mqtt.__version__)"
```

## 4. 安装后如何验证 Broker

开 **两个终端**（Git Bash 即可）：

终端 A —— 前台跑 Broker，日志直接可见：

```bash
mosquitto -v
```

终端 B —— 订阅：

```bash
mosquitto_sub -h localhost -t "home/living_room/sensor" -v
```

终端 C —— 用命令行工具先发一条（**这一步不用写 Python**，先确认 Broker 本身没问题）：

```bash
mosquitto_pub -h localhost -t "home/living_room/sensor" -m '{"device_id":"living_room_sensor","temperature":26.3}'
```

终端 B 打印出那行 JSON，说明 Broker 通了。

> 若你用的是 CMD 而不是 Git Bash：单引号要换成双引号，内部引号转义成 `\"`。

## 5. 第一个实验：自己写代码

两个文件已经建好，是空的骨架：

- `subscriber.py`
- `publisher.py`

参照下面的最小版本，自己敲进去。先别加功能，先跑通。

**subscriber.py（参考）**

```python
import json
import paho.mqtt.client as mqtt

def on_message(client, userdata, msg):
    data = json.loads(msg.payload)
    print(f"[{msg.topic}] {data}")

client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION1, client_id="day1_subscriber")
client.on_message = on_message
client.connect("localhost", 1883, 60)
client.subscribe("home/living_room/sensor")
client.loop_forever()
```

**publisher.py（参考）**

```python
import json
import paho.mqtt.client as mqtt

payload = {"device_id": "living_room_sensor", "temperature": 26.3}

client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION1, client_id="day1_publisher")
client.connect("localhost", 1883, 60)
client.publish("home/living_room/sensor", json.dumps(payload))
client.disconnect()
print("published:", payload)
```

运行顺序：

```bash
# 终端 1
python subscriber.py

# 终端 2（另开一个）
python publisher.py
```

## 6. 怎么判断成功

三个条件都满足才算过：

1. 订阅者终端打印出 `temperature: 26.3`
2. Broker 窗口（`mosquitto -v`）能看到 `CONNECT` / `SUBSCRIBE` / `PUBLISH` 日志
3. 你能在终端 B 用 `mosquitto_sub` 同时收到 Python 发来的消息（说明两个客户端互通，而不是自说自话）

失败时先做这一个检查：**Broker 那个窗口还开着吗？** Broker 一关，两边都会报连接错误。

---

## 思考题（跑通之后再想）

1. 为什么需要 Broker？发布者直接把消息发给订阅者不行吗？
2. 如果订阅者晚 5 秒上线，刚才那条 26.3℃ 还在吗？不在的话，IoT 里该怎么解决？
3. 如果设备执行成功了但 Agent 没收到反馈，你觉得应该让它怎么办？

第 2 题会引出 **Retain / Last Will**；第 3 题是后面"事件驱动 Agent"的核心问题。

## 参考文档（别通读）

工作区 `mqtt-master/` 是 MQTT 3.1.1 中文规范。跑通实验后只看这三节，看真实报文长什么样：

- `mqtt/mqtt/0301-CONNECT.md`
- `mqtt/mqtt/0303-PUBLISH.md`
- `mqtt/mqtt/0308-SUBSCRIBE.md`

不要从第一章开始读。
