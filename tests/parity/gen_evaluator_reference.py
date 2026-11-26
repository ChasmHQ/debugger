"""Record the Solidity evaluator's behaviour for the Rust parity test.

Run with the debugger virtualenv:
    .venv/Scripts/python.exe tests/parity/gen_evaluator_reference.py

Bank and Callee on a fresh chain, paused inside `Bank._credit`, then a corpus of
expressions evaluated through the real solc: state variables, arithmetic, literals,
`msg` bindings, a frame local, a void statement, a revert, and compile errors. Records
the inferred type, the decoded display/type and the outcome; Rust compiles with the same
solc, so the decoded values must match byte for byte. Writes reference/evaluator.json.
"""

from __future__ import annotations

import json
import sys
import threading
from pathlib import Path

from eth_abi import encode as abi_encode
from eth_utils import keccak

sys.path.insert(0, str(Path(__file__).resolve().parent))

from gen_flow_reference import BUILD_INFO, CALLER, selector, snapshot_json  # noqa: E402

from chasm_debugger._revm import RevmChain  # noqa: E402
from chasm_debugger.compile.importer import load_build_info  # noqa: E402
from chasm_debugger.evaluate import EvalError, Evaluator  # noqa: E402
from chasm_debugger.session.events import Paused, Resume, StepMode  # noqa: E402
from chasm_debugger.session.revm import RevmDebugSession  # noqa: E402

REFERENCE = Path(__file__).resolve().parent / "reference" / "evaluator.json"

EXPRESSIONS = [
    "totalDeposits",
    "feeBps",
    "owner",
    "name",
    "balances[msg.sender]",
    "history.length",
    "1 + 2 * 3",
    "type(uint256).max",
    "uint96(5)",
    "address(this)",
    '"x"',
    'hex"01"',
    "true",
    "msg.sig",
    "msg.data.length",
    "amount",
    "amount * feeBps / 10000",
    "keccak256(abi.encode(amount))",
    "amount - 1",
    "balances[msg.sender] += 1;",
    "1 / (feeBps - feeBps)",
    "noSuchThing",
    "uint8(300)",
    "accounts[msg.sender]",
    "msg.data[0:4]",
    "int8(-1)",
    "int256(-12345)",
    "uint8(255)",
    "bytes32(0)",
    "address(0)",
    "!false",
]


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
    return f"<{type(value).__name__}>"


def main() -> None:
    project = load_build_info(str(BUILD_INFO))
    bank = project.artifact("Bank")
    callee = project.artifact("Callee")
    first = "0x" + keccak(bytes.fromhex("d694" + CALLER[2:] + "80"))[12:].hex()

    chain = RevmChain()
    session = RevmDebugSession(project, chain_factory=lambda: chain, stop_at_start=False)
    session.armed = True
    for request in (
        {"to": None, "data": (bank.bytecode + abi_encode(["string"], ["Main"])).hex(), "value": "0"},
        {"to": None, "data": callee.bytecode.hex(), "value": "0"},
    ):
        result = session.transact(to=request["to"], data=bytes.fromhex(request["data"]), value=int(request["value"]), gas_limit=30_000_000)
        assert result.get("success"), result
    session.break_at_line("Bank.sol", 46)

    deposit = selector(bank, "deposit()")
    outcome: dict = {}
    thread = threading.Thread(
        target=lambda: outcome.setdefault("result", session.transact(to=first, data=deposit, value=100, gas_limit=30_000_000)),
        daemon=True,
    )
    thread.start()
    event = None
    while event is None and thread.is_alive():
        event = session.wait(timeout=0.05)
    assert isinstance(event, Paused), event
    stop = snapshot_json(event.snapshot)

    evaluator = Evaluator(project)
    frame = session.current_frame
    computation = frame.computation
    bindings = session.frame_locals(frame, computation)
    local_names = [binding.name for binding in bindings]

    cases = []
    for expression in EXPRESSIONS:
        case: dict = {"expression": expression}
        try:
            result = evaluator.evaluate(session, frame, computation, expression, bindings=bindings)
            case["result"] = {
                "expression": result.expression,
                "type_name": result.type_name,
                "abi_type": result.abi_type,
                "value": jsonable(result.value),
                "display": result.display,
                "raw": "0x" + result.raw.hex(),
                "gas_used": str(result.gas_used),
                "kept": result.kept,
                "void": result.void,
            }
        except EvalError as error:
            case["error"] = str(error)
        except Exception as error:  # the reference records the class too
            case["error"] = f"{type(error).__name__}: {error}"
        try:
            case["type_of"] = evaluator.type_of(session, frame, computation, expression, bindings=bindings)
        except EvalError as error:
            case["type_of_error"] = str(error)
        except Exception as error:
            case["type_of_error"] = f"{type(error).__name__}: {error}"
        case["compile_count"] = evaluator.compile_count
        cases.append(case)

    # A kept statement commits; the snapshot after it shows the change.
    keep_case = evaluator.evaluate(session, frame, computation, "balances[msg.sender] += 1;", keep=True, bindings=bindings)
    after_keep = session.refresh_snapshot()
    keep = {
        "display": keep_case.display,
        "void": keep_case.void,
        "gas_used": str(keep_case.gas_used),
        "balance": jsonable(session.inspect("read_storage", int.from_bytes(keccak(abi_encode(["address", "uint256"], [frame.sender, 2])), "big"), frame.address)),
    }

    # want_bool, as a breakpoint condition uses it.
    conditions = []
    for expression in ["amount > 10", "amount > 1000", "feeBps == 25"]:
        try:
            conditions.append({"expression": expression, "holds": evaluator.evaluate(session, frame, computation, expression, want_bool=True, bindings=bindings)})
        except EvalError as error:
            conditions.append({"expression": expression, "error": str(error)})

    while isinstance(event, Paused):
        session._cmd_q.put(Resume(mode=StepMode.RUN))
        event = None
        while event is None and thread.is_alive():
            event = session.wait(timeout=0.05)
    thread.join(timeout=30)

    payload = {
        "stop": stop,
        "bindings": local_names,
        "cases": cases,
        "keep": keep,
        "conditions": conditions,
        "success": (outcome.get("result") or {}).get("success"),
        "compile_count": evaluator.compile_count,
    }
    REFERENCE.write_text(json.dumps(payload, indent=1, sort_keys=True) + "\n", encoding="utf-8", newline="\n")
    print(f"wrote {REFERENCE}: {len(cases)} expressions, {evaluator.compile_count} compiles")
    for case in cases:
        print(f"  {case['expression'][:40]:42} -> {case.get('result', {}).get('display') or case.get('error')}")


if __name__ == "__main__":
    main()
