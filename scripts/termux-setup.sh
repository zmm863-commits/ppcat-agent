#!/bin/sh
# 把一部旧安卓手机准备成 ppcat 机器人（Termux 专用）。
#
# 默认只检查、不改系统；加 --install 才真的装包。
# 理由：手机上装什么、给不给权限，应该由你看着输出决定。
set -u

INSTALL=0
[ "${1:-}" = "--install" ] && INSTALL=1

say() { printf '%s\n' "$*"; }
ok()  { printf '  ✔ %s\n' "$*"; }
no()  { printf '  ✘ %s\n' "$*"; }
hint(){ printf '    → %s\n' "$*"; }

say "== 1. 是不是 Termux =="
if [ -n "${PREFIX:-}" ] && printf '%s' "$PREFIX" | grep -q com.termux; then
  ok "Termux（$PREFIX）"
else
  no "不在 Termux 里。这个脚本只用于安卓手机。"
  say "    电脑/树莓派请用 scripts/setup-device.sh"
  exit 1
fi

say "== 2. Python =="
if command -v python3 >/dev/null 2>&1; then
  VER=$(python3 -c 'import sys;print("%d.%d"%sys.version_info[:2])')
  case "$VER" in
    3.9|3.1[0-9]) ok "python $VER" ;;
    *) no "python $VER 太老，需要 3.9+" ;;
  esac
else
  no "没有 python3"
  if [ "$INSTALL" = 1 ]; then
    hint "pkg install -y python"
    pkg install -y python
  else
    hint "pkg install python（或者用 --install 让脚本装）"
  fi
fi

say "== 3. Termux:API（相机和喇叭都靠它） =="
API_OK=1
if command -v termux-camera-photo >/dev/null 2>&1 && command -v termux-tts-speak >/dev/null 2>&1; then
  ok "termux-camera-photo / termux-tts-speak 都在"
else
  API_OK=0
  no "缺 termux-api 命令"
  hint "这一步必须手动：先在应用商店（F-Droid 或 GitHub）装「Termux:API」这个 App"
  hint "它不是 Python 包，是一个独立 App，装了它才有 termux-* 命令"
  if [ "$INSTALL" = 1 ]; then
    hint "pkg install -y termux-api"
    pkg install -y termux-api
  else
    hint "pkg install termux-api"
  fi
fi

say "== 4. 存储权限（相机写文件要用） =="
if [ -d "$HOME/storage" ]; then
  ok "已经有 storage 权限"
else
  no "没有 storage 权限"
  hint "执行 termux-setup-storage，然后在手机上点允许"
  if [ "$INSTALL" = 1 ]; then
    termux-setup-storage 2>/dev/null || true
  fi
fi

say "== 5. 后台保活（安卓会杀掉后台进程） =="
if command -v termux-wake-lock >/dev/null 2>&1; then
  if [ "$INSTALL" = 1 ]; then
    termux-wake-lock
    ok "已申请唤醒锁（termux-wake-lock）"
    hint "重启手机后要重新申请，或者写进 ~/.bashrc"
  else
    ok "termux-wake-lock 可用"
    hint "跑机器人前执行 termux-wake-lock，否则息屏后会被杀掉"
  fi
else
  no "没有 termux-wake-lock（也属于 termux-api 包）"
fi
hint "另外要在系统设置里给 Termux 关掉电池优化，否则一样会被清掉"

say "== 6. 编译好的我也看一眼 =="
say ""
if [ "$API_OK" = 1 ]; then
  say "相机和喇叭都齐了，下面这条直接能跑："
  say ""
  say "  termux-wake-lock"
  say "  python3 -m ppcat.cli device \\"
  say "    --camera 'termux-camera-photo -c 0 {out}' \\"
  say "    --speak  'termux-tts-speak {text}' \\"
  say "    --interval 10 --cooldown 45"
else
  say "先把上面第 3 步的 Termux:API 装上，再回来跑。"
  say "在那之前也能跑（模拟相机 + 只写日志）："
  say ""
  say "  python3 -m ppcat.cli device --interval 5 --cooldown 30"
fi
say ""
say "== 手机版的三个真相 =="
say "1. 息屏后相机可能不可用（看机型）。要么设置里开「充电时屏幕常亮」，要么接受它只在亮屏时看。"
say "2. 发烫是正常的：相机 + 常驻进程，一个小时就温热。建议配个散热背夹，或者每跑两小时歇一会儿。"
say "3. 非 root 的手机**打不开 /dev/ttyUSB0**，所以 OTG 接串口控制舵机这条路走不通。"
say "   要转头就用 WiFi：ESP32 起一个 TCP 服务，手机 socket 发一行角度。"
say "   固件 examples/robot-esp32/servo-wifi.ino，手机端脚本 scripts/servo-tcp.py"
