"""Record multi-contract live session transcripts for the Rust parity test.

Run with the debugger virtualenv:
    .venv/Scripts/python.exe tests/parity/gen_flow_reference.py

Bank and Callee from tests/contracts (bank-build-info.json) on a fresh REVM chain:
contract creation, an external CALL into another contract, storage and memory
watchpoints, function/line/opcode/pc breakpoints with ignore counts and temporaries,
and reverts. Each scenario lists its setup transactions, the breakpoint operations, and
the traced transaction, so the Rust test can replay exactly the same steps.
Writes reference/flow.json.
"""

from __future__ import annotations

import json
import sys
import threading
from pathlib import Path

from eth_abi import encode as abi_encode
from eth_utils import keccak

sys.path.insert(0, str(Path(__file__).resolve().parent))

from gen_live_reference import snapshot_json  # noqa: E402

from chasm_debugger._revm import RevmChain  # noqa: E402
from chasm_debugger.compile.importer import load_build_info  # noqa: E402
from chasm_debugger.session.events import Finished, Paused, StepMode  # noqa: E402
from chasm_debugger.session.revm import RevmDebugSession  # noqa: E402

HERE = Path(__file__).resolve().parent
REFERENCE = HERE / "reference" / "flow.json"
BUILD_INFO = HERE / "reference" / "bank-build-info.json"

CALLER = "0x2000000000000000000000000000000000000002"


def selector(artifact, signature: str) -> bytes:
    return bytes.fromhex(artifact.method_identifiers[signature].removeprefix("0x"))


def mapping_slot(owner: str, slot: int) -> int:
    return int.from_bytes(keccak(abi_encode(["address", "uint256"], [owner, slot])), "big")


def drive(session, request: dict, modes: list[str]) -> dict:
    """Run one transaction on a worker thread, resuming with `modes` at each pause."""
    outcome: dict = {}

    def run() -> None:
        try:
            result = session.transact(
                to=request["to"],
                data=bytes.fromhex(request["data"]),
                value=int(request["value"]),
                gas_limit=30_000_000,
                commit=True,
            )
            outcome["result"] = result
        except BaseException as error:  # recorded, compared by the Rust side
            outcome["error"] = f"{type(error).__name__}: {error}"

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    pauses: list[dict] = []
    issued: list[str] = []

    def next_event(first=None):
        # `transact` returns its result instead of queueing Finished, so poll until the
        # worker either pauses or ends.
        event = first
        while event is None and thread.is_alive():
            event = session.wait(timeout=0.05)
        return event

    event = next_event()
    while isinstance(event, Paused):
        pauses.append(snapshot_json(event.snapshot))
        if len(issued) == len(modes):
            # Out of scripted modes: run to the end without recording more.
            while isinstance(event, Paused):
                event = next_event(session.resume(StepMode.RUN, 1, timeout=0.05))
            break
        mode = modes[len(issued)]
        issued.append(mode)
        event = next_event(session.resume(StepMode(mode), 1, timeout=0.05))
    thread.join(timeout=30)
    if thread.is_alive():
        raise SystemExit(f"transaction did not finish: {request}")
    result = outcome.get("result") or {}
    created = result.get("created_address")
    return {
        "modes": issued,
        "pauses": pauses,
        "success": result.get("success"),
        "gas_used": result.get("gas_used"),
        "output": bytes(result.get("output", b"")).hex(),
        "created": created.lower() if created else None,
        "error": outcome.get("error"),
        "finished": isinstance(event, Finished) or event is None,
    }


def apply_op(session, op: dict):
    kind = op["op"]
    if kind == "line":
        breakpoint, snapped = session.break_at_line(op["source"], op["line"], temporary=op.get("temporary", False))
        return {"number": breakpoint.number, "line": snapped, "pcs": sorted(breakpoint.pcs)}
    if kind == "function":
        breakpoint, snapped = session.break_at_function(op["name"], temporary=op.get("temporary", False))
        return {"number": breakpoint.number, "line": snapped, "pcs": sorted(breakpoint.pcs)}
    if kind == "opcode":
        return {"number": session.break_at_opcode(op["mnemonic"], temporary=op.get("temporary", False)).number}
    if kind == "pc":
        return {"number": session.break_at_pc(op["pc"], temporary=op.get("temporary", False)).number}
    if kind == "ignore":
        session.breakpoints.breakpoints[op["number"]].ignore_count = op["count"]
        return {}
    if kind == "watch_storage":
        address = bytes.fromhex(op["address"][2:]) if op.get("address") else None
        return {"number": session.watch_storage(op["expression"], int(op["slot"]), address=address, mode=op["mode"]).number}
    if kind == "watch_memory":
        return {"number": session.watch_memory(op["expression"], op["offset"], op["size"]).number}
    raise ValueError(kind)


def run_scenario(project, scenario: dict) -> dict:
    chain = RevmChain()
    session = RevmDebugSession(project, chain_factory=lambda: chain, stop_at_start=False)
    # `start()` sets this; the transcript drives `transact` directly.
    session.armed = True
    setup = []
    for request in scenario["setup"]:
        recorded = drive(session, request, [])
        if recorded["pauses"] or not recorded["success"]:
            raise SystemExit(f"{scenario['name']}: setup {request} paused or failed: {recorded}")
        setup.append({"created": recorded["created"], "gas_used": recorded["gas_used"]})
    results = [apply_op(session, op) for op in scenario["ops"]]
    if scenario.get("opening"):
        session._opening_stop_pending = True
    traced = drive(session, scenario["trace"], scenario["modes"])
    return {
        **scenario,
        "setup_results": setup,
        "op_results": results,
        "traced": traced,
        "listing": session.breakpoints.listing(),
        "watchpoints": [
            {
                "number": watchpoint.number,
                "hit_count": watchpoint.hit_count,
                "old_value": None if watchpoint.old_value is None else str(watchpoint.old_value),
                "initialised": watchpoint.initialised,
            }
            for watchpoint in session.breakpoints.watchpoints.values()
        ],
        "breakpoints": [
            {"number": breakpoint.number, "hit_count": breakpoint.hit_count, "ignore_count": breakpoint.ignore_count}
            for breakpoint in session.breakpoints.breakpoints.values()
        ],
        "deployed": {address: artifact.qualified_name for address, artifact in sorted(session._deployed.items())},
        "last_revert": session.last_revert,
    }


def main() -> None:
    project = load_build_info(str(BUILD_INFO))
    bank = project.artifact("Bank")
    callee = project.artifact("Callee")

    def create_bank(name: str = "Main", value: int = 0) -> dict:
        return {"to": None, "data": (bank.bytecode + abi_encode(["string"], [name])).hex(), "value": str(value)}

    create_callee = {"to": None, "data": callee.bytecode.hex(), "value": "0"}
    # Contract addresses follow the caller's nonce: the first create is Bank, the second Callee.
    probe = RevmChain()
    del probe
    first = "0x" + keccak(bytes.fromhex("d694" + CALLER[2:] + "80"))[12:].hex()
    second = "0x" + keccak(bytes.fromhex("d694" + CALLER[2:] + "01"))[12:].hex()

    def call(target: str, data: bytes, value: int = 0) -> dict:
        return {"to": target, "data": data.hex(), "value": str(value)}

    deposit = selector(bank, "deposit()")
    forward = selector(bank, "forward(address,uint256)") + abi_encode(["address", "uint256"], [second, 7])
    withdraw_too_much = selector(bank, "withdraw(uint256)") + abi_encode(["uint256"], [10**30])
    overflow = selector(bank, "overflow(uint256,uint256)") + abi_encode(["uint256", "uint256"], [1, 2])
    boom = selector(bank, "boom()")
    balance_slot = mapping_slot(CALLER, 2)
    two_contracts = [create_bank(), create_callee]

    scenarios = [
        {"name": "constructor with next", "setup": [], "ops": [], "opening": True, "trace": create_bank("Main", 1000), "modes": ["next"] * 30},
        {"name": "constructor with stepi", "setup": [], "ops": [], "opening": True, "trace": create_bank("Vault", 5), "modes": ["stepi"] * 25},
        {"name": "forward steps into Callee", "setup": two_contracts, "ops": [], "opening": True, "trace": call(first, forward), "modes": ["step"] * 40},
        {"name": "forward nexts over the CALL", "setup": two_contracts, "ops": [], "opening": True, "trace": call(first, forward), "modes": ["next"] * 20},
        {
            "name": "break in Callee then finish",
            "setup": two_contracts,
            "ops": [{"op": "function", "name": "receiveValue"}],
            "trace": call(first, forward),
            "modes": ["finish", "next", "next", "finish", "run"],
        },
        {
            "name": "nexti and stepi across the CALL",
            "setup": two_contracts,
            "ops": [{"op": "opcode", "mnemonic": "CALL"}],
            "trace": call(first, forward),
            "modes": ["stepi"] * 6 + ["nexti"] * 6 + ["run"],
        },
        {
            "name": "storage write and access watchpoints",
            "setup": [create_bank()],
            "ops": [
                {"op": "watch_storage", "expression": "totalDeposits", "slot": "1", "mode": "w"},
                {"op": "watch_storage", "expression": "balances[caller]", "slot": str(balance_slot), "mode": "a"},
            ],
            "trace": call(first, deposit, 100),
            "modes": ["run"] * 12,
        },
        {
            "name": "storage read watchpoint on another address",
            "setup": [create_bank()],
            "ops": [{"op": "watch_storage", "expression": "feeBps", "slot": "0", "mode": "r", "address": second}],
            "trace": call(first, deposit, 100),
            "modes": ["run"] * 6,
        },
        {
            "name": "memory watchpoint",
            "setup": [create_bank()],
            "ops": [{"op": "watch_memory", "expression": "mem[0x80]", "offset": 128, "size": 32}],
            "trace": call(first, deposit, 100),
            "modes": ["run"] * 12,
        },
        {
            "name": "function line opcode pc breakpoints",
            "setup": [create_bank(), call(first, deposit, 40)],
            "ops": [
                {"op": "function", "name": "_fee"},
                {"op": "line", "source": "Bank.sol", "line": 47},
                {"op": "opcode", "mnemonic": "SSTORE", "temporary": True},
                {"op": "ignore", "number": 2, "count": 1},
                {"op": "pc", "pc": 0},
            ],
            "trace": call(first, deposit, 50),
            "modes": ["run"] * 12,
        },
        {
            "name": "line snaps forward and temporary function",
            "setup": [create_bank()],
            "ops": [
                {"op": "line", "source": "Bank.sol", "line": 44},
                {"op": "function", "name": "deposit", "temporary": True},
            ],
            "trace": call(first, deposit, 10),
            "modes": ["run"] * 6,
        },
        {"name": "require revert", "setup": [create_bank()], "ops": [], "trace": call(first, withdraw_too_much), "modes": ["run"] * 3},
        {"name": "string revert", "setup": [create_bank()], "ops": [], "trace": call(first, boom), "modes": ["run"] * 3},
        {"name": "panic revert", "setup": [create_bank()], "ops": [], "trace": call(first, overflow), "modes": ["run"] * 3},
    ]

    only = sys.argv[1] if len(sys.argv) > 1 else None
    recorded = []
    for scenario in scenarios:
        if only and only not in scenario["name"]:
            continue
        result = run_scenario(project, scenario)
        traced = result["traced"]
        print(f"{scenario['name']}: {len(traced['pauses'])} pauses, success={traced['success']}, error={traced['error']}")
        recorded.append(result)
    payload = {"caller": CALLER, "bank": first, "callee": second, "scenarios": recorded}
    REFERENCE.write_text(json.dumps(payload, indent=1, sort_keys=True) + "\n", encoding="utf-8", newline="\n")
    print(f"wrote {REFERENCE}")


if __name__ == "__main__":
    main()
