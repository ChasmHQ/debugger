"""Record opcode provenance and the `provenance`/`why` verbs for the Rust parity test.

Run with the debugger virtualenv:
    .venv/Scripts/python.exe tests/parity/gen_provenance_reference.py

Two halves:

  * a live Bank/Callee session (the setup style of `gen_flow_reference.py`): break at
    `forward`, enable provenance, navigate with next/continue/finish/step, and record
    every command's full `CommandResult`, the snapshot after it, the recorder state and
    a digest of the stored records. A restart then shows the records are dropped while
    the enabled flag survives.
  * direct recorder transcripts: raw event sequences -> `Provenance.record` ->
    stored records -> `why_stack` at several depths/indices, plus the enabled,
    truncate, clear and `structlog` behaviour.

Deterministic: sorted keys, decimal strings for stack words, no timings.
Writes reference/provenance.json.
"""

from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

from eth_abi import encode as abi_encode

sys.path.insert(0, str(Path(__file__).resolve().parent))

from gen_flow_reference import BUILD_INFO, CALLER, selector  # noqa: E402
from gen_live_reference import snapshot_json  # noqa: E402

from chasm_debugger._revm import RevmChain  # noqa: E402
from chasm_debugger.commands import CommandProcessor  # noqa: E402
from chasm_debugger.compile.importer import load_build_info  # noqa: E402
from chasm_debugger.session.events import Finished, Paused  # noqa: E402
from chasm_debugger.session.provenance import Provenance, why_stack  # noqa: E402
from chasm_debugger.session.revm import RevmDebugSession  # noqa: E402

HERE = Path(__file__).resolve().parent
REFERENCE = HERE / "reference" / "provenance.json"


# ======================================================================
# provenance-agnostic serialisation
# ======================================================================


def record_json(record) -> dict:
    return {
        "step": record.step,
        "pc": record.pc,
        "opcode": record.opcode,
        "mnemonic": record.mnemonic,
        "depth": record.depth,
        "gas_before": record.gas_before,
        "gas_remaining": record.gas_remaining,
        "mem_size": record.mem_size,
        "before": [str(value) for value in record.before],
        "after": [str(value) for value in record.after],
    }


def provenance_json(prov: Provenance) -> dict:
    return {
        "enabled": prov.enabled,
        "records": len(prov.records),
        "first": record_json(prov.records[0]) if prov.records else None,
        "last": record_json(prov.records[-1]) if prov.records else None,
    }


def records_digest(prov: Provenance) -> str:
    """A compact canonical hash of every stored record, in order."""
    digest = hashlib.sha256()
    for record in prov.records:
        digest.update(
            (
                "|".join(
                    [
                        str(record.step),
                        str(record.pc),
                        str(record.opcode),
                        record.mnemonic,
                        str(record.depth),
                        str(record.gas_before),
                        str(record.gas_remaining),
                        str(record.mem_size),
                        ",".join(str(value) for value in record.before),
                        ",".join(str(value) for value in record.after),
                    ]
                )
                + "\n"
            ).encode("utf-8")
        )
    return digest.hexdigest()


def request_json(request: dict) -> dict:
    return {"to": request["to"], "data": request["data"].hex(), "value": str(request["value"])}


def event_summary(event) -> dict | None:
    if event is None:
        return None
    if isinstance(event, Paused):
        return {"kind": "paused", "snapshot": snapshot_json(event.snapshot)}
    if isinstance(event, Finished):
        return {"kind": "finished", "ok": bool(event.ok), "error": event.error}
    return {"kind": type(event).__name__}


def command_record(proc: CommandProcessor, line: str) -> dict:
    result = proc.execute(line)
    if isinstance(result.event, Finished):
        # The runner sets `finished` in its `finally` just after queueing the event;
        # join so the next command sees the settled session deterministically.
        proc.session._thread.join(timeout=30)
    snapshot = proc.session.last_snapshot
    return {
        "command": line,
        "result": {
            "lines": list(result.lines),
            "notice": result.notice,
            "error": result.error,
            "resumed": bool(result.resumed),
            "quit": bool(result.quit),
            "mutated": bool(result.mutated),
            "event": event_summary(result.event),
        },
        "snapshot": None if snapshot is None else snapshot_json(snapshot),
        "provenance": provenance_json(proc.session.provenance),
        "digest": records_digest(proc.session.provenance),
    }


# ======================================================================
# the live Bank/Callee transcript
# ======================================================================

LIVE_COMMANDS = [
    "why 0",
    "provenance status",
    "provenance on",
    "next",
    "why 0",
    "why 1",
    "why 64",
    "why -1",
    "why abc",
    "why --5",
    "provenance maybe",
    "provenance",
    "provenance status",
    "continue",
    "why 0",
    "why 1",
    "why 2",
    "provenance status",
    "finish",
    "why 0",
    "step",
    "why 0",
    "why 1",
    "provenance status",
    "provenance off",
    "why 0",
    "step",
    "provenance status",
    "why 0",
    "continue",
    "provenance status",
    "provenance on",
]

RESTART_COMMANDS = [
    "provenance status",
    "why 0",
    "provenance off",
    "provenance status",
]


def run_live(project) -> dict:
    bank = project.artifact("Bank")
    callee = project.artifact("Callee")
    chain = RevmChain()
    session = RevmDebugSession(project, chain_factory=lambda: chain, stop_at_start=False)

    requests = [
        {"to": None, "data": bank.bytecode + abi_encode(["string"], ["Main"]), "value": 0},
        {"to": None, "data": callee.bytecode, "value": 0},
    ]
    created: list[str] = []
    for request in requests:
        result = session.transact(
            to=request["to"],
            data=request["data"],
            value=request["value"],
            gas_limit=30_000_000,
            commit=True,
        )
        if not result.get("success"):
            raise SystemExit(f"setup failed: {result}")
        created.append(result["created_address"].lower())
    bank_address, callee_address = created

    session.break_at_function("forward")
    session.break_at_function("receiveValue")
    trace = {
        "to": bank_address,
        "data": selector(bank, "forward(address,uint256)") + abi_encode(["address", "uint256"], [callee_address, 7]),
        "value": 0,
    }

    outcome: dict = {}

    def target() -> None:
        try:
            outcome["result"] = session.transact(
                to=trace["to"],
                data=trace["data"],
                value=trace["value"],
                gas_limit=30_000_000,
                commit=True,
            )
        except BaseException as error:  # reported through the transcript
            outcome["error"] = f"{type(error).__name__}: {error}"

    session.start(target)
    event = None
    while event is None and outcome.get("result") is None and "error" not in outcome:
        event = session.wait(timeout=0.05)
    if not isinstance(event, Paused):
        raise SystemExit(f"first event was {event!r}")

    proc = CommandProcessor(session, None)
    commands = [command_record(proc, line) for line in LIVE_COMMANDS]
    final = {
        "provenance": provenance_json(session.provenance),
        "digest": records_digest(session.provenance),
        "finished": bool(session.finished),
        "last_snapshot": None if session.last_snapshot is None else snapshot_json(session.last_snapshot),
        "trace_error": outcome.get("error"),
    }

    # -- restart: records are dropped, the enabled flag survives -----------------
    session.stop_at_start = True

    def restart_target() -> None:
        return session.transact(
            to=None,
            data=bank.bytecode + abi_encode(["string"], ["Restart"]),
            value=0,
            gas_limit=30_000_000,
            commit=True,
        )

    def factory(argv: list[str]):
        if argv:
            raise SystemExit("restart does not take arguments here")
        return restart_target

    session.set_restart_factory(factory, [])
    restart_event = session.restart()
    if not isinstance(restart_event, Paused):
        raise SystemExit(f"restart first event was {restart_event!r}")
    restart_commands = [command_record(proc, line) for line in RESTART_COMMANDS]
    restart_final = {
        "provenance": provenance_json(session.provenance),
        "digest": records_digest(session.provenance),
        "finished": bool(session.finished),
        "last_snapshot": None if session.last_snapshot is None else snapshot_json(session.last_snapshot),
    }
    session.detach()

    return {
        "caller": CALLER,
        "bank": bank_address,
        "callee": callee_address,
        "setup": [request_json(request) for request in requests],
        "trace": request_json(trace),
        "breakpoints": ["forward", "receiveValue"],
        "commands": commands,
        "final": final,
        "restart": {
            "stop_at_start": True,
            "trace": request_json({"to": None, "data": bank.bytecode + abi_encode(["string"], ["Restart"]), "value": 0}),
            "commands": restart_commands,
            "final": restart_final,
        },
    }


# ======================================================================
# direct recorder transcripts
# ======================================================================


def event(
    step: int,
    pc: int,
    mnemonic: str,
    before: list[int],
    after: list[int],
    *,
    depth: int = 0,
    opcode: int = 0,
    gas_before: int = 100_000,
    gas_remaining: int = 99_990,
    mem_size: int = 0,
) -> dict:
    return {
        "step": step,
        "pc": pc,
        "opcode": opcode,
        "mnemonic": mnemonic,
        "depth": depth,
        "gas_before": gas_before,
        "gas_remaining": gas_remaining,
        "mem_size": mem_size,
        "before": before,
        "after": after,
    }


def event_json(item: dict) -> dict:
    return {
        **item,
        "before": [str(value) for value in item["before"]],
        "after": [str(value) for value in item["after"]],
    }


def record_event(prov: Provenance, item: dict) -> None:
    prov.record(
        step=item["step"],
        pc=item["pc"],
        opcode=item["opcode"],
        mnemonic=item["mnemonic"],
        depth=item["depth"],
        gas_before=item["gas_before"],
        gas_remaining=item["gas_remaining"],
        mem_size=item["mem_size"],
        before=item["before"],
        after=item["after"],
    )


BIG_WORD = 2**255 + 12345


def direct_sequences() -> list[dict]:
    constants = [
        event(0, 0x00, "PUSH1", [], [42]),
        event(1, 0x02, "PUSH1", [42], [42, 128]),
        event(2, 0x04, "DUP2", [42, 128], [42, 128, 42]),
        event(3, 0x05, "SWAP1", [42, 128, 42], [42, 42, 128]),
        event(4, 0x06, "ADD", [42, 42, 128], [42, 170]),
        event(5, 0x08, "PUSH1", [42, 170], [42, 170, 64]),
        event(6, 0x0A, "MSTORE", [42, 170, 64], [42]),
        event(7, 0x0C, "PUSH1", [42], [42, 170]),
        event(8, 0x0E, "MLOAD", [42, 170], [42, 64]),
    ]
    storage = [
        event(0, 0x00, "PUSH1", [], [1]),
        event(1, 0x02, "PUSH1", [1], [1, 7]),
        event(2, 0x04, "SSTORE", [1, 7], []),
        event(3, 0x05, "PUSH1", [], [1]),
        event(4, 0x07, "SLOAD", [1], [7]),
    ]
    calldata = [
        event(0, 0x00, "CALLDATASIZE", [], [32]),
        event(1, 0x01, "PUSH1", [32], [32, 0]),
        event(2, 0x03, "CALLDATALOAD", [32, 0], [32, BIG_WORD]),
    ]
    frames_inner = [
        event(0, 0x20, "DUP1", [66], [66, 66], depth=1),
        event(1, 0x21, "PUSH1", [66, 66], [66, 66, 1], depth=1),
    ]
    frames_tail = [
        event(0, 0x10, "PUSH1", [], [1], depth=0),
        event(1, 0x20, "DUP1", [66], [66, 66], depth=1),
        event(2, 0x21, "PUSH1", [66, 66], [66, 66, 1], depth=1),
        event(3, 0x30, "PUSH1", [1], [1, 3], depth=0),
        event(4, 0x32, "ADD", [1, 3], [4], depth=0),
    ]
    unknown = [
        event(0, 0x00, "FUTUREOP", [5, 6], [7]),
        event(1, 0x01, "PUSH1", [7], [7, 9]),
    ]

    return [
        {
            "name": "constants, dup, swap, add, mstore/mload",
            "events": constants,
            "queries": [
                (0, [42, 64], 0),
                (0, [42, 64], 1),
                (0, [42, 64], 2),
                (0, [42, 64], 3),
                (0, [1, 2, 3, 64], 3),
                (1, [42, 64], 0),
            ],
        },
        {
            "name": "sstore/sload chain",
            "events": storage,
            "queries": [
                (0, [7], 0),
                (0, [7], 1),
            ],
        },
        {
            "name": "calldataload window",
            "events": calldata,
            "queries": [
                (0, [32, BIG_WORD], 0),
                (0, [32, BIG_WORD], 1),
            ],
        },
        {
            "name": "entry slots at the innermost frame",
            "events": frames_inner,
            "queries": [
                (1, [66, 66, 1], 1),
                (1, [66, 66, 1], 0),
                (0, [66, 66, 1], 0),
            ],
        },
        {
            "name": "returning to the outer frame starts a new tail",
            "events": frames_tail,
            "queries": [
                (0, [4], 0),
                (1, [66, 66, 1], 1),
                (2, [4], 0),
            ],
        },
        {
            "name": "unknown mnemonic falls back to the height delta",
            "events": unknown,
            "queries": [
                (0, [7, 9], 0),
                (0, [7, 9], 1),
            ],
        },
    ]


def sequence_json(name: str, events: list[dict], queries: list[tuple]) -> dict:
    prov = Provenance()
    prov.enabled = True
    for item in events:
        record_event(prov, item)
    return {
        "name": name,
        "events": [event_json(item) for item in events],
        "recorded": [record_json(record) for record in prov.records],
        "queries": [
            {
                "depth": depth,
                "stack": [str(value) for value in stack],
                "index": index,
                "result": why_stack(prov.records, depth, tuple(stack), index),
            }
            for depth, stack, index in queries
        ],
    }


def recorder_json(events: list[dict]) -> dict:
    prov = Provenance()
    disabled = provenance_json(prov)
    for item in events:
        record_event(prov, item)
    disabled_after = provenance_json(prov)
    prov.enabled = True
    for item in events:
        record_event(prov, item)
    after = provenance_json(prov)
    recorded = [record_json(record) for record in prov.records]
    total = len(prov.records)
    structlog = [
        {"offset": offset, "limit": limit, "result": prov.structlog(offset, limit)}
        for offset, limit in [(0, 2), (1, 100), (total, 2), (total + 3, 2)]
    ]
    prov.truncate(3)
    truncated = provenance_json(prov)
    prov.clear()
    cleared = provenance_json(prov)
    return {
        "disabled": disabled,
        "disabled_after_record": disabled_after,
        "after_record": after,
        "recorded": recorded,
        "structlog": structlog,
        "truncated": truncated,
        "cleared": cleared,
    }


def main() -> None:
    project = load_build_info(str(BUILD_INFO))
    sequences = direct_sequences()
    payload = {
        "live": run_live(project),
        "direct": {
            "recorder": recorder_json(sequences[0]["events"]),
            "sequences": [sequence_json(item["name"], item["events"], item["queries"]) for item in sequences],
        },
    }
    REFERENCE.write_text(json.dumps(payload, indent=1, sort_keys=True) + "\n", encoding="utf-8", newline="\n")
    command_count = len(payload["live"]["commands"]) + len(payload["live"]["restart"]["commands"])
    print(f"wrote {REFERENCE} ({command_count} live commands, {len(sequences)} direct sequences)")


if __name__ == "__main__":
    main()
