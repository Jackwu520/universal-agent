# 传感器模拟器兼容性审查：ESP32-C3 + SHT31 + esp-emu

日期：2026-12-04 ｜ 性质：**只读审查**，未修改代码、未安装新软件

## 结论先行

**SHT31 可以真实模拟，且数据来自虚拟硬件部件而不是代码随机数。**
依据不是项目介绍页，而是 esp-emu 仓库里 `examples/parts/sht31/src/lib.rs` 的完整实现：
它通过 I2C 应答 0x44、接受 SHT31 的测量命令、按数据手册公式把内部温度/湿度转换成 raw word、
逐字附加 CRC-8，并且只允许通过部件输入（`warmer`/`cooler`/`wetter`/`drier`/
`set:temperature=` / `set:humidity=`）改变环境值。

因此按任务规则，**不停止实施**，进入第二阶段设计。

---

## 1. 逐条回答七个审查问题

### 1.1 esp-emu 是否支持 SHT31？

**支持，且是官方示例部件。** `examples/parts/sht31/` 是用 Rust 写的 `.wasm` 虚拟器件，
README 原文：*"A virtual Sensirion SHT31-D temperature and humidity sensor"*、
*"The firmware talks to it over I2C with the stock `esp_driver_i2c`, as it would to the real sensor"*。

实现细节（来自 `src/lib.rs`）：

| 项 | 实现 |
|---|---|
| 地址 | 默认 `0x44`（ADDR 拉低）；board 可给 `addr: 0x45` |
| 引脚 | 部件自己的引脚名 `SCL` / `SDA`（**大写**，写错会静默不接线） |
| 单次测量命令 | `0x2400` / `0x240B` / `0x2416`，以及带 clock stretching 的 `0x2C06` / `0x2C0D` / `0x2C10` |
| 返回 | 温度 raw(16bit)+CRC、湿度 raw(16bit)+CRC，共 6 字节 |
| 状态寄存器 | `0xF32D` 读、`0x3041` 清；软复位 `0x30A2` |
| CRC | 多项式 0x31，初值 0xFF，无 final XOR（数据手册 §4.12）；源码自带 CRC 单元测试断言 `crc8([0xBE,0xEF]) == 0x92` |
| 换算 | `T = -45 + 175×raw/65535`，`RH = 100×raw/65535`，与 Sensirion 数据手册一致 |
| 初值 | 22.5 °C / 45 %RH，范围 -45~130 °C、0~100 %RH |

**明确不模拟**：测量耗时（立即返回）、噪声、周期模式、heater、ALERT 引脚、serial number 命令。
这些限制对本项目无影响——我们只读温湿度。

### 1.2 是否支持 I2C？

**支持。** esp-emu 支持矩阵中 ESP32-C3 的 I2C 是 ✅。部件通过 `I2cClaim { addr, scl_pin, sda_pin }`
声明自己，模拟器根据固件配置引脚的方向自动判断 I2C 端口；还专门处理了"主机把一次读拆成
5 字节 + 1 字节"的 legacy driver 行为（`continues` 标志），源码有对应单元测试。

### 1.3 Arduino Core 4.0.0 / ESP32-C3 固件是否兼容？

- 我们已有的 `esp32c3` 环境用 PlatformIO + espressif32 9.0.0 / Arduino core **4.0.0**，
  上一轮已编译并实跑成功（WiFi + MQTT + LEDC 全部正常）。
- 部件文档说固件用 stock `esp_driver_i2c`。Arduino 的 `Wire` 在 ESP32 core 3+/4.x 上走
  ESP-IDF 的 I2C 驱动，因此**预期兼容**。
- 但这一点目前只是**静态判断**：`Wire` 在 core 4.0.0 下是否确实走 `esp_driver_i2c`、
  命令时序是否被部件接受，**必须靠实际运行验证**（实验 A/B）。

### 1.4 能否使用 Adafruit SHT31 或其他 Arduino 库？

**协议层面可以。** Adafruit_SHT31 的常用命令 `0x2C06`（单次高重复测量）、`0xF32D`（读状态）、
`0x30A2`（软复位）都在部件支持列表内；它读取 6 字节并校验 CRC，部件返回的 CRC 正确。

**但有一个坑**：若库在 `begin()` 里读取 serial number（`0x3682`/`0x3780`），部件会按"未知命令"
处理——ACK 但置状态位 bit 1，不返回序列号。某些库会因此判定初始化失败。

**建议**：本项目用 `Wire` 直接发 `0x2C06` + 读 6 字节 + 本地 CRC 校验，约 30 行，
不引入库依赖，也避开序列号问题。这仍是"通过 I2C 读真实虚拟传感器"，不是伪造数据。

### 1.5 是否需要额外配置模拟器外设？

**需要。** 浏览器版本的 demo 页 `sensor-demo.html` 演示了完整做法：

```js
const worker = new Worker("./part-worker.js", { type: "module" });
worker.postMessage({
  type: "start",
  port: chan.port2,
  module: files.part,                 // sht31.wasm
  config: { pins: { SCL: 6, SDA: 5 } },  // 与官方 board.json 一致
}, [chan.port2, files.part]);
```

即：需要把 `sht31.wasm` 作为独立 Web Worker 部件加载，并把 SCL 接 GPIO6、SDA 接 GPIO5。
主页面 `index.html` 没有部件面板，所以要做一个**自定义页面**：在 `sensor-demo.html` 基础上
增加 `emu.set_wifi_config("Wokwi-GUEST", "")` 与 `emu.net_set_relay("ws://127.0.0.1:8787")`，
其余部件 Worker 代码照抄。该页面放在 `.ua/`（gitignore），不改项目代码。

### 1.6 SHT31 的温湿度数据能否由虚拟硬件真实生成？

**能，而且不是随机数。** 部件内部维护 `temp_c` / `humidity` 两个 f32 状态；每次收到测量命令，
按数据手册公式反向算出 raw word 并附加 CRC。数值只能通过外部输入改变：

| 输入 | 效果 |
|---|---|
| `warmer` / `cooler` | 温度 ±1 °C |
| `wetter` / `drier` | 湿度 ±5 %RH |
| `set:temperature=31.5` / `set:humidity=60` | 直接设定 |

浏览器 demo 页把这四种输入做成了按钮（页面里已有 `data-input` 按钮与 `window.__demo` 状态）。
所以"用户改环境 → 固件 I2C 读到变化 → MQTT state 变化 → Agent 读到新值"是真实链路。

### 1.7 是否有更适合的温湿度传感器？

| 部件 | 接口 | 温度 | 湿度 | 评价 |
|---|---|---|---|---|
| **SHT31** | I2C | ✅ | ✅ | **最佳**：官方示例完整、CRC 可校验、浏览器 demo 现成 |
| DHT22 | 单总线时序 | ✅ | ✅ | 可行但时序敏感，固件要精确计时 |
| TMP123 | SPI | ✅ | ❌ | 只有温度 |
| NTC / potentiometer | ADC | ✅（间接） | ❌ | C3 的 ADC 支持，但无湿度，且需要换算 |

结论：**SHT31 是唯一同时满足"温湿度 + 成熟示例 + 可校验"的选项。**

---

## 2. 对现有 Home World 契约的影响（设计前必须说清）

| 检查项 | 现状 | 影响 |
|---|---|---|
| `EntityType.SENSOR` | 已存在 | 无需新增类型 |
| `EntityState` | 有 `temperature`、`available`，**没有 `humidity`** | **必须新增一个可选字段** `humidity: float | None = None` |
| `caps._format_state()` | 只输出 temperature | 需补 humidity，否则模型看不到湿度 |
| `home_observe` | 返回 `HomeSnapshot` | 已足够，无需新工具/新事件 |
| `MqttHomeStore` | 按完整 Entity 校验 state | 传感器只要发完整 Entity 即可，无需改 store |
| Topic 契约 | `home/{type}/{name}/{set,state}` | 传感器用 `home/sensor/living_room_environment/state`（只有 state，无 set） |

这是**最小且必要的契约扩展**：只加两个可选字段/一行格式化，不涉及新事件、新 Capability、
新 Registry，也不改 Agent Core。按任务约束，实施时只改这两个位置并在此说明。

---

## 3. 推荐的数据链路

```text
虚拟 SHT31（sht31.wasm，I2C 0x44，SCL6/SDA5）
      ↓ I2C（Wire，0x2C06 → 6 bytes + CRC）
ESP32-C3 固件（同时保留 LED 的 set/state 逻辑）
      ↓ MQTT publish（完整 Entity，retained，周期 + 即时）
Mosquitto 127.0.0.1:1883
      ↓
MqttHomeStore 缓存（订阅 home/+/+/state）
      ↓
home_observe → HomeSnapshot（temperature + humidity）
      ↓
Universal Agent 回答"现在客厅温度/湿度是多少"
```

传感器实体建议（与任务给的结构一致，字段用现有模型）：

```json
{
  "entity_id": "sensor.living_room_environment",
  "type": "sensor",
  "name": "客厅温湿度传感器",
  "metadata": {"room": "living_room", "source": "esp32c3"},
  "state": {"temperature": 22.5, "humidity": 45.0, "available": true}
}
```

---

## 4. 风险与限制

1. **浏览器页面需要自制**：官方 demo 页没有网络面板；自定义页面属于实验工具（`.ua/`），
   不是产品代码。
2. **relay 约束不变**：仍用 `--allow-private --allow-origin http://localhost:8080 --allow-port 1883`，
   并把页面服务绑在 `127.0.0.1`。
3. **传感器不使用 clock stretching 时序**：部件立即返回测量值；我们不依赖真实 15ms 延迟，
   固件里也不要写死等待逻辑。
4. **部件不支持 heater / serial number**：不要调用。
5. **`available` 语义**：I2C 读取失败时发布 `available=false`，而不是沿用旧值或伪造数字。

---

## 5. 审查判定

| 问题 | 结论 |
|---|---|
| SHT31 可模拟 | ✅ 是，官方部件源码可查 |
| I2C 可用 | ✅ 是，C3 支持，部件声明 0x44 @ GPIO6/5 |
| Arduino core 4.0.0 兼容 | ⚠️ 预期兼容，**待实跑确认** |
| Adafruit 库可用 | ⚠️ 协议可用但有序列号坑，建议直接用 Wire |
| 需额外配置 | ✅ 需自定义页面加载 sht31.wasm 并接线 |
| 数据真实性 | ✅ 部件内部状态 + 数据手册换算 + CRC，非随机 |
| 替代方案 | DHT22 次之，TMP123/NTC 无湿度 |

**判定：进入第二阶段与实施。** 若实验 A/B 发现 `Wire` 与部件不兼容，则**停止**并如实报告，
不会改用随机数伪造数据。
