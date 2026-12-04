/*
 * 舵机协处理器：一块 ESP32-C3，用串口收角度，输出两路 PWM。
 *
 * 为什么要把舵机扔给另一块板子：
 *   树莓派控制 PWM 要装 GPIO 库（第三方依赖），而且 Linux 的软件 PWM 抖动大，
 *   舵机会唱歌。ESP32 的硬件 PWM 稳定，一条 USB 线接了就能用，
 *   树莓派那边只需要 `echo "30,90" > /dev/ttyACM0`，零依赖。
 *
 * 串口协议（115200，一行一条，回车换行结尾）：
 *   "30,90"   左右 30 度、俯仰 90 度
 *   "45"      只给左右，俯仰不变
 *   回复 "ok 30,90"
 *
 * 接线：
 *   ESP32-C3 的 GPIO4 -> 云台左右舵机信号线（橙）
 *   ESP32-C3 的 GPIO5 -> 云台俯仰舵机信号线（橙）
 *   舵机电源（红）单独接 5V，别从板子上取电
 *   舵机地（棕）和 ESP32 的 GND 连在一起
 *
 * 烧录：Arduino IDE 选开发板 "ESP32C3 Dev Module"，本文件直接上传。
 * 版本差异：Arduino ESP32 core 3.x 用 ledcAttach(pin, freq, res)；
 *           2.x 用 ledcSetup(ch, freq, res) + ledcAttachPin(pin, ch)，
 *           如果你用的是 2.x，把 setup() 里那两行换成注释里写的方式。
 */

#include <Arduino.h>

constexpr int PIN_YAW = 4;      // 左右
constexpr int PIN_PITCH = 5;    // 俯仰
constexpr int PWM_FREQ = 50;    // 舵机 50Hz
constexpr int PWM_RES = 14;     // 14 位分辨率，够细
constexpr int PWM_MAX = (1 << PWM_RES) - 1;

int yaw_angle = 90;
int pitch_angle = 90;

// 度 -> 脉宽(500~2500us) -> 占空比
int angle_to_duty(int angle) {
  angle = constrain(angle, 0, 180);
  long pulse_us = 500L + (long)angle * 2000L / 180L;
  return (int)(pulse_us * PWM_MAX / 20000L);
}

void apply() {
  ledcWrite(PIN_YAW, angle_to_duty(yaw_angle));
  ledcWrite(PIN_PITCH, angle_to_duty(pitch_angle));
}

void setup() {
  Serial.begin(115200);
  ledcAttach(PIN_YAW, PWM_FREQ, PWM_RES);
  ledcAttach(PIN_PITCH, PWM_FREQ, PWM_RES);
  // 2.x 的写法：
  //   ledcSetup(0, PWM_FREQ, PWM_RES); ledcAttachPin(PIN_YAW, 0);
  //   ledcSetup(1, PWM_FREQ, PWM_RES); ledcAttachPin(PIN_PITCH, 1);
  apply();
  Serial.println("servo ready");
}

void loop() {
  if (!Serial.available()) {
    delay(5);
    return;
  }
  String line = Serial.readStringUntil('\n');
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
  Serial.print("ok ");
  Serial.print(yaw_angle);
  Serial.print(",");
  Serial.println(pitch_angle);
}
