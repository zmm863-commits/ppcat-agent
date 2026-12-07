#!/data/data/com.termux/files/usr/bin/sh
# 泡泡猫 · 手机一键启动
#
# 为什么要有这个脚本：手工敲启动命令时最容易漏 `--provider`、`--base-url`、
# `--model`、`--api-key-env` —— 漏了不会报错，只会悄悄退回 demo（不会说话），
# 或者带着一把不对的钥匙去请求（401，一个字也说不出来）。
#
# 用法：
#   cd ~/ppcat-agent
#   sh scripts/phone-start.sh
#
# 两个网关实测（2026-12-07）：
#   token-plan-cn.xiaomimimo.com + XIAOMI_TOKEN_PLAN_CN_API_KEY → 聊天通、TTS 通
#   api.xiaomimimo.com         + MIMO_API_KEY                   → 聊天 402（余额），TTS 通
# 所以：聊天用前者；TTS 用后者（免费）。两把钥匙都有时，脚本自己分开用。

set -e

HERE=$(cd "$(dirname "$0")/.." && pwd)
cd "$HERE"

if [ ! -f .ppcat-key ]; then
    echo "缺 ~/ppcat-agent/.ppcat-key"
    echo "写进去：export XIAOMI_TOKEN_PLAN_CN_API_KEY=你的key"
    exit 1
fi

# shellcheck disable=SC1091
. ./.ppcat-key

# —— 聊天用哪扇门 ——
if [ -n "${PPCAT_KEY_ENV:-}" ]; then
    KEYENV=$PPCAT_KEY_ENV
elif [ -n "${XIAOMI_TOKEN_PLAN_CN_API_KEY:-}" ]; then
    KEYENV=XIAOMI_TOKEN_PLAN_CN_API_KEY
elif [ -n "${MIMO_API_KEY:-}" ]; then
    KEYENV=MIMO_API_KEY
else
    KEYENV=XIAOMI_TOKEN_PLAN_CN_API_KEY
fi

if [ -n "${PPCAT_BASE_URL:-}" ]; then
    BASE=$PPCAT_BASE_URL
elif [ "$KEYENV" = "XIAOMI_TOKEN_PLAN_CN_API_KEY" ]; then
    BASE=https://token-plan-cn.xiaomimimo.com/v1
else
    BASE=https://api.xiaomimimo.com/v1
fi

MODEL=${PPCAT_MODEL:-mimo-v2.6-flash}
PORT=${PPCAT_PORT:-8790}

eval "KEY_VALUE=\${$KEYENV}"
if [ -z "$KEY_VALUE" ]; then
    echo "环境变量 $KEYENV 是空的——接下去它会 401，一句话也说不出来。"
    echo ".ppcat-key 里现在声明了："
    sed -n 's/^[[:space:]]*export[[:space:]]\{1,\}\([A-Za-z_][A-Za-z0-9_]*\)=.*/  \1/p' .ppcat-key
    echo "补一行：echo 'export $KEYENV=你的key' >> .ppcat-key"
    exit 1
fi

# —— 嗓子用哪扇门 ——
# TTS 在直连网关上免费；没有直连钥匙就跟聊天共用一把，也不拦启动。
if [ -n "${PPCAT_TTS_KEY_ENV:-}" ]; then
    TTS_KEY=$PPCAT_TTS_KEY_ENV
elif [ -n "${MIMO_API_KEY:-}" ]; then
    TTS_KEY=MIMO_API_KEY
else
    TTS_KEY=$KEYENV
fi
if [ -n "${PPCAT_TTS_API_URL:-}" ]; then
    TTS_BASE=$PPCAT_TTS_API_URL
elif [ "$TTS_KEY" = "MIMO_API_KEY" ]; then
    TTS_BASE=https://api.xiaomimimo.com/v1
else
    TTS_BASE=$BASE
fi

echo "脑子 $MODEL @ $BASE（$KEYENV）"
echo "嗓子 mimo-v2.5-tts @ $TTS_BASE（$TTS_KEY）"
echo "key  ${#KEY_VALUE} 个字符（只报长度，不打印内容）"

pkill -f "ppcat.cli device" 2>/dev/null || true
sleep 2

nohup python3 -m ppcat.cli device \
    --provider openai \
    --base-url "$BASE" \
    --model "$MODEL" \
    --api-key-env "$KEYENV" \
    --tts "${PPCAT_TTS:-mimo}" \
    --tts-api-url "$TTS_BASE" \
    --tts-key-env "$TTS_KEY" \
    --tts-voice "${PPCAT_TTS_VOICE:-冰糖}" \
    --face-port "$PORT" \
    --interval "${PPCAT_INTERVAL:-8}" \
    --cooldown "${PPCAT_COOLDOWN:-20}" \
    > device.log 2>&1 &

echo "启动中…"
sleep 8

if curl -s --max-time 4 "http://127.0.0.1:$PORT/state" | grep -q '"seen"'; then
    echo "起来了。"
    echo "  看它在干什么：http://127.0.0.1:$PORT/log"
    echo "  看它看到什么：http://127.0.0.1:$PORT/frame"
    echo "  脸：          http://127.0.0.1:$PORT/"
else
    echo "没起来，最后几行日志："
    tail -15 device.log
    exit 1
fi
