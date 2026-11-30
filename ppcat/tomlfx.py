"""A tiny TOML reader for the config shapes this project actually uses.

Python 3.11 ships `tomllib`; 3.9 and 3.10 do not. Rather than require the newer
interpreter, this module falls back to a parser that covers exactly what
`ppcat.toml` and `plugin.toml` contain:

    [section]              section headers
    key = "string"         basic strings, with \\" and \\\\ escapes
    key = 'string'         literal strings
    key = 12  key = 1.5    numbers
    key = true / false     booleans
    key = ["a", "b"]       arrays of the above
    # comment              whole-line and trailing comments

Dotted keys, inline tables, multi-line strings and dates are NOT supported. If
you need them, the real `tomllib` is used automatically when available -- this
fallback only has to keep the door open on older interpreters.

Kept deliberately dumb: a config parser that surprises you is worse than one
that refuses.
"""
# SPDX-License-Identifier: MIT

from __future__ import annotations

import re
from typing import Any

try:  # Python 3.11+
    import tomllib as _tomllib
except ModuleNotFoundError:  # pragma: no cover - only on 3.9/3.10
    _tomllib = None  # type: ignore[assignment]

_SUPPORTED = "sections, strings, numbers, booleans, arrays and comments"


class TomlFallbackError(ValueError):
    pass


def has_native() -> bool:
    return _tomllib is not None


def loads(text: str) -> dict[str, Any]:
    """Parse TOML text with the native module when present, else the fallback."""
    if _tomllib is not None:
        return _tomllib.loads(text)
    return parse(text)


def load_file(path) -> dict[str, Any]:
    with open(path, "rb") as fh:
        raw = fh.read()
    if _tomllib is not None:
        return _tomllib.loads(raw.decode("utf-8"))
    return parse(raw.decode("utf-8"))


# --- the fallback ---------------------------------------------------------


def parse(text: str) -> dict[str, Any]:
    root: dict[str, Any] = {}
    current = root
    for lineno, raw_line in enumerate(text.splitlines(), 1):
        line = _strip_comment(raw_line).strip()
        if not line:
            continue
        if line.startswith("[") and line.endswith("]"):
            if line.startswith("[["):
                raise TomlFallbackError(
                    f"line {lineno}: arrays of tables are not supported by the fallback parser"
                )
            name = line[1:-1].strip()
            if not name:
                raise TomlFallbackError(f"line {lineno}: empty section name")
            current = _ensure_section(root, name.split("."), lineno)
            continue
        if "=" not in line:
            raise TomlFallbackError(f"line {lineno}: expected key = value, got {line!r}")
        key, _, value = line.partition("=")
        key = key.strip().strip('"').strip("'")
        if not key:
            raise TomlFallbackError(f"line {lineno}: empty key")
        current[key] = _parse_value(value.strip(), lineno)
    return root


def _ensure_section(root: dict[str, Any], parts: list[str], lineno: int) -> dict[str, Any]:
    node = root
    for part in parts:
        part = part.strip()
        existing = node.get(part)
        if existing is None:
            node[part] = {}
        elif not isinstance(existing, dict):
            raise TomlFallbackError(f"line {lineno}: [{part}] conflicts with a value of the same name")
        node = node[part]
    return node


def _strip_comment(line: str) -> str:
    quote = ""
    escaped = False
    for i, ch in enumerate(line):
        if escaped:
            escaped = False
            continue
        if ch == "\\" and quote == '"':
            escaped = True
            continue
        if quote:
            if ch == quote:
                quote = ""
            continue
        if ch in ("'", '"'):
            quote = ch
            continue
        if ch == "#":
            return line[:i]
    return line


def _parse_value(text: str, lineno: int) -> Any:
    if not text:
        raise TomlFallbackError(f"line {lineno}: missing value")
    if text.startswith('"'):
        return _parse_basic_string(text, lineno)
    if text.startswith("'"):
        return _parse_literal_string(text, lineno)
    if text.startswith("["):
        return _parse_array(text, lineno)
    lowered = text.lower()
    if lowered in ("true", "false"):
        return lowered == "true"
    number = text.replace("_", "")
    try:
        return int(number)
    except ValueError:
        pass
    try:
        return float(number)
    except ValueError:
        pass
    raise TomlFallbackError(f"line {lineno}: unsupported value {text!r} (fallback supports {_SUPPORTED})")


def _parse_basic_string(text: str, lineno: int) -> str:
    if not text.endswith('"') or len(text) < 2:
        raise TomlFallbackError(f"line {lineno}: unterminated string")
    body = text[1:-1]
    out = []
    i = 0
    while i < len(body):
        ch = body[i]
        if ch == "\\" and i + 1 < len(body):
            nxt = body[i + 1]
            mapping = {"n": "\n", "t": "\t", "r": "\r", '"': '"', "\\": "\\", "b": "\b", "f": "\f"}
            if nxt in mapping:
                out.append(mapping[nxt])
                i += 2
                continue
            if nxt == "u" and i + 5 < len(body):
                try:
                    out.append(chr(int(body[i + 2:i + 6], 16)))
                    i += 6
                    continue
                except ValueError:
                    pass
            out.append(nxt)
            i += 2
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def _parse_literal_string(text: str, lineno: int) -> str:
    if not text.endswith("'") or len(text) < 2:
        raise TomlFallbackError(f"line {lineno}: unterminated string")
    return text[1:-1]


def _split_top_level(text: str) -> list[str]:
    parts: list[str] = []
    depth = 0
    quote = ""
    escaped = False
    current = []
    for ch in text:
        if escaped:
            escaped = False
            current.append(ch)
            continue
        if ch == "\\" and quote == '"':
            escaped = True
            current.append(ch)
            continue
        if quote:
            current.append(ch)
            if ch == quote:
                quote = ""
            continue
        if ch in ("'", '"'):
            quote = ch
            current.append(ch)
            continue
        if ch == "[":
            depth += 1
        elif ch == "]":
            depth -= 1
        if ch == "," and depth == 0:
            parts.append("".join(current))
            current = []
            continue
        current.append(ch)
    if "".join(current).strip():
        parts.append("".join(current))
    return parts


def _parse_array(text: str, lineno: int) -> list[Any]:
    if not text.endswith("]"):
        raise TomlFallbackError(f"line {lineno}: unterminated array")
    inner = text[1:-1].strip()
    if not inner:
        return []
    values = []
    for part in _split_top_level(inner):
        part = part.strip()
        if not part:
            continue
        values.append(_parse_value(part, lineno))
    return values


def dumps(data: dict[str, Any], header: str = "") -> str:
    """Minimal writer, used by tests and by anything that needs a round trip."""
    lines: list[str] = []

    def fmt(value: Any) -> str:
        if isinstance(value, bool):
            return "true" if value else "false"
        if isinstance(value, (int, float)):
            return str(value)
        if isinstance(value, list):
            return "[" + ", ".join(fmt(v) for v in value) + "]"
        escaped = str(value).replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")
        return f'"{escaped}"'

    scalars = {k: v for k, v in data.items() if not isinstance(v, dict)}
    for key, value in scalars.items():
        lines.append(f"{key} = {fmt(value)}")
    for key, value in data.items():
        if isinstance(value, dict):
            if lines:
                lines.append("")
            lines.append(f"[{key}]")
            for sub_key, sub_value in value.items():
                lines.append(f"{sub_key} = {fmt(sub_value)}")
    return "\n".join(lines) + "\n"
