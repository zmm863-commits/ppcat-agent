#!/data/data/com.termux/files/usr/bin/sh
# 泡泡猫 · 试嗓子
#
# 目的只有一个：在这个手机上，现在这把钥匙到底能不能让 MiMo TTS 出声。
# 三个候选门逐个试，谁通就放谁合成的那句给你听。
#
#   cd ~/ppcat-agent
#   sh scripts/phone-tts-test.sh

HERE=$(cd "$(dirname "$0")/.." && pwd)
cd "$HERE" || exit 1

if [ -f .ppcat-key ]; then
    # shellcheck disable=SC1091
    . ./.ppcat-key
fi

python3 - <<'PY'
import os, sys, tempfile
from pathlib import Path
sys.path.insert(0, ".")
from ppcat import tts

candidates = [
    ("小米直连", "https://api.xiaomimimo.com/v1", "MIMO_API_KEY"),
    ("小米 tp",  "https://token-plan-cn.xiaomimimo.com/v1", "XIAOMI_TOKEN_PLAN_CN_API_KEY"),
    ("小米 tp1", "https://token-plan-cn.xiaomimimo.com/v1", "MIMO_API_KEY"),
]

text = "你好，我是泡泡猫。这是我的新嗓子。"
ok_wav = None
ok_name = ""

print("== 逐个门试 ==")
for label, url, keyenv in candidates:
    key = os.environ.get(keyenv, "").strip()
    if not key:
        print(f"  {label:<10} 跳过：{keyenv} 是空的")
        continue
    engine = tts.MiMoTTS(
        api_url=url, api_key_env=keyenv, voice="冰糖",
        player="true {file}", workdir=Path(tempfile.mkdtemp()),
    )
    try:
        wav = engine.synthesize(text)
    except Exception as exc:
        print(f"  {label:<10} 不行：{type(exc).__name__}: {str(exc)[:110]}")
        continue
    size = wav.stat().st_size
    print(f"  {label:<10} 通了：{size} 字节 · {engine.duration(wav):.1f} 秒")
    if ok_wav is None:
        ok_wav, ok_name = wav, label

print()
if ok_wav is None:
    print("三条门都不通。")
    print("  · 如果全是 401 → 钥匙本身不能用在这个地址")
    print("  · 如果全跳过   → .ppcat-key 里没有对应变量")
    print("  · 如果超时     → 手机到那个域名不通")
    raise SystemExit(1)

print(f"== 放一段给你听（{ok_name}）==")
player = tts.detect_player()
print(f"  播放器：{player or '没找到'}")
if not player:
    print(f"  wav 在这里：{ok_wav}")
    print("  装一个：pkg install mpv   （或者 pkg install ffmpeg 用 ffplay）")
    raise SystemExit(1)

import subprocess
r = subprocess.run(player.replace("{file}", str(ok_wav)), shell=True,
                   capture_output=True, text=True, timeout=120)
print("  出声了" if r.returncode == 0 else f"  播放器返回 {r.returncode}：{(r.stderr or r.stdout)[:150]}")
PY
