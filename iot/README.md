# IoT 设备侧工件

这个目录放的是**设备**，不是 Agent。三种设备说同一套 MQTT 语言，Agent 侧
（`caps.py` / `MqttHomeStore` / `Entity` / `ActionResult`）完全不知道对面是谁。

| 实现 | 位置 | 运行时 | 用途 |
|---|---|---|---|
| Virtual Home（多设备） | `scripts/virtual_home.py` | Python 进程 | 4 个实体：两盏灯 / 门锁 / 温度计，支持 `stuck`/`silent` 故障注入 |
| **ESP32 灯（Python 等价）** | `iot/python/esp32_light.py` | Python 进程 | 与固件逐字同契约，用于在拿到模拟器前跑通链路 |
| **ESP32 灯（Wokwi）** | `iot/wokwi/esp32_light/` | Wokwi 模拟器 | 真·虚拟 ESP32：GPIO2 → 220Ω → LED，PWM 调光 |

## 契约（三者共用，改这里之前先改代码里的常量）

```text
订阅   {prefix}/light/living_room_main/set
发布   {prefix}/light/living_room_main/state    完整 Entity，retained，qos 1
```

`set` 只带意图，是**增量**：

```json
{"power": "on"}
{"power": "off"}
{"brightness": 50}
```

`state` 是**完整 Entity**（`MqttHomeStore` 用 `Entity.model_validate` 直接校验，
少一个字段整条消息会被丢弃，表现为"设备在线却一直超时"）：

```json
{
  "entity_id": "light.living_room_main",
  "type": "light",
  "name": "客厅灯（ESP32）",
  "metadata": { "room": "living_room", "source": "wokwi" },
  "state": { "power": "on", "brightness": 50 }
}
```

设备侧规则（属于固件，不属于传输层）：

- `brightness: 0` → `power: off`
- `brightness: N>0` → `power: on`
- 关灯状态下收到 `{"power":"on"}` → 亮度为 0 时补到 100

## 三条不能违反的细节

1. **收到命令后一定要发 state**，哪怕状态没变。`MqttHomeStore` 用"收到次数 seq"判断
   设备是否回话；沉默会被判 `TIMEOUT`，而这种情况本该是 `MISMATCH`（"命令到了但没动"）。
2. **`brightness>0` 必须同时把 `power` 置 `on`**。capability 的期望校验查两个维度，
   只改占空比会判 `mismatch`。
3. **连上后立刻发一帧 retained 状态**。否则 Agent 先启动时 `home_observe` 返回空世界，
   模型会直接说"你家里没有设备"。

## 跑 Python 等价设备

```bash
python iot/python/esp32_light.py                    # 127.0.0.1:1883, prefix=home
python iot/python/esp32_light.py --prefix esp32test  # 测试隔离
```

stdout 只有一行 `ready`（启动脚本靠它同步），日志走 stderr。

⚠️ 它和 `scripts/virtual_home.py` 都发布 `light.living_room_main`，**不要在同一 prefix 下
同时运行**——两个设备抢一个实体，观察结果取决于谁后发。

## 跑 Wokwi

```bash
pip install platformio            # 只用来编译，不进项目依赖
pio run -d iot/wokwi/esp32_light  # 产出 .pio/build/esp32dev/firmware.{bin,elf}
```

然后在 VS Code 里装 Wokwi 扩展，对 `diagram.json` 执行 "Wokwi: Start Simulator"。

网络：Wokwi 的模拟 ESP32 **没有真实网络出口**，必须启动 Wokwi IoT Gateway
（`wokwigw`）把虚拟网络桥到主机；固件里的 broker 写成 `host.wokwi.internal`。
不需要改 mosquitto 的监听地址（保持 `127.0.0.1`），也不要把它暴露到公网。

## 验证状态（诚实记录）

| 项 | 状态 |
|---|---|
| 固件静态审查（契约、JSON 拼装、缓冲区大小、重连逻辑） | 已做 |
| `diagram.json` / `wokwi.toml` 可解析 | 已做 |
| 固件编译（`pio run`） | **未做**——本机无 ESP32 工具链 |
| Wokwi 模拟器实跑（LED 亮灭） | **未做**——本机无 Wokwi 扩展与网关 |
| Python 等价设备的端到端闭环 | 已做（见 CHANGELOG） |

所以「Wokwi 已跑通」这句话现在不成立。等工具链与网关就位、`pio run` 通过、
模拟器里看到 LED 随 `set_brightness` 变化之后，再把上面两行改成"已做"。
