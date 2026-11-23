"""Record a live Python session transcript for the Rust parity test.

Run with the debugger virtualenv:
    .venv/Scripts/python.exe tests/parity/gen_live_reference.py

Runs the same WorkshopVault call the Rust `session_live` test runs, records every pause
(step, source line, function, backtrace, locals), and writes reference/live.json.
"""

from __future__ import annotations

import json
import threading
from pathlib import Path

from eth_abi import encode as abi_encode
from eth_utils import keccak

from chasm_debugger._revm import RevmChain
from chasm_debugger.compile.importer import load_build_info
from chasm_debugger.session.events import Finished, Paused
from chasm_debugger.session.events import StepMode
from chasm_debugger.session.revm import RevmDebugSession

REFERENCE = Path(__file__).resolve().parent / "reference" / "live.json"
ROOT = Path(__file__).resolve().parents[2]

TARGET = "0x0000000000000000000000000000000000001000"
CALLER = "0xf39Fd6e51aad88F6F4ce6aB8827279cffFb92266"
AMOUNT = 1


def mapping_slot(owner: str, slot: int) -> int:
    return int.from_bytes(keccak(abi_encode(["address", "uint256"], [owner, slot])), "big")


def selector(artifact, signature: str) -> str:
    value = artifact.method_identifiers[signature]
    return value if value.startswith("0x") else "0x" + value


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
        "hit_breakpoints": list(snapshot.hit_breakpoints),
    }


def main() -> None:
    project = load_build_info(str(ROOT / "examples" / "web-debugger" / "build-info.json"))
    artifact = project.artifact("WorkshopVault")
    chain = RevmChain()
    session = RevmDebugSession(project, chain_factory=lambda: chain, stop_at_start=True)

    data = bytes.fromhex(selector(artifact, "withdraw(uint256)")[2:]) + AMOUNT.to_bytes(32, "big")
    chain.write_code_at(TARGET, artifact.deployed_bytecode)
    chain.write_balance(TARGET, 0)
    chain.write_storage_at(TARGET, 0, 0)
    chain.write_storage_at(TARGET, mapping_slot(CALLER, 1), 100)
    chain.write_storage_at(TARGET, 2, 100)
    chain.write_balance(CALLER, 2**256 - 1)
    # `start()` sets this; the transcript drives `transact` directly.
    session.armed = True

    outcome: dict = {}

    def run() -> None:
        try:
            session.transact(to=TARGET, data=data, caller=CALLER, value=0, gas_limit=30_000_000, commit=True)
            outcome["finished"] = True
        except BaseException as error:  # surfaced as the final transcript entry
            outcome["error"] = f"{type(error).__name__}: {error}"

    thread = threading.Thread(target=run, daemon=True)
    thread.start()

    pauses: list[dict] = []
    first = session.wait(timeout=30)
    if isinstance(first, Paused):
        pauses.append(snapshot_json(first.snapshot))
        while len(pauses) < 120:
            event = session.resume(StepMode.STEP, 1, timeout=30)
            if isinstance(event, Paused):
                pauses.append(snapshot_json(event.snapshot))
                continue
            break
    thread.join(timeout=30)
    if first is None:
        outcome.setdefault("error", "the session produced no event")

    payload = {
        "setup": {
            "target": TARGET,
            "caller": CALLER,
            "data": data.hex(),
            "storage": [
                {"slot": str(0), "value": "0"},
                {"slot": str(mapping_slot(CALLER, 1)), "value": "100"},
                {"slot": str(2), "value": "100"},
            ],
        },
        "pauses": pauses,
        "error": outcome.get("error"),
        "finished": outcome.get("finished", False),
    }
    REFERENCE.parent.mkdir(parents=True, exist_ok=True)
    REFERENCE.write_text(json.dumps(payload, indent=1, sort_keys=True) + "\n", encoding="utf-8", newline="\n")
    print(f"wrote {REFERENCE} ({len(pauses)} pauses, finished={payload['finished']}, error={payload['error']})")


if __name__ == "__main__":
    main()
