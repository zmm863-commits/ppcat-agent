# Node 参考移植

与 Python 内核**零共享代码**，只按 `protocol/README.md` 读日志。

```bash
node replay.js ../../fixtures/02_tool_roundtrip.jsonl
python3 ../../conformance.py --cmd "node $(pwd)/replay.js"
```

它的存在是为了证明协议真的语言无关。写它的过程中发现规范漏了一条
（`tool_calls[].function.arguments` 的序列化差异），那条已补进规范第 2 节，
套件也改成比较语义而不是字节。
