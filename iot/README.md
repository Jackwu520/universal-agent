# IoT 设备侧工件

这个目录放的是**设备**，不是 Agent。三种设备说同一套 MQTT 语言，Agent 侧
（`caps.py` / `MqttHomeStore` / `Entity` / `ActionResult`）完全不知道对面是谁。

| 实现 | 位置 | 运行时 | 用途 |
|---|---|---|---|
| Virtual Home（多设备） | `scripts/virtual_home.py` | Python 进程 | 4 个实体：两盏灯 / 门锁 / 温度计，支持 `stuck`/`silent` 故障注入 |
| **ESP32 灯（Python 等价）** | `iot/python/esp32_light.py` | Python 进程 | 与固件逐字同契约，用于在拿到真机前跑通链路 |
| **ESP32 灯（Wokwi）** | `iot/wokwi/esp32_light/` | Wokwi 模拟器 | 真·虚拟 ESP32：GPIO2 → 220Ω → LED，PWM 调光（**暂封存**，见下） |

## 契约（三者共用，改这里之前先改代码里的常量）

```text
订阅   {prefix}/light/living_room_main/set
发布   {prefix}/light/living_room_main/state    完整 Entity，retained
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

## 编译固件（不需要 Wokwi，也不需要网关）

```bash
python -m venv .iot/venv
.iot/venv/Scripts/python.exe -m pip install platformio
.iot/venv/Scripts/pio run -d iot/wokwi/esp32_light
```

产物：`iot/wokwi/esp32_light/.pio/build/esp32dev/firmware.bin` 与 `firmware.elf`，
`wokwi.toml` 指向的就是这两个文件。首次运行会下载 espressif32 平台与工具链（约 1GB），
之后是增量编译。

编译**只证明代码能过编译器**，不证明 PWM 真的输出、MQTT 真的连上——那需要模拟器或真机。

## Wokwi 模拟器：当前不可用（已封存）

Wokwi 的模拟 ESP32 没有真实网络出口。要连**本机** broker 只有一条路：
Private IoT Gateway（`wokwigw`，并在 `wokwi.toml` 里加 `[net] gateway = "ws://localhost:9011"`），
而官方文档明确写着 **"The Private Gateway is only available for paying users"**。

当前决策（2026-12-04，D-040）：

- 不购买 Wokwi 付费网关；
- 不用公网 MQTT 隧道（ngrok / cloudflared / VPS）替代——1883 暴露公网、mosquitto 默认
  无认证，等于把"开你家灯"的接口挂到互联网上；
- 保留 `wokwi.toml` / `diagram.json`（已修：电阻属性用 `value`、补串口线），
  将来有付费账号或改真机时直接可用，不需要再改代码；
- 固件编译已跑通（见下表），"能不能编译"这个风险已经消掉。

## 真机路径（推荐下一步）

比模拟器更真实，且只需一块开发板（约 ¥30）：

1. **接线**：GPIO2 → 220Ω → LED 正极，LED 负极 → GND（与 `diagram.json` 一致）
2. **broker 监听局域网**：mosquitto 默认只听 `127.0.0.1`，另加一份配置：
   ```conf
   listener 1883 0.0.0.0
   allow_anonymous false
   password_file E:\Mosquitto\passwd
   ```
   `mosquitto_passwd -c passwd ua` 建账号后重启服务。
   **只在可信局域网内这样做**，不要在路由器上做 1883 端口映射。
3. **烧固件**（broker 地址走编译期宏，逻辑代码不动）：
   ```bash
   .iot/venv/Scripts/pio run -d iot/wokwi/esp32_light -t upload --build-flag=-DMQTT_HOST=\"192.168.1.10\"
   ```
   不想每次传 flag，就改 `platformio.ini` 的 `build_flags`。
4. **验证顺序**：串口看到 `mqtt ok` → `mosquitto_sub` 看到 retained 首帧 → 再启动 Agent。

真机的价值不在"更快"，在于**时序真实**：真实 WiFi 重连、真实丢包、真实掉电重启，
比模拟器更容易暴露 `seq`/`timeout` 判定上的问题。

## 验证状态（诚实记录）

| 项 | 状态 |
|---|---|
| 固件静态审查（契约、JSON 拼装、缓冲区、重连逻辑） | 已做 |
| `diagram.json` / `wokwi.toml` / `platformio.ini` 可解析 | 已做 |
| 固件编译（`pio run`） | **已做**：espressif32 9.0.0 / Arduino core 4.0.0 → `firmware.bin` 976KB，RAM 15.3%、Flash 73.8%（日志 `.ua/pio_build.log`） |
| Wokwi 模拟器实跑（LED 亮灭） | **未做且暂不做**——私有网关需付费 |
| 真机实跑 | **未做**——等硬件 |
| Python 等价设备端到端（真实模型 + 真实 broker） | 已做 |

所以「Wokwi 已跑通」这句话现在不成立，也不打算在付费前成立。已成立的是：
固件能编译、契约与 Python 等价设备逐字一致、Agent 侧闭环跑通。
真机到货后按上面"真机路径"走一遍，才能把最后一行改成"已做"。

## 温湿度传感器（SHT31）

C3 固件还挂了一个 SHT31 虚拟部件：I2C 0x44，SCL=GPIO6 / SDA=GPIO5，地址与接线由
`esp-emu` 的部件配置给出。读数来自部件（不是固件随机数），5 秒周期上报到
`home/sensor/living_room_environment/state`。通过自定义页面
`.ua/sensor_net_demo.html`（基于官方 `sensor-demo.html`，加了 relay 与 WiFi 配置）
上的 Warmer / Wetter 按钮改变虚拟环境，Agent 下一次 `home_observe` 就能读到新值。

## 已知的 QoS 差异

`PubSubClient.publish()` 只支持 **QoS 0**（没有 qos 入参），而 Python 等价设备发的是 QoS 1。
`MqttHomeStore` 以 QoS 1 订阅，实际投递取 `min(发布, 订阅)`，所以固件这条链路是 QoS 0。
本机/局域网基本不丢包，不影响验证；要严格 QoS 1 得换 MQTT 库（属依赖变更，未做）。
