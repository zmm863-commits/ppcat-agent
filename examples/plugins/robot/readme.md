# robot

把 agent 接成一台会动的小机器人：说话、转头、听人讲话。

## 为什么

它是设备栈（`ppcat device`）的插件化版本。工具和技能在这里，硬件细节在
`ppcat/device.py`——插件外壳和内核保持距离，方便单独改。

## 安装

```bash
ppcat plugin add ./examples/plugins/robot
ppcat device --plugin robot --tts mimo
```

## 它做什么

- 工具 `speak(text, look_at?)`：说一句话，可选先转到某个角度
- 工具 `look(angle)`：只转头，不出声
- 工具 `wait(reason?)`：判断画面不值得反应时，什么都不做
- 技能 `robot-manners`：什么时候该开口、什么时候该闭嘴

## 副作用档

| 工具 | 档 | 为什么 |
|---|---|---|
| `speak` | `external` | 说出去了就是说出去了，重跑等于把同一句再说一遍 |
| `look` | `idempotent` | 同一个角度转两次，结果一样 |
| `wait` | `none` | 它什么都不做，重跑一次还是什么都不做 |

这是三个档最好的教学样本：同一件事的三个工具，三种正确答案。
