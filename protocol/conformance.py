"""agentlog conformance runner: does YOUR implementation read the log the same way?

This is the whole point of the protocol. The kernel written in Python is one
implementation; the test is whether another one -- C, Rust, MicroPython, Go --
produces the same canonical output for the same session log.

    python3 protocol/conformance.py                      # check the reference
    python3 protocol/conformance.py --cmd "my-agent replay"
    python3 protocol/conformance.py --cmd "./build/replay --json"

An implementation under test must:

  * accept a log path as the last argument,
  * print ONE JSON object on stdout with keys:
        protocol, system, messages, pending, terminal, compactions
  * exit 0 on success.

`events` is compared too; it is the count of events it understood.
"""
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
FIXTURES = HERE / "fixtures"
SCHEMA = HERE / "event.schema.json"


def reference(log_path: Path) -> dict:
    """The bundled reference implementation.

    Self-contained on purpose: this repository must be runnable with nothing but
    a Python interpreter, no parent project and no pip install.
    """
    import importlib.util

    target = HERE / "reference" / "agentlog_ref.py"
    spec = importlib.util.spec_from_file_location("agentlog_ref", target)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module.describe(log_path)


def run_command(command: str, log_path: Path) -> dict:
    proc = subprocess.run(
        f"{command} {log_path}",
        shell=True,
        capture_output=True,
        text=True,
        timeout=120,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"exit={proc.returncode}: {proc.stderr.strip()[:400]}")
    text = proc.stdout.strip()
    if not text:
        raise RuntimeError("produced no output")
    return json.loads(text)


def normalise(message: dict) -> dict:
    """Compare meaning, not bytes.

    `tool_calls[].function.arguments` is a JSON-encoded string, and every
    language serialises it with different whitespace: Python gives
    {"path": "."}, JavaScript gives {"path":"."}. Both are correct payloads for
    a provider, so the conformance suite compares the decoded value. Writing
    this down was the first thing the suite caught.
    """
    out = dict(message)
    calls = out.get("tool_calls")
    if calls:
        normalised = []
        for call in calls:
            call = dict(call)
            fn = dict(call.get("function") or {})
            raw = fn.get("arguments")
            if isinstance(raw, str):
                try:
                    fn["arguments"] = json.loads(raw)
                except json.JSONDecodeError:
                    pass
            call["function"] = fn
            normalised.append(call)
        out["tool_calls"] = normalised
    return out


def compare(expected: dict, actual: dict) -> list[str]:
    """Every difference, not just the first -- one run should tell you all."""
    problems: list[str] = []
    if expected.get("protocol") != actual.get("protocol"):
        problems.append(
            f"protocol version: expected {expected.get('protocol')!r}, got {actual.get('protocol')!r}"
        )
    if expected.get("system") != actual.get("system"):
        problems.append(f"system prompt differs: {actual.get('system')!r}")

    exp_msgs = expected.get("messages") or []
    act_msgs = actual.get("messages") or []
    if len(exp_msgs) != len(act_msgs):
        problems.append(f"message count: expected {len(exp_msgs)}, got {len(act_msgs)}")
    for i, (exp, act) in enumerate(zip(exp_msgs, act_msgs)):
        exp, act = normalise(exp), normalise(act)
        if exp != act:
            problems.append(f"message[{i}] differs:\n    expected {json.dumps(exp, ensure_ascii=False)}\n    got      {json.dumps(act, ensure_ascii=False)}")

    exp_pending = [c.get("id") for c in (expected.get("pending") or [])]
    act_pending = [c.get("id") for c in (actual.get("pending") or [])]
    if exp_pending != act_pending:
        problems.append(f"pending calls: expected {exp_pending}, got {act_pending}")

    exp_term = (expected.get("terminal") or {}).get("reason")
    act_term = (actual.get("terminal") or {}).get("reason")
    if exp_term != act_term:
        problems.append(f"terminal reason: expected {exp_term!r}, got {act_term!r}")

    # `effects` is optional in the expected file: a fixture written before 1.1.0
    # has no key, and an implementation that does not know the kind must not be
    # failed for a field it was never asked about.
    if "effects" in expected:
        exp_effects = expected.get("effects") or []
        act_effects = actual.get("effects") or []
        if len(exp_effects) != len(act_effects):
            problems.append(
                f"effect count: expected {len(exp_effects)}, got {len(act_effects)}"
            )
        for i, (exp, act) in enumerate(zip(exp_effects, act_effects)):
            if exp != act:
                problems.append(
                    f"effects[{i}] differs:\n    expected {json.dumps(exp, ensure_ascii=False)}"
                    f"\n    got      {json.dumps(act, ensure_ascii=False)}"
                )

    if expected.get("events") != actual.get("events"):
        problems.append(f"event count: expected {expected.get('events')}, got {actual.get('events')}")
    return problems


def check_schema() -> list[str]:
    """Validate every fixture event against `event.schema.json`.

    Deliberately not a general JSON-Schema engine: it implements what this
    schema uses (per-kind `required`, and the one conditional rule -- `done`
    must carry `result`). Pulling in a validator would break the "no pip
    install" promise the protocol makes to implementers.
    """
    if not SCHEMA.is_file():
        return ["event.schema.json is missing"]
    schema = json.loads(SCHEMA.read_text(encoding="utf-8"))
    problems: list[str] = []

    for log_path in sorted(FIXTURES.glob("*.jsonl")):
        for number, line in enumerate(log_path.read_text(encoding="utf-8").splitlines(), 1):
            if not line.strip():
                continue
            try:
                event = json.loads(line)
            except json.JSONDecodeError as exc:
                problems.append(f"{log_path.name}:{number}: not JSON ({exc})")
                continue
            for key in schema.get("required", []):
                if key not in event:
                    problems.append(f"{log_path.name}:{number}: missing {key}")
            if not isinstance(event.get("seq"), int):
                problems.append(f"{log_path.name}:{number}: seq is not an integer")
            for branch in schema.get("allOf", []):
                kind = (branch.get("if", {}).get("properties", {})
                        .get("kind", {}).get("const"))
                if event.get("kind") != kind:
                    continue
                data = event.get("data") or {}
                spec = (branch.get("then", {}).get("properties", {})
                        .get("data", {}))
                for key in spec.get("required", []):
                    if key not in data:
                        problems.append(
                            f"{log_path.name}:{number}: {kind} is missing data.{key}"
                        )
                for sub in spec.get("allOf", []):
                    phase = (sub.get("if", {}).get("properties", {})
                             .get("phase", {}).get("const"))
                    if data.get("phase") == phase:
                        for key in sub.get("then", {}).get("required", []):
                            if key not in data:
                                problems.append(
                                    f"{log_path.name}:{number}: {kind} phase={phase} "
                                    f"must carry data.{key}"
                                )
    return problems


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="agentlog protocol conformance")
    parser.add_argument("--cmd", default=None, help="implementation under test (default: bundled reference)")
    parser.add_argument("--only", default=None, help="run one fixture by name")
    parser.add_argument("--verbose", "-v", action="store_true")
    args = parser.parse_args(argv)

    # Every fixture must also be a valid event stream. Without this the suite
    # would happily freeze a fixture that the schema forbids -- and the schema is
    # what an implementer reads first.
    schema_problems = check_schema()
    for problem in schema_problems:
        print(f"FAIL schema: {problem}")

    fixtures = sorted(FIXTURES.glob("*.jsonl"))
    if args.only:
        fixtures = [f for f in fixtures if args.only in f.name]
    if not fixtures:
        print("no fixtures found", file=sys.stderr)
        return 2

    passed = 0
    failed = 0
    for log_path in fixtures:
        expected_path = log_path.with_suffix(".expected.json")
        if not expected_path.is_file():
            print(f"SKIP {log_path.name}: no expected file")
            continue
        expected = json.loads(expected_path.read_text(encoding="utf-8"))
        try:
            actual = run_command(args.cmd, log_path) if args.cmd else reference(log_path)
        except Exception as exc:  # noqa: BLE001 - report and keep going
            print(f"FAIL {log_path.name}: {exc}")
            failed += 1
            continue
        problems = compare(expected, actual)
        if problems:
            failed += 1
            print(f"FAIL {log_path.name}")
            for problem in problems:
                print(f"  - {problem}")
        else:
            passed += 1
            print(f"ok   {log_path.name}")

    if schema_problems:
        failed += len(schema_problems)
    print(f"\n{passed} passed, {failed} failed, {passed + failed} total")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
