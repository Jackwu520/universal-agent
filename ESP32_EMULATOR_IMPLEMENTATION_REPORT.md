# ESP32 免费模拟器实施报告

日期：2026-12-04 ｜ 依据：`ESP32_SIMULATOR_COMPATIBILITY_AUDIT.md` 第 8、9 节

**最终结论：A / B / C / D 全部实际跑通。** Universal Agent 通过本机 Mosquitto，
真实控制了一个在浏览器里运行的 ESP32-C3 固件；Agent 侧、HomeStore、MQTT 契约一行未改。

---

## 0. 结果总览

| 实验 | 内容 | 状态 | 关键证据 |
|---|---|---|---|
| A | C3 固件启动 + WiFi + MQTT 连上 | **已实际运行通过** | 串口 `wifi ok, ip=192.168.4.2` / `mqtt ok 192.168.4.1:1883`；relay 显示 1 条连接 |
| B | 不经 Agent 的 MQTT 协议闭环 | **已实际运行通过** | 三条 `set` 各得到一帧完整 Entity；`brightness 50` 与 `power off` 状态正确 |
| C | Agent 端到端（自然语言） | **已实际运行通过** | 两次 `ActionResult=succeeded`，`observed.brightness=50`，模型答"亮度为 50%" |
| D | 负向 + 安全 + 关闭 | **已实际运行通过** | 暂停模拟器 → `TIMEOUT`；未监听端口 → `UNREACHABLE`；8787/8080 关闭后无监听 |

**未验证项**（不冒充通过）：PWM 波形的"肉眼 LED 亮度"、真实 Wokwi 模拟器、真正停止
mosquitto 服务（无权限）、真实设备的 `mismatch` 分支（固件无故障注入）。

---

## 1. 第一阶段：安装与启动（实验 A）

### 1.1 安装内容（全部官方发布包，已校验 SHA256）

| 组件 | 版本 | 来源 | 校验 |
|---|---|---|---|
| `esp-emu-relay.exe` | relay-v1.0.0，Windows x86_64 | GitHub releases | SHA256 与 `SHA256SUMS` 一致 |
| WASM 页面包 | esp-emu v1.3.0，`www/` | GitHub releases | SHA256 一致 |

两者都放在 `.iot/emu/`（gitignore）；relay 是 Apache-2.0，无账号、无付费组件。

### 1.2 实际启动命令

```bash
# Broker 已在本机 127.0.0.1:1883 运行（未改动）
.iot/emu/esp-emu-relay-1.0.0-x86_64-pc-windows-gnu/esp-emu-relay.exe \
  --allow-private --allow-origin http://localhost:8080 --allow-port 1883
# 输出：ESP Emulator Relay 1.0.0 is running. ws://127.0.0.1:8787

python .ua/serve_local.py 8080 .iot/emu/esp-emu-1.3.0-wasm/www
# 只绑 127.0.0.1，Origin 仍是 http://localhost:8080
```

浏览器（无头 Chrome，通过 Playwright 操作页面真实控件）：

1. 选芯片 `esp32c3`；2. WiFi SSID 填 `Wokwi-GUEST`（固件里写死的值，不改代码）；
3. Network 填 `ws://127.0.0.1:8787` → Connect；4. 上传 `merged.bin` → Run。

### 1.3 实际串口输出（截取）

```text
ESP-ROM:esp32c3-api1-20210207
rst:0x1 (POWERON),boot:0x8 (SPI_FAST_FLASH_BOOT)
...
[esp32-light] wifi connecting to Wokwi-GUEST
......
[esp32-light] wifi ok, ip=192.168.4.2
[esp32-light] mqtt ok 192.168.4.1:1883
```

页面状态：`Running`；网络面板：`Connected. 1 open connection through the relay.`
完整日志：`.ua/emu_a_uart.log`，截图：`.ua/emu_a_running.png`。

**A = 已实际运行通过（不是静态检查）。**

---

## 2. 第二阶段：C3 固件与 MQTT 闭环（实验 B）

### 2.1 构建命令

只新增 `[env:esp32c3]`，原 `[env:esp32dev]` 原封不动；`main.cpp` 零改动。

```bash
.iot/venv/Scripts/pio run -d iot/wokwi/esp32_light -e esp32c3
# [SUCCESS] 20.72s

.iot/venv/Scripts/pio pkg exec -p tool-esptoolpy -- esptool.py --chip esp32c3 merge_bin \
  -o iot/wokwi/esp32_light/.pio/build/esp32c3/merged.bin \
  0x0   iot/wokwi/esp32_light/.pio/build/esp32c3/bootloader.bin \
  0x8000 iot/wokwi/esp32_light/.pio/build/esp32c3/partitions.bin \
  0x10000 iot/wokwi/esp32_light/.pio/build/esp32c3/firmware.bin
# Wrote 0x10c3d0 bytes (1,098,704 B), ready to flash to offset 0x0
```

### 2.2 实测协议闭环

用宿主机 `paho` 订阅 `home/light/living_room_main/state`、发布 `.../set`，设备是浏览器里的 C3 固件：

```text
retained 首帧:
{"entity_id":"light.living_room_main","type":"light","name":"客厅灯（ESP32）",
 "metadata":{"room":"living_room","source":"wokwi"},
 "state":{"power":"off","brightness":100}}

{"power":"on"}      → state {power:on,  brightness:100}
{"brightness":50}   → state {power:on,  brightness:50}
{"power":"off"}     → state {power:off, brightness:50}
```

判据全部 PASS：三帧都收到 / 完整 Entity 五字段齐全 / 开灯生效 / 亮度 50 生效 / 关灯生效。
固件串口同步打印：`set => power=on brightness=100` 等三行。
完整日志：`.ua/exp_b_result.log`。

**B = 已实际运行通过。** 注意这里是"设备真实状态变化 → 回报 → 宿主机收到"，
不是用 Python 设备冒充（Python 设备未运行）。

---

## 3. 第三阶段：Agent 端到端（实验 C）

启动完全相同的模拟器会话，然后在同进程内跑现有 `Runtime`：

```text
设置    UA_HOME_WORLD=mqtt, UA_HOME_TOPIC_PREFIX=home（代码内 model_copy）
输入    "把客厅灯打开，然后把亮度调到 50%，最后只回答一句它现在的状态。"

reason=completed steps=4
home_light_turn_on        status=succeeded observed={"power":"on","brightness":100,"available":true}
home_light_set_brightness status=succeeded observed={"power":"on","brightness":50,"available":true}
Agent 回答: 客厅灯现在是开启状态，亮度为 50%。
CHECK Agent 两次动作成功且 brightness=50: PASS
```

会话 `s_20261204T023530_7f63d4`，日志：`.ua/exp_c_result.log`，截图：`.ua/emu_c_running.png`。

**契约未变化的证据**：`git diff` 中 `src/universal_agent/` 为空；Topic 仍是
`home/light/living_room_main/{set,state}`；state 仍是完整 Entity。

**C = 已实际运行通过。**

---

## 4. 第四阶段：负向、安全与收尾（实验 D）

### 4.1 设备无反馈 → TIMEOUT（已实测）

点页面 `#pause-btn` 暂停 CPU，再用 `MqttHomeStore` 发 `turn_on`：

```text
D1: 模拟器已暂停，status=Paused
D1: 暂停后 turn_on -> PASS status=timeout
    message=light.living_room_main 在 3.0s 内没有回报状态（命令可能已送达但没有响应）
```

这验证了"设备没回话"被正确判为 `TIMEOUT`，而不是 `MISMATCH`。

### 4.2 Broker 不可用 → UNREACHABLE（已实测，使用代理）

尝试 `Stop-Service mosquitto` 被权限拒绝（服务状态仍 Running），**不为测试强行改系统服务**。
改用未监听端口 `127.0.0.1:1884` 模拟"连接被拒"：

```text
D2: PASS status=unreachable message=连不上 MQTT broker 127.0.0.1:1884（WinError 10061）
```

**状态：已实测（代理路径）；真正停掉本机 mosquitto 服务的场景未验证。**

### 4.3 Relay 安全配置（已实测 + 静态核对）

```text
进程命令行: esp-emu-relay.exe --allow-private --allow-origin http://localhost:8080 --allow-port 1883
监听: 127.0.0.1:8787     （默认 loopback，未使用 --bind 0.0.0.0）
页面: 127.0.0.1:8080     （本机静态服务，Origin 与 relay 严格匹配）
Broker: 127.0.0.1:1883   （未改监听地址，未做端口映射，无隧道）
```

**发现并修正的问题**：官方 `www/serve.py` 写死 `HTTPServer(('', 8080))`，即绑 `0.0.0.0`，
A/B/C 实验期间页面对局域网可见。已停止该服务，换成 `.ua/serve_local.py`
（只绑 `127.0.0.1`，保留 no-cache 头，Origin 不变），复验 `smoke_after_bind_fix: PASS`。

**未做**：`mismatch` 分支（C3 固件无故障注入，暂停只能造 TIMEOUT）；
`--allow-host` 未进一步收紧（已用 `--allow-port 1883` 限制到唯一端口）。

### 4.4 关闭与残留（已实测）

```text
停止 relay 与本地页面服务后：
127.0.0.1:8787  → 无监听
127.0.0.1:8080  → 无监听
127.0.0.1:1883  → 保持（原有 broker，未动）
```

无后台 relay / 页面服务残留。

---

## 5. 新增和修改文件

| 文件 | 性质 | 内容 |
|---|---|---|
| `iot/wokwi/esp32_light/platformio.ini` | **修改**（唯一源码配置改动） | 新增 `[env:esp32c3]`，broker 宏 `192.168.4.1`；`[env:esp32dev]` 一字未动 |
| `ESP32_EMULATOR_IMPLEMENTATION_REPORT.md` | 新增 | 本报告 |
| `ESP32_SIMULATOR_COMPATIBILITY_AUDIT.md` | 新增（上一轮） | 兼容性审查 |
| `.ua/emu_driver.py` / `exp_a.py` / `exp_b.py` / `exp_c.py` / `exp_d.py` / `serve_local.py` | 新增（**gitignore**） | 实验驱动与日志，不进仓库 |
| `.iot/emu/`（relay + WASM 包） / `.pio/build/esp32c3/` | 新增（**gitignore**） | 工具与构建产物 |

**未修改**：`main.cpp`、`src/universal_agent/**`（Agent Core / Home World / MqttHomeStore）、
`tests/**`、`scripts/virtual_home.py`。Python 等价设备保留，作为回归环境。

## 6. Git diff

```diff
--- a/iot/wokwi/esp32_light/platformio.ini
+++ b/iot/wokwi/esp32_light/platformio.ini
@@ -21,3 +21,19 @@
 build_flags =
     -DMQTT_HOST=\"host.wokwi.internal\"
+
+; —— Espressif esp-emu 专用环境 ——
+; 只新增，不覆盖上面的 esp32dev 环境。
+[env:esp32c3]
+platform = espressif32
+board = esp32-c3-devkitm-1
+framework = arduino
+monitor_speed = 115200
+lib_deps =
+    knolleary/PubSubClient@^2.8
+build_flags =
+    -DMQTT_HOST=\"192.168.4.1\"
```

## 7. 测试结果

```text
实验 A  已实测 PASS   C3 ROM 启动 / WiFi 192.168.4.2 / MQTT 经 relay 连上
实验 B  已实测 PASS   三条命令 → 三帧完整 Entity，状态全部正确
实验 C  已实测 PASS   Agent 两次 ActionResult=succeeded，brightness=50
实验 D  已实测 PASS   TIMEOUT / UNREACHABLE(代理) / 安全配置 / 无残留
回归    tests/test_esp32_light.py  6 passed；ruff check iot 0
全量    未重跑（src/ 未修改；上一轮 256 例全绿）
```

## 8. 已知限制

1. **没有"肉眼 LED"**：esp-emu 无普通 LED 部件，亮度通过 state 反馈与串口验证。
   要看真实灯光仍需真机。
2. **QoS 0**：PubSubClient 限制，未换库，未改契约。
3. **真正停 broker 的场景未验证**：无服务控制权限，用未监听端口代理。
4. **mismatch 未在固件上复现**：C3 固件无故障注入；Python 设备的 `stuck` 测试仍覆盖该分支。
5. **官方 serve.py 绑定 0.0.0.0**：已用本地替代并修正，但若他人照抄官方 quick start 会复现。

## 9. 复现命令（最小集）

```bash
# 1) 编译
.iot/venv/Scripts/pio run -d iot/wokwi/esp32_light -e esp32c3
# 2) 合并镜像（命令见第 2.1 节）
# 3) 启动 relay（严格参数）
.iot/emu/esp-emu-relay-1.0.0-x86_64-pc-windows-gnu/esp-emu-relay.exe \
  --allow-private --allow-origin http://localhost:8080 --allow-port 1883
# 4) 启动仅本机可见的页面服务
python .ua/serve_local.py 8080 .iot/emu/esp-emu-1.3.0-wasm/www
# 5) 浏览器打开 http://localhost:8080 → C3 / Wokwi-GUEST / ws://127.0.0.1:8787 / 上传 merged.bin / Run
# 6) 启动 Agent 时设 UA_HOME_WORLD=mqtt（不设 home_world=ha）
```
