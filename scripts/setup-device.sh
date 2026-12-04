#!/bin/sh
# 把一台机器（旧手机 / 树莓派 / 笔记本）准备成 ppcat 机器人。
#
# 这个脚本只做两件事：检查缺什么、打印下一步。它不改你的系统配置，
# 也不装包——装什么、装不装，应该由你看着输出决定。
set -u

say() { printf '%s\n' "$*"; }
ok()  { printf '  ✔ %s\n' "$*"; }
no()  { printf '  ✘ %s\n' "$*"; }
hint(){ printf '    → %s\n' "$*"; }

say "== 1. 平台 =="
PLATFORM=linux
if [ -n "${PREFIX:-}" ] && printf '%s' "$PREFIX" | grep -q com.termux; then
  PLATFORM=termux
elif [ -f /etc/rpi-issue ] || grep -qs Raspberry /proc/device-tree/model 2>/dev/null; then
  PLATFORM=raspberry-pi
elif [ "$(uname -s)" = Darwin ]; then
  PLATFORM=macos
fi
ok "$PLATFORM"

say "== 2. Python =="
if command -v python3 >/dev/null 2>&1; then
  VER=$(python3 -c 'import sys;print("%d.%d"%sys.version_info[:2])')
  case "$VER" in
    3.9|3.1[0-9]) ok "python $VER" ;;
    *) no "python $VER 太老，需要 3.9+"; hint "换一个 python3，或者用 pkg install python" ;;
  esac
else
  no "没有 python3"
  hint "Termux: pkg install python"
  hint "树莓派: sudo apt install python3"
fi

say "== 3. 相机 =="
CAMERA=""
for cand in termux-camera-photo rpicam-still libcamera-still imagesnap fswebcam; do
  if command -v "$cand" >/dev/null 2>&1; then
    ok "$cand"
    case "$cand" in
      termux-camera-photo) CAMERA="termux-camera-photo -c 0 {out}" ;;
      rpicam-still)        CAMERA="rpicam-still -o {out} --width 640 --height 480 -t 200 --nopreview" ;;
      libcamera-still)     CAMERA="libcamera-still -o {out} --width 640 --height 480 -t 200 --nopreview" ;;
      imagesnap)           CAMERA="imagesnap -q {out}" ;;
      fswebcam)            CAMERA="fswebcam -q --no-banner -r 640x480 {out}" ;;
    esac
    break
  fi
done
[ -n "$CAMERA" ] || { no "没有可用的拍照命令，将使用模拟相机"; }

say "== 4. 说话 =="
SPEAK=""
for cand in termux-tts-speak espeak-ng espeak say; do
  if command -v "$cand" >/dev/null 2>&1; then
    ok "$cand"
    case "$cand" in
      termux-tts-speak) SPEAK="termux-tts-speak {text}" ;;
      espeak-ng)        SPEAK="espeak-ng {text}" ;;
      espeak)           SPEAK="espeak {text}" ;;
      say)              SPEAK="say {text}" ;;
    esac
    break
  fi
done
[ -n "$SPEAK" ] || { no "没有 TTS，说出来的话只会写进日志"; }

say "== 5. 平台特有的坑 =="
case "$PLATFORM" in
  termux)
    command -v termux-camera-photo >/dev/null 2>&1 || {
      no "缺 termux-api"
      hint "先在应用商店装 Termux:API 这个 App"
      hint "再执行 pkg install termux-api"
    }
    hint "相机要存储权限：termux-setup-storage"
    hint "手机后台会杀进程：termux-wake-lock（或 tmux 挂着）"
    ;;
  raspberry-pi)
    hint "Bookworm 之后 libcamera-still 改名 rpicam-still，两个都在就用新的"
    hint "舵机没有通用命令，按你的接线写脚本，再用 --servo 指过去"
    ;;
  macos)
    hint "第一次用相机会弹权限，允许终端访问摄像头"
    ;;
  *)
    hint "没有相机就是模拟模式：照样能跑，画面是生成的纯色图"
    ;;
esac

say "== 下一步 =="
say ""
say "先不接硬件，确认链路通（模拟相机）："
say "  python3 -m ppcat.cli device --interval 2 --cooldown 0 --turns 2"
say ""
say "接上硬件跑："
if [ -n "$CAMERA" ] && [ -n "$SPEAK" ]; then
  say "  python3 -m ppcat.cli device \\"
  say "    --camera '$CAMERA' \\"
  say "    --speak '$SPEAK' \\"
  say "    --interval 10 --cooldown 45"
else
  say "  （相机或说话缺一个，先按上面的提示补上；缺的部分会自动走模拟）"
fi
say ""
say "开机自启（Linux）："
say "  python3 -m ppcat.cli device --unit > /tmp/ppcat-device.service"
say "  sudo mv /tmp/ppcat-device.service /etc/systemd/system/"
say "  sudo systemctl enable --now ppcat-device"
