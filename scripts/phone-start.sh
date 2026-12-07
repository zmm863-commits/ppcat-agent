#!/data/data/com.termux/files/usr/bin/sh
# 泡泡猫 · 手机一键启动
#
# 为什么要有这个脚本：手工敲启动命令时最容易漏 `--provider`、`--base-url`、
# `--model`、`--api-key-env` —— 漏了不会报错，只会悄悄退回演示模式，
# 表现就是"我说话它不理"。这三个参数少一个都等于没接模型。
#
# 用法：
#   cd ~/ppcat-agent
#   sh scripts/phone-start.sh
#
# 想换模型就带环境变量：
#   PPCAT_MODEL=mimo-v2.6-pro sh scripts/phone-start.sh

set -e

HERE=$(cd "$(dirname "$0")/.." && pwd)
cd "$HERE"

if [ ! -f .ppcat-key ]; then
    echo "缺 ~/ppcat-agent/.ppcat-key"
    echo "写一行：echo 'export MIMO_API_KEY=你的key' > .ppcat-key"
    exit 1
fi

# shellcheck disable=SC1091
. ./.ppcat-key

MODEL=${PPCAT_MODEL:-mimo-v2.6-flash}
BASE=${PPCAT_BASE_URL:-https://token-plan-cn.xiaomimimo.com/v1}
KEYENV=${PPCAT_KEY_ENV:-MIMO_API_KEY}
PORT=${PPCAT_PORT:-8790}

# 关键检查：key 真的进了环境变量吗？
# `.ppcat-key` 里少写 export 时，echo 得出来但子进程读不到，症状是 HTTP 401。
eval "KEY_VALUE=\${$KEYENV}"
if [ -z "$KEY_VALUE" ]; then
    echo "环境变量 $KEYENV 是空的——接下去它会 401，一句话也说不出来。"
    echo "先别启动。看看 .ppcat-key 里到底声明了什么："
    echo
    sed -n 's/^[[:space:]]*export[[:space:]]\{1,\}\([A-Za-z_][A-Za-z0-9_]*\)=.*/  \1/p' .ppcat-key
    echo
    echo "上面没有 $KEYENV 的话，补一行："
    echo "  echo 'export $KEYENV=你的key' >> .ppcat-key"
    echo
    echo "有别的钥匙并且知道对应的地址，也可以直接指定："
    echo "  PPCAT_KEY_ENV=某变量 PPCAT_BASE_URL=某地址 PPCAT_MODEL=某模型 sh scripts/phone-start.sh"
    exit 1
fi

echo "模型 $MODEL @ $BASE"
echo "key  ${#KEY_VALUE} 个字符（只报长度，不打印内容）"

pkill -f "ppcat.cli device" 2>/dev/null || true
sleep 2

# 嗓子跟脑子走同一扇门：模型用哪个网关，TTS 就用哪个网关。
# --tts 没钥匙时会自己退回 --speak，所以这里开着它是安全的。
nohup python3 -m ppcat.cli device \
    --provider openai \
    --base-url "$BASE" \
    --model "$MODEL" \
    --api-key-env "$KEYENV" \
    --tts "${PPCAT_TTS:-mimo}" \
    --tts-api-url "${PPCAT_TTS_API_URL:-$BASE}" \
    --tts-key-env "${PPCAT_TTS_KEY_ENV:-$KEYENV}" \
    --tts-voice "${PPCAT_TTS_VOICE:-冰糖}" \
    --face-port "$PORT" \
    --interval "${PPCAT_INTERVAL:-8}" \
    --cooldown "${PPCAT_COOLDOWN:-20}" \
    > device.log 2>&1 &

echo "启动中…"
sleep 6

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
