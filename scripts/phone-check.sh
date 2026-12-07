#!/data/data/com.termux/files/usr/bin/sh
# 泡泡猫 · 手机自检
#
# 症状"我说话它不理"，无非三种原因，这个脚本一次分完：
#   ① 根本没接上模型（demo 模式，永远不会说话）
#   ② 接上了但 key 无效 / 没额度（401、429）
#   ③ 都没问题，是声音那条路（TTS 装没装、ASR 认不认）
#
# 用法：
#   cd ~/ppcat-agent
#   sh scripts/phone-check.sh

HERE=$(cd "$(dirname "$0")/.." && pwd)
cd "$HERE"

MODEL=${PPCAT_MODEL:-mimo-v2.6-flash}
BASE=${PPCAT_BASE_URL:-https://token-plan-cn.xiaomimimo.com/v1}
KEYENV=${PPCAT_KEY_ENV:-MIMO_API_KEY}
PORT=${PPCAT_PORT:-8790}

echo "== 1. 配置 =="
if [ -f .ppcat-key ]; then
    # shellcheck disable=SC1091
    . ./.ppcat-key
    echo "  .ppcat-key     有"
else
    echo "  .ppcat-key     没有 ← 少了它，key 就没进来"
fi

eval "KEY_VALUE=\${$KEYENV}"
if [ -n "$KEY_VALUE" ]; then
    echo "  $KEYENV  ${#KEY_VALUE} 个字符"
else
    echo "  $KEYENV  空 ← 要么没写 export，要么没 source"
fi

echo "  模型          $MODEL"
echo "  地址          $BASE"

echo
echo "== 2. 声音设备 =="
for cmd in termux-microphone-record termux-tts-speak termux-camera-photo; do
    if command -v "$cmd" >/dev/null 2>&1; then
        echo "  $cmd  有"
    else
        echo "  $cmd  没有 ← pkg install termux-api（还要装 Termux:API 这个 App）"
    fi
done

echo
echo "== 3. 模型接口（这一条最关键）=="
if [ -z "$KEY_VALUE" ]; then
    echo "  跳过：key 是空的"
else
    CODE=$(curl -s -o /tmp/ppcat-probe.json -w '%{http_code}' --max-time 25 \
        "$BASE/chat/completions" \
        -H "Authorization: Bearer $KEY_VALUE" \
        -H 'Content-Type: application/json' \
        -d "{\"model\":\"$MODEL\",\"messages\":[{\"role\":\"user\",\"content\":\"在吗\"}],\"max_tokens\":16}")
    echo "  HTTP $CODE"
    case "$CODE" in
        200) echo "  → 接口是通的，问题不在模型这一层" ;;
        401) echo "  → key 不对（多半是 .ppcat-key 里少写了 export，或者 key 复制不全）" ;;
        403) echo "  → key 没有这个模型的权限" ;;
        404) echo "  → 地址或模型名不对：$BASE / $MODEL" ;;
        429) echo "  → 限流。免费额度用完了，等一会儿，或者换一个模型/账号" ;;
        000) echo "  → 连不上：手机没网，或者这个地址在手机网络上不通" ;;
        *)   echo "  → 看下面的原始返回" ;;
    esac
    head -c 300 /tmp/ppcat-probe.json 2>/dev/null
    echo
fi

echo
echo "== 4. 它现在跑着没有 =="
STATE=$(curl -s --max-time 4 "http://127.0.0.1:$PORT/state" 2>/dev/null)
if [ -n "$STATE" ]; then
    echo "  在跑：$STATE"
    echo "  看日志：http://127.0.0.1:$PORT/log"
else
    echo "  没在跑（$PORT 没人应答）"
fi

echo
echo "== 5. 上次日志的最后几行 =="
if [ -f device.log ]; then
    tail -12 device.log
    echo
    if grep -q "429" device.log; then
        echo "  ↑ 里面有 429：限流"
    fi
    if grep -q "speak(" device.log; then
        echo "  ↑ 里面有 speak(：它开口过"
    fi
else
    echo "  没有 device.log（还没用脚本启动过？）"
fi
