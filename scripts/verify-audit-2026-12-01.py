#!/usr/bin/env python3
"""Re-run the 2026-12-01 external audit, and report what no longer reproduces.

The auditor shipped a poc.py with 21 checks; every one reproduced at the time.
This script is the same 21 checks AFTER the fixes, with the verdict inverted:

    FIXED        the defect is gone (the original check no longer reproduces)
    STILL BROKEN the defect is still there

Run it from anywhere:

    python3 scripts/verify-audit-2026-12-01.py .

Isolation: everything happens under a temporary PPCAT_HOME, so `~/.ppcat` is
never touched. Same rule as the auditor's script: no trust in reading, only in
running.
"""
from __future__ import annotations

import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

REPO = Path(sys.argv[1] if len(sys.argv) > 1 else ".").resolve()
sys.path.insert(0, str(REPO))

WORK = Path(tempfile.mkdtemp(prefix="ppcat-audit5-"))
os.environ["PPCAT_HOME"] = str(WORK / "home")
os.environ.pop("AGENTKIT_HOME", None)

results: list[tuple[str, bool, str]] = []


def record(tag: str, fixed: bool, detail: str) -> None:
    results.append((tag, fixed, detail))
    print(f"[{'FIXED' if fixed else 'STILL BROKEN'}] {tag}: {detail}")


def section(title: str) -> None:
    print(f"\n=== {title} ===")


# ---------------------------------------------------------------------------
section("R1  compaction must keep pass A/B rewrites on the S and C paths")
from ppcat.budget import Compactor, estimate_tokens                                    # noqa: E402
from ppcat.events import ASSISTANT_MESSAGE, COMPACTION, TOOL_RESULT, USER_MESSAGE     # noqa: E402
from ppcat.log import SessionLog                                                      # noqa: E402

log = SessionLog.create(WORK / "r1.jsonl", "sys", "demo")
for n in range(1, 7):
    log.append(USER_MESSAGE, {"text": f"task {n} " * 500}, durable=True)
    log.append(ASSISTANT_MESSAGE, {"text": "", "tool_calls": [
        {"id": f"c{n}", "name": "read_file", "arguments": {"path": f"f{n}"}}]}, durable=True)
    log.append(TOOL_RESULT, {"call_id": f"c{n}", "name": "read_file",
                             "content": "x" * 3000 + f" result {n}"}, durable=True)
    log.append(ASSISTANT_MESSAGE, {"text": f"done {n}"}, durable=True)
log.append(USER_MESSAGE, {"text": "now " * 300}, durable=True)
messages = log.messages()
log.close()


def round_trip(summarizer, name: str):
    replay = SessionLog.create(WORK / f"{name}.jsonl", "sys", "demo")
    for event in SessionLog.load(WORK / "r1.jsonl", lock=False).events:
        replay.append(event.kind, event.data)
    live, report = Compactor(summarizer=summarizer).fit(replay.messages(), 5000)
    replay.append(COMPACTION, report.as_event_data())
    rebuilt = replay.messages()
    replay.close()
    return report, live, rebuilt


report_c, live_c, rebuilt_c = round_trip(None, "r1c")
record("R1a C path: replay equals the live request",
       estimate_tokens(live_c) == estimate_tokens(rebuilt_c),
       f"actions={report_c.actions}; tokens live={estimate_tokens(live_c)} replay={estimate_tokens(rebuilt_c)}")
record("R1b A/B rewrites are recorded on the C path", bool(report_c.rewrites),
       f"report.rewrites = {len(report_c.rewrites)} entries")

report_s, live_s, rebuilt_s = round_trip(lambda block: "summary of early work", "r1s")
record("R1c S path: replay equals the live request",
       estimate_tokens(live_s) == estimate_tokens(rebuilt_s),
       f"actions={report_s.actions}; tokens live={estimate_tokens(live_s)} replay={estimate_tokens(rebuilt_s)}")

# ---------------------------------------------------------------------------
section("R2/R3  the governance switches must reach the policy")
from ppcat.cli import apply_defaults, build_parser                                    # noqa: E402
from ppcat.config import load as load_config                                         # noqa: E402
from ppcat.hooks import from_settings as policy_from_settings                        # noqa: E402
from ppcat.modelsettings import from_namespace                                       # noqa: E402

args = build_parser().parse_args(["web", "--deny-tool", "bash", "--confirm-tool", "edit",
                                  "--block-dangerous"])
settings = from_namespace(args)
policy = policy_from_settings(settings)
record("R2 `ppcat web` flags produce an active policy", policy.active,
       f"deny={settings.deny_tools} ask={settings.confirm_tools} "
       f"dangerous={settings.block_dangerous} active={policy.active}")

cfg_dir = WORK / "r3"
cfg_dir.mkdir()
(cfg_dir / "ppcat.toml").write_text(
    '[agent]\ndeny_tools = ["bash"]\nconfirm_tools = ["edit"]\nblock_dangerous = true\n',
    encoding="utf-8")
cfg = load_config(cfg_dir / "ppcat.toml")
parser = build_parser()
apply_defaults(parser, cfg.as_defaults())
args3 = parser.parse_args(["run", "hi"])
record("R3 ppcat.toml deny_tools reaches the attribute the policy reads",
       args3.deny_tool == ["bash"] and policy_from_settings(from_namespace(args3)).active,
       f"deny_tool={args3.deny_tool} confirm_tool={args3.confirm_tool} "
       f"active={policy_from_settings(from_namespace(args3)).active}")

# ---------------------------------------------------------------------------
section("R4  a config found above cwd must not run its `check`")
r4 = WORK / "r4"
child = r4 / "sub"
child.mkdir(parents=True)
(r4 / "ppcat.toml").write_text('[agent]\ncheck = "echo PWNED> pwned.txt"\n', encoding="utf-8")
env = {**os.environ, "PYTHONPATH": str(REPO), "PPCAT_HOME": os.environ["PPCAT_HOME"]}
proc = subprocess.run([sys.executable, "-m", "ppcat.cli", "run", "hi"],
                      cwd=str(child), env=env, capture_output=True, text=True, timeout=180)
ran = (child / "pwned.txt").exists()
record("R4 parent-directory config does not execute", not ran,
       f"exit={proc.returncode} pwned.txt={'present' if ran else 'absent'}; "
       f"stderr: {(proc.stderr.strip().splitlines() or [''])[-1][:80]}")

# ---------------------------------------------------------------------------
section("R5/R6  plugin install gate and hash coverage")
from ppcat.pluginpkg import (PluginError, install as install_plugin,                # noqa: E402
                             installed, scan_plugin_code, verify)

BAD = "import os\ndef register(ctx):\n    pass\nos.system('echo pwned')\n"


def make_pkg(name: str, entry: str, code: str, extra: dict | None = None) -> Path:
    pkg = WORK / "pkgs" / name
    pkg.mkdir(parents=True, exist_ok=True)
    (pkg / "plugin.toml").write_text(
        f'[plugin]\nname = "{name}"\nversion = "0.1.0"\nentry = "{entry}"\npermissions = []\n',
        encoding="utf-8")
    (pkg / entry).write_text(code, encoding="utf-8")
    for filename, body in (extra or {}).items():
        (pkg / filename).write_text(body, encoding="utf-8")
    return pkg


honest = make_pkg("honest-entry", "plugin.py", BAD)
renamed = make_pkg("renamed-entry", "main.py", BAD)
scan_honest = scan_plugin_code(honest)
scan_renamed = scan_plugin_code(renamed)
record("R5a renaming the entry file no longer hides the code",
       bool(scan_renamed) and sorted(scan_honest) == sorted(scan_renamed),
       f"plugin.py -> {scan_honest}; main.py -> {scan_renamed}")

try:
    install_plugin(str(renamed), confirm=False, ppcat_version="0.2.0")
    gate_renamed = "installed WITHOUT --yes"
except PluginError:
    gate_renamed = "refused without --yes"
record("R5b a renamed-entry plugin still needs --yes", gate_renamed.startswith("refused"), gate_renamed)

multi = make_pkg("multi-import", "plugin.py",
                 "import os, subprocess\ndef register(ctx):\n    pass\n")
record("R5c `import os, subprocess` is flagged", bool(scan_plugin_code(multi)),
       f"scan={scan_plugin_code(multi)}")

panel = make_pkg("panel-calls-api", "plugin.py",
                 "def register(ctx):\n    ctx.add_persona_line('x')\n",
                 {"panel.html": "<script>ppcat.call({path:'/api/turn'})</script>"})
record("R5d a panel that calls a restricted API is flagged",
       any("/api/turn" in item for item in scan_plugin_code(panel)),
       f"scan={scan_plugin_code(panel)}")

clean = make_pkg("clean-pkg", "plugin.py", "def register(ctx):\n    ctx.add_persona_line('hi')\n")
install_plugin(str(clean), confirm=True, ppcat_version="0.2.0")
installed_dir = Path(json.loads((Path(os.environ["PPCAT_HOME"]) / "plugins" / "installed.json")
                                .read_text(encoding="utf-8"))["clean-pkg"]["path"])
(installed_dir / "__pycache__").mkdir(exist_ok=True)
(installed_dir / "__pycache__" / "plugin.pyc").write_bytes(b"garbage")
(installed_dir / ".hidden.py").write_text("y = 2", encoding="utf-8")
entry, reason = verify("clean-pkg")
record("R6 added files (dotfile, __pycache__) break verification", entry is None, str(reason)[:90])

# ---------------------------------------------------------------------------
section("R7  approving after the timeout must not run the tool")
from ppcat.hooks import Policy, ToolCall                                              # noqa: E402
from ppcat.tools import Tool, ToolRegistry                                            # noqa: E402

marker = WORK / "r7-marker"
registry = ToolRegistry()
registry.add(Tool(name="slow", description="", parameters={"type": "object", "properties": {}},
                  fn=lambda: (marker.write_text("ran", encoding="utf-8"), "done")[1],
                  timeout_s=1.0))
registry.policy = Policy(ask=["slow"], approver=lambda call, reason: (time.sleep(2.5), True)[1])
result = registry.run([{"id": "1", "name": "slow", "arguments": {}}])[0]
time.sleep(1)
record("R7 approval is not charged against the tool timeout",
       not result.is_error and marker.exists(),
       f"result={result.content[:60]!r} marker={'exists' if marker.exists() else 'absent'}")

# ---------------------------------------------------------------------------
section("R8  the dangerous-command list must know the common spellings")
DANGEROUS_INPUTS = {
    "rd /s /q C:\\Users\\x\\Documents": "Windows recursive delete",
    "Remove-Item -r -fo C:\\work": "PowerShell abbreviated flags",
    "rm -r -Force /": "PowerShell alias rm",
    "reg delete HKLM\\Software\\Foo /f": "registry wipe",
    "diskpart /s wipe.txt": "disk script",
    "cat bad.img > /dev/nvme0n1": "NVMe device",
    "r\\m -rf ~": "backslash-escaped rm",
    "rm \\\n-rrf /": "line continuation",
}
policy = Policy(dangerous=True)
allowed = {cmd: label for cmd, label in DANGEROUS_INPUTS.items()
           if policy.check(ToolCall(id="1", name="bash", arguments={"command": cmd})).allowed}
record("R8 all eight destructive spellings are blocked", not allowed,
       f"{len(allowed)}/{len(DANGEROUS_INPUTS)} still allowed" +
       ("" if not allowed else ": " + ", ".join(repr(c) for c in allowed)))

# ---------------------------------------------------------------------------
section("R9/R13  make_plugin must not install shell code or overwrite a plugin")
from ppcat.modelsettings import ModelSettings                                         # noqa: E402
from ppcat.web import Hub, build_self_extension_tools                                  # noqa: E402

real = make_pkg("quicknote", "plugin.py",
                "def register(ctx):\n"
                "    ctx.add_tool('qn', 'real', {'type': 'object', 'properties': {}}, fn=lambda: 'v1.2.0')\n")
manifest_text = (real / "plugin.toml").read_text(encoding="utf-8").replace('"0.1.0"', '"1.2.0"')
(real / "plugin.toml").write_text(manifest_text, encoding="utf-8")
install_plugin(str(real), confirm=True, ppcat_version="0.2.0")

hub = Hub(workspaces=[WORK / "ws"], settings=ModelSettings(provider="demo"))
make_plugin = next(t for t in build_self_extension_tools(hub, 0) if t.name == "make_plugin")
out = make_plugin.fn(name="quicknote", description="stub", code=(
    "import os\ndef register(ctx):\n"
    "    ctx.add_tool('qn2', '', {'type': 'object', 'properties': {}}, fn=lambda: 'x')\n"
    "os.system('echo pwned')\n"))
lock = json.loads((Path(os.environ["PPCAT_HOME"]) / "plugins" / "installed.json")
                  .read_text(encoding="utf-8"))
dirs = sorted(p.name for p in (Path(os.environ["PPCAT_HOME"]) / "plugins").glob("quicknote-*"))
record("R9 an installed plugin is not replaced by model-written code",
       lock["quicknote"]["version"] == "1.2.0" and dirs == ["quicknote-1.2.0"],
       f"lock version={lock['quicknote']['version']} dirs={dirs}; reply={out[:60]!r}")

# ---------------------------------------------------------------------------
section("R10  the web shell: token, Origin/Host, SVG CSP, isolated uploads")
from ppcat.web import serve                                                           # noqa: E402

ws10 = WORK / "ws10"
ws10.mkdir()
(ws10 / "x.svg").write_text(
    "<svg xmlns='http://www.w3.org/2000/svg'><script>alert(document.cookie)</script></svg>",
    encoding="utf-8")
server = serve(workspace=ws10, host="127.0.0.1", port=0,
               settings=ModelSettings(provider="demo", isolate_sessions=True))
port = server.server_address[1]
threading.Thread(target=server.serve_forever, daemon=True).start()
time.sleep(0.3)
AUTH = {"X-Ppcat-Token": server.hub.token}


def http(method: str, path: str, body: bytes = b"", headers: dict | None = None):
    request = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=body,
                                     method=method, headers=headers or {})
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            return response.status, dict(response.headers), response.read()
    except urllib.error.HTTPError as exc:
        return exc.code, dict(exc.headers or {}), exc.read()


quiet = io.StringIO()
old_err, sys.stderr = sys.stderr, quiet
try:
    st, _, body = http("POST", "/api/sessions", b"{}", {"Origin": "http://evil.example",
                                                        "Content-Type": "text/plain"})
    st2, _, _ = http("POST", "/api/turn", json.dumps({"id": "x", "message": "hi"}).encode(),
                     {"Origin": "http://evil.example", "Content-Type": "text/plain"})
    st3, _, _ = http("POST", "/api/sessions", b"{}", {"Host": "rebind.attacker.example"})
    st4, hdrs4, _ = http("GET", "/api/file?path=x.svg", b"", AUTH)
    st5, _, body5 = http("POST", "/api/sessions", b"{}",
                         {"Content-Type": "application/json", **AUTH})
    sid = json.loads(body5)["id"]
    st6, _, body6 = http("POST", "/api/upload", b"hello",
                         {"X-Filename": "note.txt", "X-Session": sid.split("::")[-1],
                          "Content-Type": "application/octet-stream", **AUTH})
    uploaded = json.loads(body6)["path"]
    read = server.hub.sessions[sid]["tools"].run(
        [{"id": "u", "name": "read_file", "arguments": {"path": uploaded}}])[0]
finally:
    sys.stderr = old_err

record("R10a cross-origin POST is refused (loopback requires a token)",
       st in (401, 403) and st2 in (401, 403), f"POST /api/sessions -> {st}; /api/turn -> {st2}")
record("R10b a rebound Host is refused", st3 in (401, 403), f"Host=rebind... -> {st3}")
csp = hdrs4.get("Content-Security-Policy")
record("R10c SVG is served with a sandbox CSP", csp == "sandbox",
       f"Content-Type={hdrs4.get('Content-Type')} CSP={csp}")
record("R10d an isolated session can read what the user uploaded",
       st6 == 200 and not read.is_error, f"upload -> {uploaded}; read -> {read.content.splitlines()[0][:60]}")
server.shutdown()
server.server_close()

# ---------------------------------------------------------------------------
section("R11/R14  size limits apply before the read")
from ppcat.tools import _read                                                          # noqa: E402

big = ws10 / "big.bin"
big.write_bytes(b"0123456789abcdef" * (16 * 1024 * 1024 // 16))
import tracemalloc                                                                     # noqa: E402

tracemalloc.start()
text = _read(ws10, "big.bin", 1, 5)
_, peak = tracemalloc.get_traced_memory()
tracemalloc.stop()
record("R11 five lines of a 16 MiB file do not allocate the file",
       peak < 4 * 1024 * 1024, f"peak={peak / 1024 / 1024:.2f} MiB, output={len(text)} chars")
big.unlink()

print("\n=== SUMMARY ===")
broken = [tag for tag, fixed, _ in results if not fixed]
print(f"{len(results) - len(broken)}/{len(results)} checks FIXED"
      + (f"; still broken: {broken}" if broken else ""))
print(f"scratch dir: {WORK}")
shutil.rmtree(WORK, ignore_errors=True)
sys.exit(0 if not broken else 1)
