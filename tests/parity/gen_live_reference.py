"""Record live Python session transcripts for the Rust parity test.

Run with the debugger virtualenv:
    .venv/Scripts/python.exe tests/parity/gen_live_reference.py

Each scenario runs a WorkshopVault call on a fresh REVM chain, drives it with a fixed
sequence of resume modes, and records every pause (step, source line, function,
backtrace, locals) plus the transaction's outcome. Writes reference/live.json.
"""

from __future__ import annotations

import json
import threading
from pathlib import Path

from eth_abi import encode as abi_encode
from eth_utils import keccak

from chasm_debugger._revm import RevmChain
from chasm_debugger.compile.importer import load_build_info
from chasm_debugger.session.events import Paused, StepMode
from chasm_debugger.session.revm import RevmDebugSession

REFERENCE = Path(__file__).resolve().parent / "reference" / "live.json"
ROOT = Path(__file__).resolve().parents[2]

TARGET = "0x0000000000000000000000000000000000001000"
CALLER = "0xf39Fd6e51aad88F6F4ce6aB8827279cffFb92266"

# name, amount, fee bps, caller balance, the resume modes after the opening stop.
SCENARIOS = [
    ("step through withdraw", 1, 0, 100, ["step"] * 40),
    ("next over the internal call", 1, 250, 100, ["next"] * 40),
    ("step into _fee then finish", 1, 250, 100, ["step", "step", "step", "finish", "next", "next", "next", "next", "next", "next", "next"]),
    ("stepi through the opening", 1, 0, 100, ["stepi"] * 12 + ["next"] * 30),
    ("insufficient balance reverts", 500, 0, 100, ["next"] * 40),
]


def mapping_slot(owner: str, slot: int) -> int:
    return int.from_bytes(keccak(abi_encode(["address", "uint256"], [owner, slot])), "big")


def backtrace_json(rows) -> list[dict]:
    return [
        {
            "index": row.index,
            "name": row.name,
            "line": row.line,
            "pc": row.pc,
            "kind": row.kind,
            "detail": row.detail,
            "address": row.address.hex(),
            "evm_index": row.evm_index,
            "internal_index": row.internal_index,
            "source_key": row.source_key,
            "render": row.render(),
        }
        for row in rows
    ]


def locals_json(values) -> list[dict]:
    return [
        {
            "name": value.name,
            "type_label": value.type_label,
            "display": value.display,
            "available": value.available,
            "reason": value.reason,
            "kind": value.kind,
            "abi_type": value.abi_type,
            "position": value.position,
            "writable": value.writable,
            "bindable": value.bindable,
        }
        for value in values
    ]


def snapshot_json(snapshot) -> dict:
    return {
        "step": snapshot.step,
        "pc": snapshot.pc,
        "opcode": snapshot.opcode,
        "mnemonic": snapshot.mnemonic,
        "depth": snapshot.depth,
        "gas_remaining": snapshot.gas_remaining,
        "gas_used": snapshot.gas_used,
        "gas_limit": snapshot.gas_limit,
        "gas_refund": snapshot.gas_refund,
        "address": snapshot.address.hex(),
        "code_address": snapshot.code_address.hex(),
        "sender": snapshot.sender.hex(),
        "value": str(snapshot.value),
        "calldata": snapshot.calldata.hex(),
        "is_static": snapshot.is_static,
        "stack": [str(entry.value) for entry in snapshot.stack],
        "memory_size": snapshot.memory_size,
        "memory": snapshot.memory.hex(),
        "contract_name": snapshot.contract_name,
        "source_key": snapshot.source_key,
        "file_id": snapshot.file_id,
        "line": snapshot.line,
        "col": snapshot.col,
        "end_line": snapshot.end_line,
        "jump": snapshot.jump,
        "function": None
        if snapshot.function is None
        else {
            "name": snapshot.function.name,
            "kind": snapshot.function.kind,
            "contract": snapshot.function.contract,
            "display_name": snapshot.function.display_name,
            "signature": snapshot.function.signature,
            "ast_id": snapshot.function.ast_id,
        },
        "backtrace": backtrace_json(snapshot.backtrace),
        "locals": locals_json(snapshot.locals),
        "stop_reason": snapshot.stop_reason,
        "annotation": snapshot.annotation,
        "hit_breakpoints": list(snapshot.hit_breakpoints),
    }


def run_scenario(project, artifact, amount: int, fee_bps: int, balance: int, modes: list[str]) -> dict:
    chain = RevmChain()
    session = RevmDebugSession(project, chain_factory=lambda: chain, stop_at_start=True)
    selector = artifact.method_identifiers["withdraw(uint256)"].removeprefix("0x")
    data = bytes.fromhex(selector) + amount.to_bytes(32, "big")
    # owner (20 bytes) and feeBps (uint96) share slot 0; feeBps sits above the address.
    slot0 = fee_bps << 160
    storage = [(0, slot0), (mapping_slot(CALLER, 1), balance), (2, balance)]
    chain.write_code_at(TARGET, artifact.deployed_bytecode)
    for slot, value in storage:
        chain.write_storage_at(TARGET, slot, value)
    chain.write_balance(CALLER, 2**256 - 1)
    # `start()` sets this; the transcript drives `transact` directly.
    session.armed = True

    outcome: dict = {}

    def run() -> None:
        try:
            result = session.transact(to=TARGET, data=data, caller=CALLER, value=0, gas_limit=30_000_000, commit=True)
            outcome["success"] = bool(result.get("success"))
            outcome["gas_used"] = int(result.get("gas_used", 0))
        except BaseException as error:
            outcome["error"] = f"{type(error).__name__}: {error}"

    thread = threading.Thread(target=run, daemon=True)
    thread.start()

    pauses: list[dict] = []
    issued: list[str] = []
    first = session.wait(timeout=30)
    if isinstance(first, Paused):
        pauses.append(snapshot_json(first.snapshot))
        for mode in modes:
            event = session.resume(StepMode(mode), 1, timeout=30)
            issued.append(mode)
            if not isinstance(event, Paused):
                break
            pauses.append(snapshot_json(event.snapshot))
    thread.join(timeout=30)
    return {
        "amount": amount,
        "fee_bps": fee_bps,
        "balance": balance,
        "data": data.hex(),
        "storage": [{"slot": str(slot), "value": str(value)} for slot, value in storage],
        "modes": issued,
        "pauses": pauses,
        "success": outcome.get("success"),
        "gas_used": outcome.get("gas_used"),
        "error": outcome.get("error"),
    }


def main() -> None:
    project = load_build_info(str(ROOT / "examples" / "web-debugger" / "build-info.json"))
    artifact = project.artifact("WorkshopVault")
    scenarios = []
    for name, amount, fee_bps, balance, modes in SCENARIOS:
        recorded = run_scenario(project, artifact, amount, fee_bps, balance, modes)
        recorded["name"] = name
        scenarios.append(recorded)
        print(f"{name}: {len(recorded['pauses'])} pauses, modes used {len(recorded['modes'])}, success={recorded['success']}, error={recorded['error']}")
    payload = {"target": TARGET, "caller": CALLER, "scenarios": scenarios}
    REFERENCE.parent.mkdir(parents=True, exist_ok=True)
    REFERENCE.write_text(json.dumps(payload, indent=1, sort_keys=True) + "\n", encoding="utf-8", newline="\n")
    print(f"wrote {REFERENCE}")


if __name__ == "__main__":
    main()
