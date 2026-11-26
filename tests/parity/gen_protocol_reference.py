"""Record the worker protocol's validation and JSONL framing for the Rust parity test.

Run with the debugger virtualenv:
    .venv/Scripts/python.exe tests/parity/gen_protocol_reference.py

Two corpora: every validator in `web/protocol.py` over valid and invalid inputs, and the
JSONL loop of `web_service.serve` driven through the real service (its validation and
shutdown need no chain). The Rust `web` module replays both. Writes reference/protocol.json.
"""

from __future__ import annotations

import io
import json
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from chasm_debugger import web_service  # noqa: E402
from chasm_debugger.web import protocol as p  # noqa: E402
from chasm_debugger.web.protocol import WebError  # noqa: E402

REFERENCE = Path(__file__).resolve().parent / "reference" / "protocol.json"


def tagged(value: Any) -> Any:
    """A JSON-safe, lossless form of a Python value for the Rust side to rebuild."""
    if value is None or isinstance(value, (bool, str)):
        return value
    if isinstance(value, int):
        return {"type": "int", "value": str(value)}
    if isinstance(value, float):
        return {"type": "float", "value": repr(value)}
    if isinstance(value, (bytes, bytearray)):
        raise TypeError("bytes are the driver layer's job; the protocol sees JSON only")
    if isinstance(value, dict):
        return {"type": "dict", "entries": [[key, tagged(item)] for key, item in value.items()]}
    if isinstance(value, (list, tuple)):
        return {"type": "list", "items": [tagged(item) for item in value]}
    raise TypeError(type(value))


def outcome(call) -> dict:
    try:
        value = call()
    except WebError as error:
        return {"error": {"code": error.code, "message": str(error)}}
    except Exception as error:  # an unexpected class is recorded too
        return {"error": {"code": type(error).__name__, "message": str(error)}}
    return {"ok": tagged(value)}


def describe(value: Any) -> str:
    text = repr(value)
    return text if len(text) <= 40 else text[:37] + "..."


def validator_cases() -> list[dict]:
    cases: list[dict] = []

    def add(name: str, fn: str, call, args: dict) -> None:
        cases.append({"name": name, "fn": fn, "args": tagged(args), "outcome": outcome(call)})

    add(
        "fields ok",
        "fields",
        lambda: p.fields({"a": 1, "b": 2}, {"a", "b"}, {"a"}),
        {"params": {"a": 1, "b": 2}, "allowed": ["a", "b"], "required": ["a"]},
    )
    add("fields unsupported", "fields", lambda: p.fields({"a": 1, "c": 2}, {"a", "b"}), {"params": {"a": 1, "c": 2}, "allowed": ["a", "b"]})
    add("fields missing", "fields", lambda: p.fields({"a": 1}, {"a", "b"}, {"b"}), {"params": {"a": 1}, "allowed": ["a", "b"], "required": ["b"]})

    text_inputs = ["hi", "", None, 5, "a\x00b", "x" * 8192, "x" * 8193, "ünï"]
    for value in text_inputs:
        add(f"text {describe(value)}", "text", lambda value=value: p.text({"k": value}, "k"), {"params": {"k": value}, "key": "k"})
    add("text missing", "text", lambda: p.text({}, "k"), {"params": {}, "key": "k"})
    add("text unicode 3", "text", lambda: p.text({"k": "ééé"}, "k", limit=3), {"params": {"k": "ééé"}, "key": "k", "limit": 3})
    add("text limit 3", "text", lambda: p.text({"k": "abcd"}, "k", limit=3), {"params": {"k": "abcd"}, "key": "k", "limit": 3})

    add("choice ok", "choice", lambda: p.choice({"mode": "fork"}, "mode", {"fork", "replay"}), {"params": {"mode": "fork"}, "key": "mode", "options": ["fork", "replay"]})
    add("choice bad", "choice", lambda: p.choice({"mode": "x"}, "mode", {"fork"}), {"params": {"mode": "x"}, "key": "mode", "options": ["fork"]})
    add("choice long", "choice", lambda: p.choice({"mode": "m" * 65}, "mode", {"m" * 65}), {"params": {"mode": "m" * 65}, "key": "mode", "options": ["m" * 65]})

    for name, value, default in [
        ("boolean default", None, None),
        ("boolean default true", None, True),
        ("boolean true", True, None),
        ("boolean false", False, None),
        ("boolean int", 1, None),
        ("boolean null", None, None),
    ]:
        params = {} if value is None and name != "boolean null" else {"flag": value}
        if default is None:
            add(name, "boolean", lambda params=params: p.boolean(params, "flag"), {"params": params, "key": "flag"})
        else:
            add(name, "boolean", lambda params=params, default=default: p.boolean(params, "flag", default=default), {"params": params, "key": "flag", "default": default})

    for value in [0, 5, -1, 2**53, 2**53 + 1, 1.0, True, "12", "012x", "9" * 79, 2**70]:
        add(
            f"integer {describe(value)}",
            "integer",
            lambda value=value: p.integer(value, "count", p.MAX_SAFE_INTEGER),
            {"value": value, "key": "count", "maximum": p.MAX_SAFE_INTEGER},
        )
    add("integer strings", "integer", lambda: p.integer("42", "count", 100, strings=True), {"value": "42", "key": "count", "maximum": 100, "strings": True})
    add("integer strings negative", "integer", lambda: p.integer("-1", "count", 100, strings=True), {"value": "-1", "key": "count", "maximum": 100, "strings": True})
    add("integer minimum", "integer", lambda: p.integer(100, "count", 100, minimum=100), {"value": 100, "key": "count", "maximum": 100, "minimum": 100})

    words = ["0", "0x0", "0x" + "f" * 64, "1" * 78, "1" * 79, "0x" + "f" * 65, "0X10", "12a", "", 5, None, "0x" + "0" * 64, "1" * 77, "0x" + "F" * 64]
    for value in words:
        add(f"word {describe(value)}", "word", lambda value=value: p.word(value), {"value": value})
        # A word is a Python int; record it as its decimal string so both sides compare
        # the value rather than JSON's number/string split at 2**53.
        if isinstance(cases[-1]["outcome"].get("ok"), dict):
            cases[-1]["outcome"]["ok"] = cases[-1]["outcome"]["ok"]["value"]

    hexes = ["0x", "0x00", "0x0", "0xzz", "00", "0x" + "ab" * 3, None, 7, "0x" + "AB" * 2]
    for value in hexes:
        add(f"hex {describe(value)}", "hex_data", lambda value=value: p.hex_data(value, "data"), {"value": value, "key": "data"})
    add("hex size ok", "hex_data", lambda: p.hex_data("0x" + "ab" * 32, "word", size=32), {"value": "0x" + "ab" * 32, "key": "word", "size": 32})
    add("hex size bad", "hex_data", lambda: p.hex_data("0xab", "word", size=32), {"value": "0xab", "key": "word", "size": 32})
    add("hex maximum", "hex_data", lambda: p.hex_data("0x" + "ab" * 9, "data", maximum=8), {"value": "0x" + "ab" * 9, "key": "data", "maximum": 8})

    add("unique ok", "unique_object", lambda: p.unique_object([("a", 1), ("b", 2)]), {"pairs": [["a", 1], ["b", 2]]})
    add("unique duplicate", "unique_object", lambda: p.unique_object([("a", 1), ("a", 2)]), {"pairs": [["a", 1], ["a", 2]]})

    json_cases = {
        "small ints": {"a": 1, "b": -2},
        "big int": {"n": 2**53 + 1},
        "max safe": {"n": 2**53},
        "negative big": {"n": -(2**53 + 1)},
        "long text": {"s": "x" * 8200},
        "many items": {"items": list(range(200))},
        "deep": _deep(22),
        "hex word": {"word": {"hex": "0x" + "ab" * 32}},
        "hex word with decimal": {"word": {"hex": "0x" + "ab" * 32, "decimal": "7"}},
        "hex short": {"word": {"hex": "0xab"}},
        "nested": {"outer": {"inner": [1, {"deep": 3}]}},
        "unicode": {"s": "ünï"},
        "unicode boundary": {"s": "é" * 8192},
        "unicode over": {"s": "é" * 8193},
        "float": {"f": 1.5},
        "bool and null": {"t": True, "n": None},
        "empty": {},
        "array": [1, "two", None, True],
        "large list of dicts": [{"i": index} for index in range(140)],
    }
    for name, value in json_cases.items():
        add(f"json_value {name}", "json_value", lambda value=value: p.json_value(value), {"value": value})

    return cases


def _deep(depth: int):
    value: Any = 1
    for _ in range(depth):
        value = {"k": value}
    return value


def framing_cases() -> dict:
    lines = [
        b'{"id":"1","method":"echo","params":{"a":1}}',
        b'{"id":"2","method":"snapshot","params":{}}',
        b'{"id":"3","method":"nope","params":{}}',
        b'{"id":"4","method":"echo"}',
        b'{"id":"","method":"echo","params":{}}',
        b'{"id":5,"method":"echo","params":{}}',
        b'{"id":"dup","method":"echo","method":"echo","params":{}}',
        b'{"id":"nan","method":"echo","params":{"x":NaN}}',
        b'{"id":"inf","method":"echo","params":{"x":Infinity}}',
        b'not json',
        b'{"id":"tail","method":"echo","params":{}}',
        b'{"id":"args","method":"start","params":{"mode":"nope"}}',
        b'',
        b'{"id":"short","method":"hello","params":{}}',
    ]
    payload = b"\n".join(lines) + b"\n"
    output = io.StringIO()
    code = web_service.serve(io.BytesIO(payload), output)
    responses = output.getvalue().splitlines()

    oversize = b'{"id":"big1","method":"echo","params":{"x":"' + b"z" * (p.MAX_REQUEST_BYTES + 10) + b'"}}'
    follow = b'{"id":"after","method":"hello","params":{}}'
    output2 = io.StringIO()
    code2 = web_service.serve(io.BytesIO(oversize + b"\n" + follow + b"\n"), output2)

    output3 = io.StringIO()
    code3 = web_service.serve(
        io.BytesIO(b'{"id":"s","method":"shutdown","params":{}}\n{"id":"never","method":"hello","params":{}}\n'),
        output3,
    )
    return {
        "requests": [line.decode("utf-8", "replace") for line in lines],
        "responses": [_normalise(line) for line in responses],
        "code": code,
        "oversize": {"responses": [_normalise(line) for line in output2.getvalue().splitlines()], "code": code2},
        "shutdown": {"responses": [_normalise(line) for line in output3.getvalue().splitlines()], "code": code3},
    }


def _normalise(line: str) -> str:
    """Drop host-versioned fields: engine/package versions are not the framing's business."""
    try:
        value = json.loads(line)
    except ValueError:
        return line
    result = value.get("result")
    if isinstance(result, dict) and "protocol" in result:
        result.pop("engine_version", None)
        result.pop("package_version", None)
        result["engine_version"] = "<host>"
        result["package_version"] = "<host>"
    return json.dumps(value, separators=(",", ":"), sort_keys=True)


def main() -> None:
    payload = {
        "constants": {
            "protocol": p.PROTOCOL,
            "max_request": p.MAX_REQUEST_BYTES,
            "max_response": p.MAX_RESPONSE_BYTES,
            "max_items": p.MAX_ITEMS,
            "max_text": p.MAX_TEXT,
            "max_memory": p.MAX_MEMORY,
            "max_safe_integer": p.MAX_SAFE_INTEGER,
        },
        "validators": validator_cases(),
        "framing": framing_cases(),
    }
    REFERENCE.write_text(json.dumps(payload, indent=1, sort_keys=True) + "\n", encoding="utf-8", newline="\n")
    print(f"wrote {REFERENCE}: {len(payload['validators'])} validator cases, {len(payload['framing']['responses'])} responses")


if __name__ == "__main__":
    main()
