/*
 * 舵机协处理器（WiFi 版）：ESP32 开一个 TCP 服务，收到一行角度就转过去。
 *
 * 为什么要有 WiFi 版：
 *   手机（非 root 的 Termux）打不开 /dev/ttyUSB0，OTG 接串口这条路走不通。
 *   树莓派可以直接用串口版（servo.ino），手机只能走网络。
 *
 * 用法：
 *   1. 改下面两行 WIFI_SSID / WIFI_PASS，烧进去
 *   2. 串口监视器（115200）会打印它拿到的 IP，记下来
 *   3. 手机端：python3 scripts/servo-tcp.py 30 --host <那个IP>
 *      接到 ppcat：--servo "python3 scripts/servo-tcp.py {angle} --host <IP>"
 *
 * 协议（还是一条文本行，跟串口版一致）：
 *   "30"     左右 30 度
 *   "30,90"  左右 30、俯仰 90
 *   回复 "ok 30,90"
 *
 * 接线同串口版：GPIO4 -> 左右舵机信号，GPIO5 -> 俯仰舵机信号，
 * 舵机电源单独接 5V，只跟 ESP32 共地。
 */

#include <WiFi.h>

const char *WIFI_SSID = "你的WiFi名";
const char *WIFI_PASS = "你的WiFi密码";
const uint16_t PORT = 3333;

constexpr int PIN_YAW = 4;
constexpr int PIN_PITCH = 5;
constexpr int PWM_FREQ = 50;
constexpr int PWM_RES = 14;
constexpr int PWM_MAX = (1 << PWM_RES) - 1;

int yaw_angle = 90;
int pitch_angle = 90;
WiFiServer server(PORT);

int angle_to_duty(int angle) {
  angle = constrain(angle, 0, 180);
  long pulse_us = 500L + (long)angle * 2000L / 180L;
  return (int)(pulse_us * PWM_MAX / 20000L);
}

void apply() {
  ledcWrite(PIN_YAW, angle_to_duty(yaw_angle));
  ledcWrite(PIN_PITCH, angle_to_duty(pitch_angle));
}

void handle_line(String line) {
  line.trim();
  if (line.length() == 0) return;
  int comma = line.indexOf(',');
  if (comma > 0) {
    yaw_angle = constrain(line.substring(0, comma).toInt(), 0, 180);
    pitch_angle = constrain(line.substring(comma + 1).toInt(), 0, 180);
  } else {
    yaw_angle = constrain(line.toInt(), 0, 180);
  }
  apply();
}

void setup() {
  Serial.begin(115200);
  ledcAttach(PIN_YAW, PWM_FREQ, PWM_RES);
  ledcAttach(PIN_PITCH, PWM_FREQ, PWM_RES);
  apply();

  WiFi.begin(WIFI_SSID, WIFI_PASS);
  Serial.print("connecting wifi");
  unsigned long started = millis();
  while (WiFi.status() != WL_CONNECTED && millis() - started < 20000) {
    delay(400);
    Serial.print(".");
  }
  Serial.println();
  if (WiFi.status() == WL_CONNECTED) {
    Serial.print("servo ready at ");
    Serial.print(WiFi.localIP());
    Serial.print(":");
    Serial.println(PORT);
  } else {
    // WiFi 连不上也继续跑：串口仍然可用，别让板子变砖。
    Serial.println("wifi failed, serial only");
  }
  server.begin();
  server.setNoDelay(true);
}

void loop() {
  // 串口照样能用：调试时不依赖网络
  if (Serial.available()) {
    handle_line(Serial.readStringUntil('\n'));
    Serial.print("ok ");
    Serial.print(yaw_angle);
    Serial.print(",");
    Serial.println(pitch_angle);
  }

  WiFiClient client = server.available();
  if (!client) {
    delay(5);
    return;
  }
  client.setTimeout(2);
  while (client.connected()) {
    if (!client.available()) {
      delay(5);
      continue;
    }
    String line = client.readStringUntil('\n');
    handle_line(line);
    client.print("ok ");
    client.print(yaw_angle);
    client.print(",");
    client.println(pitch_angle);
  }
  client.stop();
}
