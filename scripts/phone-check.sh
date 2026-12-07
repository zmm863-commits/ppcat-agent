#!/data/data/com.termux/files/usr/bin/sh
# 泡泡猫 · 手机自检（v2）
#
# 「我说话它不理」只有三种原因，这个脚本一次分完：
#   ① 启动命令要的那把钥匙不在环境里   → 401 invalid_key（最常见）
#   ② 钥匙在，但没额度 / 名字不对      → 429 / 404
#   ③ 钥匙和接口都通，是声音那条路      → TTS 没装、麦克风没权限
#
# 用法：
#   cd ~/ppcat-agent
#   sh scripts/phone-check.sh

HERE=$(cd "$(dirname "$0")/.." && pwd)
cd "$HERE"

PORT=${PPCAT_PORT:-8790}
NEED=${PPCAT_KEY_ENV:-MIMO_API_KEY}

echo "== 1. 钥匙文件 =="
if [ -f .ppcat-key ]; then
    # shellcheck disable=SC1091
    . ./.ppcat-key
    echo "  .ppcat-key 有，里面声明的变量："
    sed -n 's/^[[:space:]]*export[[:space:]]\{1,\}\([A-Za-z_][A-Za-z0-9_]*\)=.*/    \1/p' .ppcat-key
else
    echo "  .ppcat-key 没有"
fi

echo
echo "== 2. 启动命令要的是 $NEED =="
eval "NEED_VALUE=\${$NEED}"
if [ -n "$NEED_VALUE" ]; then
    echo "  有，${#NEED_VALUE} 个字符"
else
    echo "  空 ← 这就是它不开口的原因"
    echo "  启动命令 --api-key-env $NEED，但这个变量没被赋值。"
    echo "  写一行进 .ppcat-key 就好："
    echo "    echo 'export $NEED=你的key' >> .ppcat-key"
fi

echo
echo "== 3. 哪把钥匙能开哪扇门 =="
probe() {  # probe <名字> <值> <地址>
    [ -z "$2" ] && return
    code=$(curl -s -o /tmp/ppcat-probe.json -w '%{http_code}' --max-time 12 \
        "$3/models" -H "Authorization: Bearer $2" 2>/dev/null)
    case "$code" in
        200) verdict="通" ;;
        401) verdict="钥匙不对" ;;
        403) verdict="没这个权限" ;;
        404) verdict="地址不对" ;;
        429) verdict="限流" ;;
        000) verdict="连不上" ;;
        *) verdict="见 /tmp/ppcat-probe.json" ;;
    esac
    echo "  $1 → $3  HTTP $code  $verdict"
    if [ "$code" = "200" ] && [ -f /tmp/ppcat-probe.json ]; then
        # 这把钥匙是通的，顺便把能用的模型报出来——省得再猜模型名。
        models=$(grep -o '"id"[[:space:]]*:[[:space:]]*"[^"]*"' /tmp/ppcat-probe.json 2>/dev/null \
            | head -8 | sed 's/.*"\([^"]*\)"$/\1/' | tr '\n' ' ')
        [ -n "$models" ] && echo "      可用模型：$models"
    fi
}

MIMO_BASE=${PPCAT_BASE_URL:-https://token-plan-cn.xiaomimimo.com/v1}
probe "MIMO_API_KEY"  "$MIMO_API_KEY"  "$MIMO_BASE"
probe "AGNES_API_KEY" "$AGNES_API_KEY" "https://api.agnes-ai.cn/v1"
probe "DEEPSEEK_API_KEY" "$DEEPSEEK_API_KEY" "https://api.deepseek.com/v1"
probe "OPENAI_API_KEY" "$OPENAI_API_KEY" "https://api.openai.com/v1"

echo
echo "== 4. 声音设备 =="
for cmd in termux-microphone-record termux-tts-speak termux-camera-photo; do
    if command -v "$cmd" >/dev/null 2>&1; then
        echo "  $cmd  有"
    else
        echo "  $cmd  没有 ← pkg install termux-api（还要装 Termux:API 这个 App）"
    fi
done

echo
echo "== 5. 它现在跑着没有 =="
STATE=$(curl -s --max-time 4 "http://127.0.0.1:$PORT/state" 2>/dev/null)
if [ -n "$STATE" ]; then
    echo "  在跑：$STATE"
    echo "  日志：http://127.0.0.1:$PORT/log"
else
    echo "  没在跑（$PORT 没人应答）"
fi

echo
echo "== 6. 上次日志里的错误 =="
if [ -f device.log ]; then
    if grep -q "401" device.log; then
        echo "  上次是 401（无效钥匙）"
        grep -m1 -o "HTTP 401[^\\\\]\{0,80\}" device.log | sed 's/^/  /'
    elif grep -q "429" device.log; then
        echo "  上次是 429（限流）"
    elif grep -q "speak(" device.log; then
        echo "  上次有 speak(，它开口过"
    else
        echo "  日志里没看到明显错误，最后几行："
        tail -6 device.log | sed 's/^/  /'
    fi
else
    echo "  没有 device.log"
fi
