"""Record the session inspect API for the Rust parity test.

Run with the debugger virtualenv:
    .venv/Scripts/python.exe tests/parity/gen_inspect_reference.py

Bank and Callee on a fresh chain, paused at a breakpoint, then a scripted sequence of
`session.inspect(...)` calls (reads, writes, frame selection, refusals) with each result
or error text and a snapshot after the writes. Writes reference/inspect.json.
"""

from __future__ import annotations

import json
import sys
import threading
from pathlib import Path

from eth_abi import encode as abi_encode

sys.path.insert(0, str(Path(__file__).resolve().parent))

from gen_flow_reference import BUILD_INFO, CALLER, selector, snapshot_json  # noqa: E402

from chasm_debugger._revm import RevmChain  # noqa: E402
from chasm_debugger.compile.importer import load_build_info  # noqa: E402
from chasm_debugger.session.events import Paused, StepMode  # noqa: E402
from chasm_debugger.session.revm import RevmDebugSession  # noqa: E402

REFERENCE = Path(__file__).resolve().parent / "reference" / "inspect.json"


def jsonable(value):
    if isinstance(value, (bytes, bytearray)):
        return "0x" + bytes(value).hex()
    if isinstance(value, bool) or value is None or isinstance(value, str):
        return value
    if isinstance(value, int):
        return str(value)
    if isinstance(value, dict):
        return {str(key): jsonable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [jsonable(item) for item in value]
    raise TypeError(type(value))


def run(project, setup: list[dict], breakpoint: dict, trace: dict, calls: list[dict]) -> dict:
    chain = RevmChain()
    session = RevmDebugSession(project, chain_factory=lambda: chain, stop_at_start=False)
    session.armed = True
    for request in setup:
        result = session.transact(to=request["to"], data=bytes.fromhex(request["data"]), value=int(request["value"]), gas_limit=30_000_000)
        assert result.get("success"), result
    if breakpoint["op"] == "function":
        session.break_at_function(breakpoint["name"])
    else:
        session.break_at_line(breakpoint["source"], breakpoint["line"])

    outcome: dict = {}
    thread = threading.Thread(
        target=lambda: outcome.setdefault("result", session.transact(to=trace["to"], data=bytes.fromhex(trace["data"]), value=int(trace["value"]), gas_limit=30_000_000)),
        daemon=True,
    )
    thread.start()
    event = None
    while event is None and thread.is_alive():
        event = session.wait(timeout=0.05)
    assert isinstance(event, Paused), event
    stop = snapshot_json(event.snapshot)

    results = []
    for call in calls:
        args = [bytes.fromhex(arg[2:]) if isinstance(arg, str) and arg.startswith("0x") else (int(arg[1:]) if isinstance(arg, str) and arg.startswith("#") else arg) for arg in call.get("args", [])]
        kwargs = dict(call.get("kwargs", {}))
        try:
            value = session.inspect(call["op"], *args, frame_index=call.get("frame"), **kwargs)
            if call["op"] == "resnapshot":
                value = snapshot_json(value)
            results.append({"ok": jsonable(value)})
        except Exception as error:
            results.append({"error": str(error)})
    after = snapshot_json(session.refresh_snapshot())
    while isinstance(event, Paused):
        event = None
        session._cmd_q.put(__import__("chasm_debugger.session.events", fromlist=["Resume"]).Resume(mode=StepMode.RUN))
        while event is None and thread.is_alive():
            event = session.wait(timeout=0.05)
    thread.join(timeout=30)
    result = outcome.get("result") or {}
    return {
        "setup": setup,
        "breakpoint": breakpoint,
        "trace": trace,
        "calls": calls,
        "stop": stop,
        "results": results,
        "after": after,
        "success": result.get("success"),
        "gas_used": result.get("gas_used"),
    }


def main() -> None:
    project = load_build_info(str(BUILD_INFO))
    bank = project.artifact("Bank")
    callee = project.artifact("Callee")
    from eth_utils import keccak

    first = "0x" + keccak(bytes.fromhex("d694" + CALLER[2:] + "80"))[12:].hex()
    second = "0x" + keccak(bytes.fromhex("d694" + CALLER[2:] + "01"))[12:].hex()
    setup = [
        {"to": None, "data": (bank.bytecode + abi_encode(["string"], ["Main"])).hex(), "value": "0"},
        {"to": None, "data": callee.bytecode.hex(), "value": "0"},
    ]
    forward = selector(bank, "forward(address,uint256)") + abi_encode(["address", "uint256"], [second, 7])
    deposit = selector(bank, "deposit()")

    callee_calls = [
        {"op": "frame_info"},
        {"op": "frame_info", "frame": 0},
        {"op": "frame_info", "frame": 5},
        {"op": "disassembly"},
        {"op": "disassembly", "args": [2, 3]},
        {"op": "disassembly", "args": [1, 2, 0], "frame": 0},
        {"op": "locals"},
        {"op": "locals", "frame": 0},
        {"op": "read_memory", "args": ["#64", "#48"]},
        {"op": "read_memory", "args": ["#4000", "#8"]},
        {"op": "read_memory", "args": ["#0", "#200"]},
        {"op": "read_code", "args": [second]},
        {"op": "read_balance", "args": [CALLER]},
        {"op": "read_nonce", "args": [CALLER]},
        {"op": "logs"},
        {"op": "is_warm", "args": ["#0"]},
        {"op": "is_warm", "args": ["#0", first]},
        {"op": "find_needle", "args": ["5b"]},
        {"op": "find_needle", "args": ["5b", "#2"]},
        {"op": "find_needle", "args": ["zz"]},
        {"op": "find_needle", "args": ["60"], "frame": 0},
        {"op": "read_storage", "args": ["#0"], "frame": 0},
        {"op": "write_stack", "args": ["#0", "#1"], "frame": 0},
        {"op": "read_memory", "args": ["#0", "#4"], "frame": 0},
        {"op": "read_storage", "args": ["#0"]},
        {"op": "read_storage", "args": ["#1", first]},
        {"op": "read_transient", "args": ["#0"]},
        {"op": "write_storage", "args": ["#0", "#99"]},
        {"op": "read_storage", "args": ["#0"]},
        {"op": "write_balance", "args": [CALLER, "#12345"]},
        {"op": "write_local", "args": ["v", "#41"]},
        {"op": "write_local", "args": ["nope", "#1"]},
        {"op": "locals"},
        {"op": "write_stack", "args": ["#0", "#5"]},
        {"op": "write_memory", "args": ["#256", "0xdeadbeef"]},
        {"op": "read_memory", "args": ["#256", "#4"]},
        {"op": "set_gas", "args": ["#500000"]},
        {"op": "frame_info"},
        {"op": "reseat_frame"},
        {"op": "bind_local", "args": ["v", "#1"]},
        {"op": "bind_local", "args": ["missing", "#1"]},
        {"op": "bind_local", "args": ["v", "#999"]},
        {"op": "resnapshot"},
        {"op": "no_such_op"},
    ]
    credit_calls = [
        {"op": "locals"},
        {"op": "locals", "kwargs": {"internal_index": 0}},
        {"op": "frame_info"},
        {"op": "write_local", "args": ["amount", "#3"]},
        {"op": "locals"},
        {"op": "reseat_frame", "kwargs": {"push": True}},
        {"op": "frame_info"},
        {"op": "set_pc", "args": ["#1"]},
        {"op": "resnapshot"},
    ]
    cases = [
        run(project, setup, {"op": "function", "name": "receiveValue"}, {"to": first, "data": forward.hex(), "value": "0"}, callee_calls),
        run(project, setup[:1], {"op": "line", "source": "Bank.sol", "line": 46}, {"to": first, "data": deposit.hex(), "value": "100"}, credit_calls),
    ]
    payload = {"cases": cases}
    REFERENCE.write_text(json.dumps(payload, indent=1, sort_keys=True) + "\n", encoding="utf-8", newline="\n")
    print(f"wrote {REFERENCE}: " + ", ".join(f"{len(case['results'])} calls" for case in cases))


if __name__ == "__main__":
    main()
