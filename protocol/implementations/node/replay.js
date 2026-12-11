#!/usr/bin/env node
// 一个与 Python 内核零共享代码的实现：只用 node 读同一份日志。
const fs = require('fs');
const events = fs.readFileSync(process.argv[process.argv.length - 1], 'utf8')
  .split('\n').filter(l => l.trim()).map(l => JSON.parse(l));

const known = new Set(['session.start','user.message','assistant.message','tool.result',
                       'effect','loop.end','compaction','retry','check.result','error']);
const kept = events.filter(e => known.has(e.kind));
const start = kept.find(e => e.kind === 'session.start');
const system = start ? (start.data.system || '') : '';

const results = {};
for (const e of kept) if (e.kind === 'tool.result') results[e.data.call_id] = e.data.content || '';

let messages = [];
if (system) messages.push({ role: 'system', content: system });
for (const e of kept) {
  if (e.kind === 'user.message') {
    messages.push({ role: 'user', content: e.data.text || '' });
  } else if (e.kind === 'assistant.message') {
    const calls = e.data.tool_calls || [];
    if (calls.some(c => !(c.id in results))) continue;   // 不完整的整轮扣下
    const text = e.data.text || '';
    const entry = { role: 'assistant', content: text };
    if (calls.length) {
      entry.tool_calls = calls.map(c => ({
        id: c.id, type: 'function',
        function: { name: c.name, arguments: JSON.stringify(c.arguments || {}) },
      }));
    }
    if (text || calls.length) messages.push(entry);
    for (const c of calls) messages.push({ role: 'tool', tool_call_id: c.id, content: results[c.id] });
  }
}

for (const e of kept) {
  if (e.kind !== 'compaction') continue;
  const covered = Number(e.data.covered_prefix || 0);
  if (!covered) continue;
  const head = (messages.length && messages[0].role === 'system') ? 1 : 0;
  if (messages.length < head + covered) continue;
  const keep = e.data.summary_message ? [e.data.summary_message] : [];
  messages = messages.slice(0, head).concat(keep, messages.slice(head + covered));
}

const answered = new Set(Object.keys(results));
const pending = [];
for (const e of kept) if (e.kind === 'assistant.message')
  for (const c of (e.data.tool_calls || [])) if (!answered.has(c.id)) pending.push(c);

let terminal = null;
for (const e of kept) if (e.kind === 'loop.end')
  terminal = { reason: e.data.reason, steps: e.data.steps ?? null, seq: e.seq };

const compactions = kept.filter(e => e.kind === 'compaction').map(e => ({
  seq: e.seq, covered_prefix: e.data.covered_prefix, has_summary: !!e.data.summary_message,
}));

// 两阶段副作用窗口：begin 在执行前，done 在返回后并带 result。
const effects = kept.filter(e => e.kind === 'effect').map(e => ({
  seq: e.seq, call_id: e.data.call_id, name: e.data.name, phase: e.data.phase,
  attempt: e.data.attempt ?? 1, has_result: !!e.data.result,
}));

console.log(JSON.stringify({
  protocol: 'agentlog/1', system, messages, pending,
  terminal, compactions, effects, events: kept.length,
}, null, 2));
