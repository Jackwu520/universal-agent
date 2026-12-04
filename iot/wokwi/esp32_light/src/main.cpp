// ESP32 虚拟客厅灯：Wokwi 模拟器里的"真设备"。
//
// 它与 `iot/python/esp32_light.py`、以及仓库里已有的 `scripts/virtual_home.py`
// 说**同一套 MQTT 语言**（见 iot/README.md 的契约表）。Agent 侧完全不知道
// 对面是 Wokwi 里的 ESP32、Python 进程还是一台真灯。
//
// 契约：
//   订阅 home/light/living_room_main/set    {"power":"on"} / {"power":"off"} / {"brightness":50}
//   发布 home/light/living_room_main/state  **完整 Entity**，retained，qos1
//
// 三条必须遵守的细节（否则上层会判错）：
//   1. 收到命令后**一定发 state**，哪怕状态没变。MqttHomeStore 靠"收到次数"判设备回话，
//      沉默会被判 TIMEOUT，而那本该是 MISMATCH 的位置。
//   2. brightness>0 必须同时把 power 置 on。capability 的期望校验查两个维度。
//   3. 连上后立刻发一帧 retained 状态。否则 Agent 先启动时 observe 会看到空世界。
//
// 网络：
//   - Wokwi 模拟器没有真实网络出口。要连**本机** broker 只能走 Private IoT Gateway
//     （host.wokwi.internal），而私有网关只对付费账号开放；
//   - 所以默认宏（host.wokwi.internal）只在"有私有网关"时成立；
//   - 真机 / 局域网调试时用编译期宏覆盖：
//         pio run -e esp32dev --build-flag='-DMQTT_HOST="192.168.1.10"'
//     或改 platformio.ini 的 build_flags。逻辑代码一行不用动。

#include <Arduino.h>
#include <WiFi.h>
#include <PubSubClient.h>

namespace {

constexpr char WIFI_SSID[] = "Wokwi-GUEST";
constexpr char WIFI_PASS[] = "";

#ifndef MQTT_HOST
#define MQTT_HOST "host.wokwi.internal"
#endif
constexpr uint16_t MQTT_PORT = 1883;

// 与 mqtt.py 的 topic_for() 完全一致：{prefix}/{type}/{name}/{set|state}
constexpr char ENTITY_ID[] = "light.living_room_main";
constexpr char TOPIC_SET[] = "home/light/living_room_main/set";
constexpr char TOPIC_STATE[] = "home/light/living_room_main/state";

constexpr uint8_t LED_PIN = 2;   // DevKitC 上带板载 LED 的脚，接外部 LED 也方便
constexpr int PWM_CHANNEL = 0;
constexpr int PWM_FREQ = 5000;
constexpr int PWM_BITS = 8;

struct DeviceState {
  bool power = false;
  int brightness = 100;  // 0-100，与 capability 的语义一致
};

DeviceState g_state;
WiFiClient g_net;
PubSubClient g_mqtt(g_net);
unsigned long g_last_attempt = 0;

// —— 硬件 ——

void pwmSetup() {
#if defined(ESP_ARDUINO_VERSION_MAJOR) && ESP_ARDUINO_VERSION_MAJOR >= 3
  ledcAttach(LED_PIN, PWM_FREQ, PWM_BITS);
#else
  ledcSetup(PWM_CHANNEL, PWM_FREQ, PWM_BITS);
  ledcAttachPin(LED_PIN, PWM_CHANNEL);
#endif
}

void pwmWrite(int duty) {
#if defined(ESP_ARDUINO_VERSION_MAJOR) && ESP_ARDUINO_VERSION_MAJOR >= 3
  ledcWrite(LED_PIN, duty);
#else
  ledcWrite(PWM_CHANNEL, duty);
#endif
}

// 亮度 0-100 映射到 0-255 占空比。设备侧规则，不属于传输层。
void applyOutput() {
  const int duty = g_state.power ? map((long)g_state.brightness, 0, 100, 0, 255) : 0;
  pwmWrite(duty);
}

// —— 状态回报 ——

void publishState() {
  char payload[384];
  snprintf(
      payload, sizeof(payload),
      "{\"entity_id\":\"%s\",\"type\":\"light\",\"name\":\"客厅灯（ESP32）\","
      "\"metadata\":{\"room\":\"living_room\",\"source\":\"wokwi\"},"
      "\"state\":{\"power\":\"%s\",\"brightness\":%d}}",
      ENTITY_ID, g_state.power ? "on" : "off", g_state.brightness);
  // retained=true：新订阅者（刚启动的 Agent）一上来就能看到当前状态。
  g_mqtt.publish(TOPIC_STATE, payload, true);
}

// —— 命令解析 ——
//
// 只认 {"power":"on|off"} 与 {"brightness":N} 两种形状，所以不引入 JSON 库：
// 一个 80KB 的 ArduinoJson 换两行 strstr 不划算。将来命令变复杂再换。

int parseBrightness(const String &message) {
  const int key = message.indexOf("\"brightness\"");
  if (key < 0) {
    return -1;
  }
  const int colon = message.indexOf(':', key);
  if (colon < 0) {
    return -1;
  }
  int index = colon + 1;
  while (index < (int)message.length() && isspace(message[index])) {
    index++;
  }
  return message.substring(index).toInt();
}

void handleSet(const String &message) {
  bool touched = false;

  if (message.indexOf("\"power\"") >= 0) {
    if (message.indexOf("\"on\"") >= 0) {
      g_state.power = true;
      if (g_state.brightness == 0) {
        g_state.brightness = 100;  // 关灯状态下说"开灯"：给一个可用的默认亮度
      }
      touched = true;
    } else if (message.indexOf("\"off\"") >= 0) {
      g_state.power = false;
      touched = true;
    }
  }

  const int level = parseBrightness(message);
  if (level >= 0) {
    g_state.brightness = constrain(level, 0, 100);
    // 设备侧规则：亮度决定开关，与 virtual_home / Python 等价设备保持一致。
    g_state.power = g_state.brightness > 0;
    touched = true;
  }

  applyOutput();
  // 无论 touched 与否都回报：设备必须回话，沉默等于让上层误判超时。
  (void)touched;
  publishState();
  Serial.printf("[esp32-light] set => power=%s brightness=%d\n",
                g_state.power ? "on" : "off", g_state.brightness);
}

void onMqttMessage(char *topic, byte *payload, unsigned int length) {
  String message;
  message.reserve(length);
  for (unsigned int i = 0; i < length; i++) {
    message += (char)payload[i];
  }
  if (String(topic) == TOPIC_SET) {
    handleSet(message);
  }
}

// —— 连接 ——

void connectWifi() {
  Serial.printf("[esp32-light] wifi connecting to %s\n", WIFI_SSID);
  WiFi.mode(WIFI_STA);
  // 第三参是信道。Wokwi 的虚拟 AP 固定在 6，指定它可以跳过扫描，约省 4 秒。
  WiFi.begin(WIFI_SSID, WIFI_PASS, 6);
  while (WiFi.status() != WL_CONNECTED) {
    delay(200);
    Serial.print(".");
  }
  Serial.printf("\n[esp32-light] wifi ok, ip=%s\n", WiFi.localIP().toString().c_str());
}

void connectMqtt() {
  g_mqtt.setServer(MQTT_HOST, MQTT_PORT);
  g_mqtt.setCallback(onMqttMessage);
  // state 实测 174 字节（含中文名），默认 256 勉强够用但没余量：以后加字段就会
  // 静默发布失败（publish 返回 false，上层表现为 timeout）。这里给到 512。
  g_mqtt.setBufferSize(512);

  if (g_mqtt.connect("wokwi-esp32-light")) {
    Serial.printf("[esp32-light] mqtt ok %s:%u\n", MQTT_HOST, MQTT_PORT);
    g_mqtt.subscribe(TOPIC_SET, 1);
    publishState();  // 立刻给一帧当前状态，别让 Agent 看到空世界
  } else {
    Serial.printf("[esp32-light] mqtt failed rc=%d\n", g_mqtt.state());
  }
}

}  // namespace

void setup() {
  Serial.begin(115200);
  pwmSetup();
  applyOutput();
  connectWifi();
}

void loop() {
  if (!g_mqtt.connected()) {
    const unsigned long now = millis();
    if (now - g_last_attempt > 2000) {  // 别把重连打成忙等
      g_last_attempt = now;
      connectMqtt();
    }
  } else {
    g_mqtt.loop();
  }
}
