# ESP32 免费硬件模拟器兼容性审查

日期：2026-12-04 ｜ 性质：**只读审查**，未修改任何代码、未安装任何软件、未开放任何端口

---

## 0. 一句话结论

**能力上 YES，实跑上 NO。**

Espressif 官方 `esp-emu` 提供了一条**免费、纯本机、无公网隧道**的路径：浏览器版 +
`esp-emu-relay`（Apache-2.0，有 Windows 版），官方文档明确写着虚拟固件可以通过网关地址
`192.168.4.1:1883` 访问宿主机的 `127.0.0.1:1883`。这正是我们要的 Mosquitto 连接。

但**本轮按约束没有安装、没有运行**，所以不能宣称"当前 Agent 已经能通过它控制虚拟设备"。
而且当前编译产物（经典 ESP32 / Xtensa LX6）**不能直接用**：`esp-emu` 对经典 ESP32 的
LEDC(PWM) 标记为"芯片上支持、模拟器尚未实现（⏳）"，我们的 `ledcAttach()` 调光会失效。
需要先按 C3 或 S3 目标重新编译（只改构建配置，`main.cpp` 与 MQTT 契约不动）。

Velxio 免费版**不具备**这条能力：能上互联网，但"Local network gateway: the board reaches
your LAN and localhost"在付费档（No AI 及以上）里。

---

## 1. 两个项目的基本情况

### 1.1 Espressif esp-emu（`github.com/espressif/esp-emulator`）

| 项 | 事实 |
|---|---|
| 定位 | Espressif 官方的 **芯片级**模拟器，"emulates the chip, not a software framework"；真实 ROM + bootloader + 应用镜像 |
| 许可 | Apache-2.0（LICENSE 原文确认），无付费墙 |
| 支持芯片 | ESP32、C3、C5、C6、H2、P4、S3、S31，都带真实 ROM |
| 支持框架 | ESP-IDF、Arduino、Rust `esp-hal` 等，"runs unchanged, as long as the peripherals it uses are emulated" |
| 形态 | ① 原生 CLI（`esp-emu` 单文件二进制）② 浏览器 WASM 版 ③ 浏览器联网中继 `esp-emu-relay` |
| 活跃度 | 仓库近期（2026-11）仍在提交，有 releases 与 CI |
| 网络 | 内置 WiFi 软 AP（WPA2/WPA3/Enterprise）+ DHCP；`--net user` 用户态 NAT，或 Linux TAP / macOS vmnet；浏览器走 relay |

### 1.2 Velxio ESP32 Simulator（`velxio.dev/esp32-simulator/`）

| 项 | 事实 |
|---|---|
| 定位 | 浏览器电路 + 固件模拟器：QEMU 指令级执行 Xtensa/RISC-V，网页画电路，48+ 元件，ngspice 做模拟电路 |
| 许可/价格 | 模拟器免费、无注册；源码开源（GitHub 2.6k+ stars），但有 Free / No AI($3/月) / Maker / Pro 分层 |
| 支持芯片 | ESP32 DevKit V1/C V4（Xtensa LX6）、S3、C3、C6、CAM 等 |
| 固件来源 | 在网页里写 Arduino C++ / ESP-IDF，用 `arduino-cli` 编译（Free 含 100MB 库空间）；不是"上传任意已编译镜像"为主 |
| 网络 | Free 档原文：**"WiFi with internet access: four built-in networks for ESP32 and Pico W sketches"** |
| 关键限制 | 付费档（No AI 及以上）才含 **"Local network gateway: the board reaches your LAN and localhost"** 与 "Private IoT gateway" |

**判断**：Velxio 在"免费 + 本机 broker"这条上直接不满足，`$3/月` 的最低价档才行。
它与 Wokwi 是同类问题，只是价格更低；按"不购买"约束排除。

---

## 2. 当前固件兼容性对比

审查对象：`iot/wokwi/esp32_light/src/main.cpp` + 编译产物 `firmware.bin`（976KB，
espressif32 9.0.0 / Arduino core 4.0.0，目标 `esp32dev` = 经典 ESP32 Xtensa LX6）。

| 能力 | 固件怎么用 | esp-emu（经典 ESP32） | esp-emu（C3 / S3） | Velxio |
|---|---|---|---|---|
| Arduino Core 4.0.0 | `WiFi.h` / `PubSubClient.h` / `ledcAttach` | 支持 Arduino 框架，但见 LEDC 一行 | 支持 | 网页 `arduino-cli` 编译，Core 版本受其环境控制，**无法保证 4.0.0** |
| Wi-Fi STA | `WiFi.begin("Wokwi-GUEST","",6)` | ✅ 模拟软 AP，SSID/密码可用页面或 `--wifi-ssid` 设定，无需改代码 | ✅ | ✅（但免费档只能上互联网） |
| PubSubClient MQTT | `setServer` / `subscribe` / `publish` | ✅ 普通 TCP 流量，经 NAT/relay 转发；**publish 仍是 QoS 0**（库限制，与模拟器无关） | ✅ | 理论可用，**但连不到本机 broker** |
| GPIO | LED 接 GPIO2 | ✅ | ✅ | ✅ |
| LED PWM / `ledcAttach` | `ledcAttach(2, 5000, 8)` + `ledcWrite` | ❌ **⏳ 未实现**：支持矩阵中经典 ESP32 的 LEDC 是 `⏳`，官方说明 "LEDC, RMT, PCNT, I2S, MCPWM and the ADC are not emulated yet" | ✅ "LEDC (PWM) … works on C3…S3"；`SG90` 虚拟部件可直接读 LEDC 输出 | ✅（示例含 ESP32Servo PWM） |
| 串口输出 | `Serial.printf` | ✅ UART0 即控制台 | ✅ | ✅ Serial Monitor |
| 固件镜像格式 | PlatformIO 只产出 application-only `firmware.bin` | ❌ **不够**：需要 merged flash image（bootloader + partition table + app） | 同左 | 走网页编译，不需要我们这个镜像 |
| **当前二进制能否直接跑** | — | **不能**（LEDC 缺失） | **不能**（Xtensa 二进制不能跑在 RISC-V C3；S3 是 Xtensa LX7，也不兼容 LX6） | **不能** |

**结论**：`main.cpp` 的**协议逻辑可以原样复用**，但必须：
1. 换 target 重新编译（推荐 `esp32-c3-devkitm-1` 或 `esp32-s3-devkitc-1`）；
2. 用 merged image 而非 application-only；
3. broker 地址用编译期宏改成 `192.168.4.1`（见第 3 节），WiFi SSID 在模拟器页面里填 `Wokwi-GUEST`。

这些都属于**设备侧构建配置**，不涉及 `Agent Core` / `HomeStore` / `MqttHomeStore` / Topic 契约。

---

## 3. 本机 MQTT 网络能力对比（最关键）

### 3.1 esp-emu 原生 CLI：`--net user`

官方文档原文要点：

- `--net user` 是 QEMU 风格用户态 NAT，"no TAP device, no sudo, no dnsmasq"，Linux/macOS/Unix 可用；
- 虚拟机取得 `192.168.4.2`，网关 `192.168.4.1`；**"Traffic to the gateway IP is redirected to 127.0.0.1 on the host"**；
- 因此固件连 `192.168.4.1:1883` 就是连宿主机的 `127.0.0.1:1883`；
- 限制：host → guest 不能直接按 IP 访问（`ping 192.168.4.2` 不通），需要 `hostfwd`；
  我们是 guest → host 方向，**正好是它支持的方向**。

⚠️ 但**原生 CLI 没有 Windows 版**（release 只有 Linux x86_64/arm64、macOS Apple Silicon）。
本机 WSL 又被安全策略禁用，Docker 未安装 → Windows 上走浏览器 + relay 路线。

### 3.2 esp-emu 浏览器版 + `esp-emu-relay`（推荐）

官方文档原文要点：

- relay 有 **Windows x86_64** 安装包：`irm https://raw.githubusercontent.com/espressif/esp-emulator/main/install-relay.ps1 | iex`，
  默认监听 `127.0.0.1:8787`；
- 默认拒绝连接私有/回环地址；要访问本机 broker 必须显式开：
  ```sh
  esp-emu-relay --allow-private --allow-origin http://localhost:8080
  ```
- 原文：**"The firmware reaches this computer's loopback address through its gateway address,
  `192.168.4.1`: `mqtt://192.168.4.1:1883` goes to port 1883 of `127.0.0.1` on the computer
  that runs the relay."**
- 页面可以本地托管（`python serve.py 8080`），所以 `--allow-origin http://localhost:8080`
  可以把中继只开放给本地页面；
- 固件发往 `192.168.4.1:1883` 的 MQTT 由 relay 转成宿主机 `127.0.0.1:1883` 的 TCP 连接。

**这条路径：免费、开源、纯本机、无公网、无隧道、Windows 可用。**

### 3.3 Velxio

- Free：只有"four built-in networks"的**互联网**访问；
- 本机/局域网：`Local network gateway: the board reaches your LAN and localhost` 出现在
  **No AI / Maker / Pro 付费档**；
- 因此免费版**无法**连本机 Mosquitto。要连就得付费或把 broker 放公网——后者被明确禁止。

### 3.4 对比表

| 方案 | guest→宿主 127.0.0.1:1883 | 需付费 | 需公网/隧道 | Windows 可用 |
|---|---|---|---|---|
| Wokwi Private Gateway | 可以（`host.wokwi.internal`） | **是** | 否 | 是 |
| Velxio Free | **不可以** | 否 | 要连本机只能付费 | 是 |
| Velxio 付费档 | 可以 | 是（$3/月起） | 否 | 是 |
| **esp-emu 浏览器 + relay** | **可以（`192.168.4.1:1883`）** | **否（Apache-2.0）** | **否** | **是（relay 有 Windows 版）** |
| esp-emu 原生 CLI | 可以 | 否 | 否 | **否**（需 WSL/VM） |

---

## 4. GPIO / PWM / 传感器模拟能力

| 能力 | esp-emu | Velxio |
|---|---|---|
| 虚拟 LED（普通 GPIO 高低） | 浏览器 GPIO 面板：输出脚画成橙色、拉高时填充；可点击输入脚拉高/拉低 | 48+ 元件，含 LED |
| PWM 亮度**可观测** | 没有独立"LED"部件，但有 **`SG90` 舵机部件**（"a part that reads a pin as PWM, such as a servo… from LEDC or MCPWM"）；CLI 用 `part servo state` 读角度，浏览器 servo-demo 直接画舵机。可据此间接验证占空比 | 有 PWM/舵机示例（ESP32Servo） |
| 按钮输入 | `pushbutton` 部件 + board.json，CLI `part button input press`，浏览器按钮页 | 有 |
| 温度传感器 | `SHT31`(I2C)、`TMP123`(SPI)、`DHT22`(单总线)、`NTC thermistor`(ADC) | DHT22 示例等 |
| 传感器状态经 MQTT 上报 | 需要**我们自己的固件**读部件再通过 PubSubClient 发；模拟器只提供部件，不提供"自动上报" | 同样要自己写固件 |
| 虚拟部件局限 | 部件是 `.wasm` 沙箱，不能访问网络/文件；名字写错不会报错（静默不接线）；经典 ESP32 的 ADC/LEDC/RMT 未实现，所以这些部件要配 C3/S3 | 细节未逐项核实 |

**注意**：能模拟 GPIO ≠ 能跑 WiFi/MQTT。上表的网络结论来自两份文档对 NAT/relay 的**独立描述**，
不是从 GPIO 能力推断的。

---

## 5. 安装与运行成本

| 项 | esp-emu（推荐路线：浏览器 + relay） | Velxio |
|---|---|---|
| Windows | ✅ relay 有 Windows 二进制；浏览器 Chrome/Firefox/Edge | ✅ 纯网页 |
| Linux | ✅（relay 与原生 CLI 都支持） | ✅ 网页 |
| 需要 VS Code | **不需要**（本地静态页 + 浏览器即可） | 不需要 |
| 需要额外编译工具链 | 需要重建 C3/S3 固件：PlatformIO 已装（`.iot/`），riscv32 工具链上次已下载；S3 需再下 Xtensa 工具链 | 网页内 `arduino-cli`，但 Free 无法连本机 broker |
| 需要 Docker | 不需要 | 不需要 |
| 付费 | **否**（Apache-2.0） | 本机 broker 需付费档 |
| 体积 | relay 单文件（小）；WASM 包约几十 MB；已有的 PlatformIO 缓存约 12G（之前为编译下载，非新增） | 网页，0 安装 |
| 本地性 | WASM 在浏览器内跑，固件不上传；relay 只在本机 `127.0.0.1:8787` | 编译/运行走网站服务 |

---

## 6. 已知限制与风险

1. **当前二进制跑不了**：经典 ESP32 的 LEDC 在 esp-emu 中是 ⏳；必须换 C3/S3 重建。
   这是"编译通过 ≠ 能运行"的实证案例——我们已经编译成功了，但目标芯片不支持所需外设。
2. **镜像格式**：PlatformIO 默认只产 application-only；必须 merge bootloader + partition table + app。
3. **broker 地址必须改**：固件默认 `host.wokwi.internal`（Wokwi 专用），esp-emu 要 `192.168.4.1`。
   用编译期宏覆盖，不动 `main.cpp`、不动 Topic 契约。
4. **relay 的安全边界**：`--allow-private` 会让被 `--allow-origin` 放行的网页访问本机与局域网所有服务。
   必须同时：① `--allow-origin http://localhost:8080`（只放行本地页面）② relay 默认绑 `127.0.0.1`
   ③ 不要 `--bind 0.0.0.0`。用完关掉 relay。
5. **没有真正的"LED"部件**：PWM 要靠 SG90 部件读占空比，或看浏览器 GPIO 面板 + MQTT state 中的
   `brightness` 字段。若要"肉眼看到灯亮"，仍建议真机。
6. **QoS 0**：PubSubClient 的限制，与模拟器无关；本机链路可接受。
7. **本轮未实测**：以上全部来自官方文档与代码审查。按约束没有安装 relay、没有启动模拟器、
   没有跑端到端。**不得据此宣称已经可用。**
8. **浏览器版时间步进行为**：文档说浏览器构建按宿主时钟 pacing，`vTaskDelay` 走真实时间；
   重连等待可能比真机慢，但不影响正确性验证。

---

## 7. 推荐方案及理由

**推荐：Espressif esp-emu 浏览器版 + `esp-emu-relay`，固件改到 ESP32-C3 目标重建。**

理由按优先级：

1. **只有它明确、免费地支持 guest → 宿主 loopback**：`192.168.4.1:1883` → `127.0.0.1:1883`
   是文档原文，不是推断；这是本项目最关键的一条。
2. **无付费、无公网、无隧道**，符合全部已定约束。
3. **Apache-2.0 + Windows relay + 本地页面托管**，不引入账号与云依赖。
4. **C3 的 LEDC ✅**，我们能真正验证 PWM 调光，而不是只验开关。
5. 部件体系（按钮 / SHT31 / DHT22 / SG90）正好覆盖后续 Step 7 的扩展项。

Velxio 免费档直接排除；真机（约 ¥30）是并列推荐的**下一步**，但在硬件到货前 esp-emu 是唯一
免费可跑 C++ 固件 + 本机 MQTT 的路。

---

## 8. 推荐方案的完整安装步骤（本轮未执行，供确认后实施）

> 以下命令来自官方文档；此处只列出计划，未在本机运行。

### 8.1 启动本地 broker（已有）

确认 `127.0.0.1:1883` 在监听；**不要**改成 `0.0.0.0`，不要端口映射。

### 8.2 安装并启动 relay（Windows）

PowerShell：

```powershell
irm https://raw.githubusercontent.com/espressif/esp-emulator/main/install-relay.ps1 | iex
esp-emu-relay --allow-private --allow-origin http://localhost:8080
```

应看到 `Listening on 127.0.0.1:8787`。`--allow-private` 与 `--allow-origin` 必须同时给，
且 relay 保持默认 loopback 绑定。

### 8.3 本地托管 WASM 页面

从 `github.com/espressif/esp-emulator/releases/latest` 下载 `esp-emu-*-wasm.tar.gz`：

```bash
tar xzf esp-emu-*-wasm.tar.gz
cd esp-emu-*-wasm/www
python serve.py 8080
```

浏览器打开 `http://localhost:8080`。

### 8.4 重建 C3 固件（只改构建配置）

在 `platformio.ini` 增加 C3 环境（保留原 esp32dev 环境不动）：

```ini
[env:esp32c3]
platform = espressif32
board = esp32-c3-devkitm-1
framework = arduino
lib_deps = knolleary/PubSubClient@^2.8
build_flags = -DMQTT_HOST=\"192.168.4.1\"
```

编译并合并镜像（application-only 不够）：

```bash
.iot/venv/Scripts/pio run -d iot/wokwi/esp32_light -e esp32c3
.iot/venv/Scripts/pio pkg exec -p tool-esptoolpy -- esptool.py --chip esp32c3 merge_bin ^
  -o .pio/build/esp32c3/merged.bin ^
  0x0 .pio/build/esp32c3/bootloader.bin ^
  0x8000 .pio/build/esp32c3/partitions.bin ^
  0x10000 .pio/build/esp32c3/firmware.bin
```

（`cmd` 续行符是 `^`，PowerShell 用反引号；此处只是计划命令。）

### 8.5 浏览器里跑

1. 选芯片 `esp32c3`；
2. WiFi SSID 填 `Wokwi-GUEST`，密码留空（固件里写死的就是这个 SSID，**无需改代码**）；
3. Network 面板保持 `ws://127.0.0.1:8787` → **Connect**；
4. 把 `merged.bin` 拖进 Firmware → **Run**；
5. 串口应出现 `mqtt ok 192.168.4.1:1883`，relay 面板显示一条到 `127.0.0.1:1883` 的 TCP 流。

### 8.6 启动 Agent

```bash
set UA_HOME_WORLD=mqtt
set UA_HOME_TOPIC_PREFIX=home
# 然后再启动 API / CLI
```

---

## 9. 最小验证实验设计（分三层，禁止互相替代）

### 实验 A：能启动（静态/运行时）

| 判据 | 通过标准 |
|---|---|
| 固件在 C3 上启动 | 串口出现 `[esp32-light] wifi ok` |
| WiFi 拿到地址 | 固件日志/串口显示 `192.168.4.2` |
| MQTT 连上 | 串口出现 `mqtt ok 192.168.4.1:1883`；relay 面板有对应 flow |
| 首帧 retained | `mosquitto_sub -h 127.0.0.1 -t 'home/light/living_room_main/state' -v` 立刻收到一条完整 Entity |

**只做 A 不能算通过**——它只证明"能跑起来"。

### 实验 B：协议闭环（不经 Agent）

```bash
mosquitto_sub -h 127.0.0.1 -t 'home/light/living_room_main/state' -v &
mosquitto_pub -h 127.0.0.1 -t home/light/living_room_main/set -m '{"power":"on"}'
mosquitto_pub -h 127.0.0.1 -t home/light/living_room_main/set -m '{"brightness":50}'
```

判据：每条命令后**各收到一帧 state**；第二帧 `state.power == "on"`、
`state.brightness == 50`，且五字段齐全。这验证了 seq 反馈机制与设备侧亮度规则。

### 实验 C：Agent 端到端（最终验收）

复用 `tests/test_esp32_light.py` 的断言与既有 e2e 脚本，只把设备从 Python 进程换成浏览器里的 C3 固件：

```text
用户："把客厅灯打开，亮度调到 50%"
  → home_observe 看到 light.living_room_main
  → home_light_turn_on       → succeeded, observed={power:on, brightness:100}
  → home_light_set_brightness(50) → succeeded, observed={power:on, brightness:50}
  → 模型复述最终状态
```

判据：`ActionResult.status` 两次都是 `succeeded`，`observed` 与 MQTT state 帧一致，
且 **Agent 侧无任何文件改动**（`git diff src/universal_agent/runtime src/universal_agent/worlds/home/caps.py`
为空）。

### 实验 D（可选，负向）

关掉 relay 后再发命令 → 应得 `TIMEOUT` 而不是 `MISMATCH`；恢复后重跑实验 C 应成功。
这一步证明"设备没回话"与"回话但没动"仍能区分。

---

## 10. 最终结论（明确回答）

**问：能否免费、本地、无公网隧道地运行 ESP32 C++ 固件，并让虚拟设备连接本机 Mosquitto，
最终由当前 Universal Agent 控制？**

**答：路径存在且文档证据充分（YES），但本轮未实测，所以"当前已经能做到"的答案是 NO。**

- ✅ **不花钱**：esp-emu + relay 是 Apache-2.0，Velxio 免费版做不到本机 broker。
- ✅ **纯本机**：WASM 在浏览器内、relay 绑 `127.0.0.1:8787`、broker 保持 `127.0.0.1:1883`。
- ✅ **无公网隧道**：靠网关地址 `192.168.4.1:1883` 映射到宿主 loopback，不需要 ngrok。
- ✅ **跑的是 C++ 固件**：官方支持 Arduino 框架镜像，不是脚本模拟。
- ❌ **当前二进制不行**：经典 ESP32 的 LEDC 未模拟，且镜像未 merge；必须按 C3/S3 重建。
- ❌ **尚未实际验证**：按审查约束没有安装 relay、没有跑浏览器模拟器、没有做实验 A–D。
  因此不能把"文档说支持"写成"已跑通"。

**缺少的能力不是架构能力，而是一次真实的端到端执行**：
C3 重建 + merged image + relay 三件套就位后，跑完实验 A→B→C，
才能把本报告的"NO"改成"YES"。在那之前，Python 等价设备仍是唯一经过真实验证的设备实现。
