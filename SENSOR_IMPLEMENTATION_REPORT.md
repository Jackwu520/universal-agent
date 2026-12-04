# ESP32-C3 虚拟温湿度传感器实施报告

日期：2026-12-04 ｜ 依据：`SENSOR_SIMULATOR_COMPATIBILITY.md`

**结论：完成。** Agent 现在能回答"客厅温度/湿度/环境怎么样"，数据来自 esp-emu 里
真实的 SHT31 虚拟部件（I2C 0x44 + CRC-8），不是代码生成的随机数。原有 LED 控制保持正常。

---

## 1. 兼容性审查结果

| 问题 | 结论 |
|---|---|
| esp-emu 支持 SHT31 | ✅ 官方 `.wasm` 部件，源码实现 0x44 / 0x2400 / 0x2C06 / 0xF32D / CRC-8 |
| 支持 I2C | ✅ C3 的 I2C ✅；部件声明 `SCL=GPIO6, SDA=GPIO5` |
| Arduino Core 4.0.0 / C3 | ✅ **实跑确认**：`Wire` 读取成功 |
| Adafruit SHT31 库 | 协议可用，但其 serial-number 命令不受支持；本项目直接用 `Wire`，不引库 |
| 需额外配置 | ✅ 自制页面加载 `sht31.wasm` 部件 + relay 配置 |
| 数据真实性 | ✅ 部件内部 `temp_c/humidity` → 数据手册换算 → raw+CRC，仅由 warmer/cooler/wetter/drier / set 改变 |
| 替代方案 | DHT22 次之，TMP123/NTC 无湿度 |

完整证据见 `SENSOR_SIMULATOR_COMPATIBILITY.md`。

## 2. 设备与 Entity 设计

```text
虚拟 SHT31（sht31.wasm, I2C 0x44 @ GPIO6/5）
  ↓ 0x2400 → 6 bytes（raw T + CRC, raw RH + CRC）
ESP32-C3 固件（Wire，数据手册换算，CRC 校验失败则 available=false）
  ↓ MQTT publish retained，周期 5s（模拟时间）+ 连上即发一帧
Mosquitto → MqttHomeStore 缓存 → home_observe → Agent
```

**独立 Entity**（只有 state，没有 set）：

```json
{
  "entity_id": "sensor.living_room_environment",
  "type": "sensor",
  "name": "客厅温湿度传感器",
  "metadata": {"room": "living_room", "source": "esp32c3"},
  "state": {"temperature": 22.5, "humidity": 45.0, "available": true}
}
```

**契约扩展（最小且必要）**：`EntityState` 增加可选 `humidity`；`caps._format_state()` 输出湿度。
没有新增事件 / 工具 / Capability / ActionResult 字段；`home_observe` 已能返回该实体。

## 3. 修改文件清单

| 文件 | 性质 | 改动 |
|---|---|---|
| `src/universal_agent/worlds/home/model.py` | 修改 | `EntityState.humidity: float | None = None` |
| `src/universal_agent/worlds/home/caps.py` | 修改 | `_format_state` 输出 `humidity=` |
| `iot/wokwi/esp32_light/src/main.cpp` | 修改 | `Wire` + SHT31 读取 + CRC + 独立 sensor Entity 周期上报；LED 逻辑保留 |
| `SENSOR_SIMULATOR_COMPATIBILITY.md` | 新增 | 第一阶段审查 |
| `SENSOR_IMPLEMENTATION_REPORT.md` | 新增 | 本报告 |
| `.ua/sensor_net_demo.html` / `.ua/sensor_nopart_demo.html` / `.ua/sensor_exp.py` / 日志 | 新增（**gitignore**） | 实验页面与脚本，不进仓库 |

**未改**：Agent Core / Runtime / Memory / Context / LLM / Session / MqttHomeStore / Topic 契约 /
`esp32dev` 构建环境 / `scripts/virtual_home.py`。Python 等价设备保留。

## 4. MQTT Topic 与 Payload

```text
home/light/living_room_main/set      ← 原有，未改：{"power":"on"} / {"brightness":50}
home/light/living_room_main/state    ← 原有，未改：完整 light Entity
home/sensor/living_room_environment/state  ← 新增：完整 sensor Entity（retained，周期 5s）
```

失败时发布 `{"state": {"available": false}}`——**不沿用旧值、不填随机数**。

## 5. 编译结果

```text
.iot/venv/Scripts/pio run -d iot/wokwi/esp32_light -e esp32c3
[SUCCESS] Took 13.99 s
RAM 15.3%  Flash 79.2% (1,037,687 / 1,310,720)

esptool.py merge_bin → merged.bin 1,126,544 bytes，ready to flash at 0x0
```

`esp32dev` 环境未编译、未改动（按约束保留）。

## 6. 实际运行日志与判据

本地页面 `sensor_net_demo.html` = 官方 `sensor-demo.html` + `set_wifi_config("Wokwi-GUEST","")`
+ `net_set_relay("ws://127.0.0.1:8787")`，部件 `sht31.wasm` 按 `SCL=6/SDA=5` 接线。
Relay 参数：`--allow-private --allow-origin http://localhost:8080 --allow-port 1883`，
页面服务只绑 `127.0.0.1:8080`。

### A. 启动并识别传感器 —— **实际运行通过**

```text
ready=True，页面 status=running
SENSOR: t=22.50 rh=45.00       ← 部件默认值，来自 I2C
[esp32-light] mqtt ok 192.168.4.1:1883
```

### B. I2C 读取真实温湿度 —— **实际运行通过**

点击页面的 `Warmer` / `Wetter`（部件输入，不是固件改数字）：

```text
初始（部件源码默认值 + MQTT 首帧）：22.5 °C / 45 %RH
点击 warmer + wetter 后：23.5 °C / 50 %RH
```

符合部件的 `warmer = +1 °C`、`wetter = +5 %RH` 定义。
第一次自动脚本在 7 秒墙钟内没等到下一帧（浏览器按模拟时间 pacing，5 秒是**模拟**时间），
属测试等待不足；加长等待和用 MQTT 帧复核后确认通过。证据：`.ua/sensor_exp.log`、
`.ua/sensor_bg_verify.log`。

### C. 周期发布完整 Entity —— **实际运行通过**

```text
12s 内收到 2 帧：
{"entity_id":"sensor.living_room_environment","type":"sensor","name":"客厅温湿度传感器",
 "metadata":{"room":"living_room","source":"esp32c3"},
 "state":{"temperature":22.5,"humidity":45.0,"available":true}}
{"...":"...","state":{"temperature":23.5,"humidity":50.0,"available":true}}
CHECK C 完整 Entity + 数值: PASS
```

### D. Home World 发现传感器 —— **实际运行通过**

```text
MqttHomeStore.observe().find("sensor.living_room_environment") →
Entity(entity_id=..., type=sensor, state=EntityState(temperature=23.5, humidity=50.0, available=True))
CHECK D: PASS
```

### E. Agent 查询 —— **实际运行通过**

```text
Q: 现在客厅温度是多少？
A: 客厅当前温度是 23.5°C，湿度 50%。

Q: 现在客厅湿度是多少？
A: 客厅当前湿度是 50%，温度 23.5°C。

Q: 客厅当前环境怎么样？
A: 客厅当前的环境参数：...
```

会话 `s_20261204T025304_b56802`，完整日志 `.ua/sensor_exp.log`。

### F. 原有 LED 回归 —— **实际运行通过**

同一会话继续：

```text
Q: 把客厅灯打开并把亮度调到 50%
home_light_turn_on        → succeeded {"power":"on","brightness":50,"available":true}
A: 客厅灯已打开，亮度为 50%。
```

自动化回归：`tests/test_esp32_light.py` 6 例 + `tests/test_mock_world.py` 22 例 +
`tests/test_home_ha.py` 12 例 + `tests/test_home_mqtt.py` 9 例，全部通过。

### G. 传感器不可用 —— **实际运行通过**

用 `sensor_nopart_demo.html`（同一页面但故意不加载 `sht31.wasm`）：

```text
uart: [sht31] read failed, publishing available=false
MQTT state: {"available":false}   （连续两帧，没有温度/湿度数字）
CHECK G: PASS
```

说明：单纯 `worker.terminate()` 不会让 cosim pump 停止应答，因此改用"不加载部件"这条更干净的
负向路径。没有用随机值或旧值冒充读数。

### H. Relay 关闭无残留 —— **实际运行通过**

```text
停止 relay 与页面服务后：
127.0.0.1:8787 → 无监听
127.0.0.1:8080 → 无监听
127.0.0.1:1883 → 保持（原有 broker，未动）
```

## 7. 验证状态分级

| 项 | 状态 |
|---|---|
| SHT31 部件协议审查 | 静态审查通过（源码 + 单元测试） |
| C3 固件编译 / merged image | 编译通过 |
| A–H | **全部实际运行通过**（G 使用无部件页面） |
| 真实 Wokwi / 真机 SHT31 | 未验证（不在本次范围） |
| 传感器 noise / 测量时延 / heater | 部件未模拟，未验证 |

## 8. Git 提交

提交号见 `git log -1`（提交信息：`feat(home): SHT31 ...`），只包含上述 3 个源码文件改动
与 2 份报告；实验脚本与页面在 `.ua/`（gitignore）。

## 9. 复现要点

```bash
# 构建
.iot/venv/Scripts/pio run -d iot/wokwi/esp32_light -e esp32c3
.iot/venv/Scripts/pio pkg exec -p tool-esptoolpy -- esptool.py --chip esp32c3 merge_bin ...
# Relay（严格参数）
esp-emu-relay.exe --allow-private --allow-origin http://localhost:8080 --allow-port 1883
# 仅本机页面服务
python .ua/serve_local.py 8080 .iot/emu/esp-emu-1.3.0-wasm/www
# 浏览器打开 http://localhost:8080/sensor_net_demo.html
# 点 Warmer / Wetter 改变虚拟环境，Agent 随即可读到新值
```
