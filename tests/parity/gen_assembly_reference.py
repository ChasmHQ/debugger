"""Record the inline-assembly (Yul) evaluator for the Rust parity test.

Run with the debugger virtualenv:
    .venv/Scripts/python.exe tests/parity/gen_assembly_reference.py

A Bank contract on a fresh chain, paused by a line breakpoint at `emit Deposited(...)`
(after `_credit`, so slot 1 and the caller's balance slot are already written), then:

  * `has_builtin_head` and `lexes` over a corpus of valid, invalid and ambiguous lines;
  * the builtin table: `help assembly`'s listing, every builtin, and every blocked name
    with its reason;
  * `assembly.run` transcripts for `;`-separated programs (arithmetic, memory, storage,
    calldata, environment, logs, literals, failures), each with its rows and the paused
    frame's state after the run.

Every program starts from the same recorded pause on its own fresh chain, so the
transcripts do not depend on each other. Writes reference/assembly.json.
"""

from __future__ import annotations

import json
import sys
import threading
from pathlib import Path

from eth_abi import encode as abi_encode

sys.path.insert(0, str(Path(__file__).resolve().parent))

from gen_flow_reference import BUILD_INFO, CALLER, mapping_slot, selector  # noqa: E402

from chasm_debugger import assembly  # noqa: E402
from chasm_debugger.assembly.builtins import BLOCKED, BUILTINS  # noqa: E402
from chasm_debugger.assembly.parser import Call  # noqa: E402
from chasm_debugger._revm import RevmChain  # noqa: E402
from chasm_debugger.compile.importer import load_build_info  # noqa: E402
from chasm_debugger.session.events import Paused, StepMode  # noqa: E402
from chasm_debugger.session.revm import RevmDebugSession  # noqa: E402

REFERENCE = Path(__file__).resolve().parent / "reference" / "assembly.json"

# `emit Deposited(msg.sender, msg.value)`: `_credit` has run, the log has not.
BREAK_LINE = 53
BALANCE_SLOT = mapping_slot(CALLER, 2)
# 0..5 are Bank's fixed slots; 0x99 and 0x2a are free; the last is balances[caller].
SLOTS = [0, 1, 2, 3, 4, 5, 0x99, 0x2A, BALANCE_SLOT]


def table_json(entries) -> list[dict]:
    return [
        {
            "name": builtin.name,
            "opcode": builtin.opcode,
            "inputs": builtin.inputs,
            "outputs": builtin.outputs,
            "summary": builtin.summary,
            "signature": builtin.signature,
        }
        for builtin in entries
    ]


def node_json(node) -> dict:
    """The parser output the Rust `Node` exposes: source text and the lowered call name."""
    return {
        "text": node.text,
        "call": isinstance(node, Call),
        "name": node.name if isinstance(node, Call) else "?",
    }


def parse_json(source: str) -> dict:
    try:
        statements = assembly.parse(source)
    except assembly.AsmError as error:
        return {"source": source, "statements": None, "error": str(error)}
    return {"source": source, "statements": [node_json(node) for node in statements], "error": None}


def state_json(session: RevmDebugSession, slots: list[int]) -> dict:
    """The paused frame's state, plus the slots the programs can write."""
    snapshot = session.last_snapshot
    return {
        "address": snapshot.address.hex(),
        "pc": snapshot.pc,
        "gas_remaining": snapshot.gas_remaining,
        "gas_used": snapshot.gas_used,
        "stack": [str(entry.value) for entry in snapshot.stack],
        "memory_size": snapshot.memory_size,
        "memory": snapshot.memory.hex(),
        "storage": {str(slot): str(session.inspect("read_storage", slot)) for slot in slots},
    }


def _transact(session: RevmDebugSession, request: dict, outcome: dict) -> None:
    try:
        outcome["result"] = session.transact(
            to=request["to"],
            data=bytes.fromhex(request["data"]),
            value=int(request["value"]),
            gas_limit=int(request["gas_limit"]),
            commit=True,
        )
    except BaseException as error:  # recorded, the caller decides whether it is fatal
        outcome["error"] = f"{type(error).__name__}: {error}"


def _wait(session: RevmDebugSession, thread: threading.Thread):
    event = None
    while event is None and thread.is_alive():
        event = session.wait(timeout=0.05)
    return event


def paused_session(project, setup: dict):
    """A fresh Bank session, paused at the recorded breakpoint of the traced deposit."""
    chain = RevmChain()
    session = RevmDebugSession(project, chain_factory=lambda: chain, stop_at_start=False)
    # `start()` sets this; the transcript drives `transact` directly.
    session.armed = True
    for request in setup["transactions"]:
        outcome: dict = {}
        _transact(session, request, outcome)
        result = outcome.get("result") or {}
        if not result.get("success"):
            raise SystemExit(f"setup transaction failed: {outcome}")
    breakpoint = setup["breakpoint"]
    session.break_at_line(breakpoint["source"], breakpoint["line"])
    outcome = {}
    thread = threading.Thread(target=_transact, args=(session, setup["trace"], outcome), daemon=True)
    thread.start()
    event = _wait(session, thread)
    if not isinstance(event, Paused):
        raise SystemExit(f"trace did not pause: {event!r} {outcome}")
    return session, thread, event, outcome


def finish(session: RevmDebugSession, thread: threading.Thread, event, outcome: dict) -> None:
    """Resume the traced transaction to its end, so the next case starts clean.

    `transact` returns its result instead of queueing `Finished` (only the session's own
    script runner does that), so resume while the driving thread is alive; once it has
    returned there is no event left to read.
    """
    while thread.is_alive():
        if isinstance(event, Paused):
            event = session.resume(StepMode.RUN, 1, timeout=0.05)
        else:
            event = session.wait(timeout=0.05)
    thread.join(timeout=30)
    if thread.is_alive():
        raise SystemExit(f"trace did not finish: {outcome}")


def main() -> None:
    project = load_build_info(str(BUILD_INFO))
    bank = project.artifact("Bank")
    create = {"to": None, "data": (bank.bytecode + abi_encode(["string"], ["Main"])).hex(), "value": "0", "gas_limit": 30_000_000}

    # The CREATE address follows the caller's nonce; read it from one setup run rather
    # than recomputing it, so the trace target is always the deployed contract.
    probe_chain = RevmChain()
    probe = RevmDebugSession(project, chain_factory=lambda: probe_chain, stop_at_start=False)
    probe.armed = True
    probe_result = probe.transact(to=None, data=bytes.fromhex(create["data"]), value=0, gas_limit=30_000_000, commit=True)
    if not probe_result.get("success"):
        raise SystemExit(f"Bank creation failed: {probe_result}")
    contract = str(probe_result["created_address"]).lower()

    setup = {
        "transactions": [create],
        "trace": {"to": contract, "data": selector(bank, "deposit()").hex(), "value": "100", "gas_limit": 30_000_000},
        "breakpoint": {"source": "Bank.sol", "line": BREAK_LINE},
    }

    session, thread, event, outcome = paused_session(project, setup)
    pause = state_json(session, SLOTS)
    finish(session, thread, event, outcome)
    print(f"pause: pc {pause['pc']}, gas {pause['gas_remaining']}, {len(pause['stack'])} stack words, {pause['memory_size']} memory bytes")

    builtin_heads = [
        {"line": line, "expected": assembly.has_builtin_head(line)}
        for line in [
            "mstore(0x40, 1)",
            "add(1,2)",
            "ADD(1,2)",
            "add (1, 2)",
            " add(1, 2)",
            "add\n(1, 2)",
            "add(1, 2); sub(3, 4)",
            "add",
            "add(",
            "foo(1)",
            "balanceOf(1)",
            "1add(1)",
            "_add(1)",
            "keccak256(abi.encode(owner))",
            "mstore(0x80, $storage[1])",
            "vm.warp(1)",
            "jump(0)",
            "revert(0, 0)",
            "selfdestruct(address())",
            "stop()",
            "pc()",
            "push0()",
            "push32(1)",
            "push33(1)",
            "dup1(1)",
            "dup16(1)",
            "dup17(1)",
            "swap16(1)",
            "swap17(1)",
            "sha3(0, 0)",
            "difficulty()",
            "",
            "   ",
        ]
    ]
    lexed = [
        {"source": source, "expected": assembly.lexes(source)}
        for source in [
            "mstore(0x40, 1)",
            "add(1, 2); sub(3, 4)",
            "keccak256(abi.encode(owner))",
            "mstore(0x80, $storage[1])",
            "mstore(0x80, 1234)",
            "1 ether",
            "a-b",
            "mstore(0x40, 1) // comment",
            "add(1, 2",
            "; ;",
            "0x",
            "foo",
            "\\",
            "\u00e9",
            '"unterminated',
            "'x'",
            "",
            "   ",
        ]
    ]

    parsed = [
        parse_json(source)
        for source in [
            "add(1, 2); sub(3, 4)",
            "; add(1, 2);;",
            "mstore(0x40, add(1, 2))",
            "add( sub(1, 2) , mul(3, 4) )",
            "mstore(0, 1)   ;   mload(0)   ",
            "ADD(1, 2)",
            "add (1, 2)",
            '1 ether; 0x1_000; true; false; "hi"; 1 gwei',
            "sload(0)",
            "add(1,",
            "add(1 2)",
            "(1)",
            "add(1,)",
            "1e3",
            "add(1, 2) add(3, 4)",
            "add(1, 2))",
            "mstore(1)",
            "add()",
            "add(1, 2, 3)",
            "add(1 gwei)",
            "bogusop(1)",
            "push33(1)",
            "jumpdest()",
            "swap1(1)",
            "revert(0, 0)",
            "add(sload, 1)",
            "sload",
            "ADD",
            "True(1)",
            "true(1)",
            "_foo(1)",
            '"0123456789abcdef0123456789abcdefX"',
            "2 ** 3",
            "$storage[1]",
            "add(1; 2)",
            "mstore(0x, 1)",
            '"hi',
            ";",
            "",
        ]
    ]

    storage_program = (
        f"sload({BALANCE_SLOT}); sstore({BALANCE_SLOT}, 1234); sload({BALANCE_SLOT}); "
        "sstore(0x99, 7); sload(0x99); sstore(1, add(sload(1), 1)); sload(1); "
        "tstore(0, 0x2a); tload(0); tload(1)"
    )
    programs = [
        (
            "arithmetic",
            "add(1, 2); sub(10, 3); mul(4, 5); div(7, 2); sdiv(sub(0, 9), 2); mod(7, 3); "
            "smod(sub(0, 7), 3); exp(2, 10); addmod(10, 10, 8); mulmod(10, 10, 8); "
            "signextend(0, 0xff); not(0); lt(1, 2); gt(1, 2); slt(sub(0, 1), 1); "
            "sgt(sub(0, 1), 1); eq(1, 1); iszero(0); and(0xf0, 0x0f); or(0xf0, 0x0f); "
            "xor(0xf0, 0x0f); byte(31, 0xff); shl(4, 1); shr(4, 0x100); sar(4, sub(0, 0x100))",
        ),
        (
            "memory",
            'mstore(0x40, 0xdeadbeef); mload(0x40); mstore8(0x40, 0xff); mload(0x40); '
            'msize(); mstore(0x80, "hi"); mload(0x80); mcopy(0xa0, 0x80, 32); mload(0xa0)',
        ),
        ("storage", storage_program),
        (
            "calldata and code",
            "calldatasize(); calldataload(0); calldataload(4); calldatacopy(0, 0, 4); "
            "mload(0); codesize(); codecopy(0x20, 0, 32); mload(0x20); "
            "extcodesize(address()); extcodehash(address()); returndatasize(); "
            "returndatacopy(0, 0, 0)",
        ),
        (
            "environment",
            "address(); caller(); callvalue(); gas(); origin(); gasprice(); coinbase(); "
            "timestamp(); number(); prevrandao(); difficulty(); gaslimit(); chainid(); "
            "basefee(); blobbasefee(); selfbalance(); balance(address()); "
            "blockhash(number()); blobhash(0)",
        ),
        (
            "logs",
            "log0(0, 0); log1(0, 0, 1); log2(0, 0, 1, 2); log3(0, 0, 1, 2, 3); "
            "log4(0, 0, 1, 2, 3, 4)",
        ),
        (
            "literals and units",
            '0x40; 1_000; 1 gwei; 1 ether; 1 wei; true; false; "hi"; 0; 0x0; '
            'add(1 gwei, 1); add(true, false); mstore(0x80, "0123456789abcdef0123456789abcdef")',
        ),
        (
            "nested calls",
            "sstore(3, add(sload(3), 1)); mstore(add(0x40, 0x20), mload(0x40)); "
            "add(sub(10, 3), mul(2, 5))",
        ),
        ("semicolons", "; add(1, 2);; sub(3, 1);"),
        ("empty source", ""),
        ("empty statements", "; ;"),
        (
            "failing statement",
            "sstore(0x99, 7); mload(0xffffffffffffffffff)",
        ),
        ("unknown builtin", "bogusop(1)"),
        ("bad argument count", "mstore(1)"),
        ("too many arguments", "add(1, 2, 3)"),
        ("blocked builtin", "revert(0, 0)"),
        ("blocked push", "push1(1)"),
        ("builtin used as value", "add(sload, 1)"),
        ("returns nothing as argument", "add(mstore(0, 1), 2)"),
        ("parse error runs nothing", "sstore(0x99, 7); add(1,)"),
        ("string too long", '"0123456789abcdef0123456789abcdefX"'),
        ("missing separator", "add(1, 2) add(3, 4)"),
        ("unreadable character", "add(1, 2) ** 3"),
    ]

    transcripts = []
    for name, source in programs:
        session, thread, event, outcome = paused_session(project, setup)
        before = state_json(session, SLOTS)
        if before != pause:
            raise SystemExit(f"{name}: the recorded pause is not reproducible")
        rows = None
        error = None
        try:
            result = session.inspect("assembly", source)
            rows = [
                {
                    "text": row["text"],
                    "value": None if row["value"] is None else str(row["value"]),
                    "gas": int(row["gas"]),
                }
                for row in result
            ]
        except Exception as exc:  # AsmError, surfaced by the session as SessionError
            error = str(exc)
        if (rows is None) == (error is None):
            raise SystemExit(f"{name}: expected exactly one of rows/error, got {rows!r} {error!r}")
        session.refresh_snapshot()
        after = state_json(session, SLOTS)
        transcripts.append({"name": name, "source": source, "rows": rows, "error": error, "after": after})
        status = f"{len(rows)} rows" if rows is not None else f"error {error!r}"
        print(f"{name}: {status}")
        finish(session, thread, event, outcome)

    payload = {
        "setup": setup,
        "pause": pause,
        "slots": [str(slot) for slot in SLOTS],
        "builtin_heads": builtin_heads,
        "lexes": lexed,
        "parsed": parsed,
        "builtins": table_json(BUILTINS.values()),
        "listing": table_json(assembly.listing()),
        "blocked": [{"name": name, "reason": reason} for name, reason in BLOCKED.items()],
        "programs": transcripts,
    }
    REFERENCE.parent.mkdir(parents=True, exist_ok=True)
    REFERENCE.write_text(json.dumps(payload, indent=1, sort_keys=True) + "\n", encoding="utf-8", newline="\n")
    print(f"wrote {REFERENCE}")


if __name__ == "__main__":
    main()
