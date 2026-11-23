"""Record the Python stop policy's decisions for the Rust parity test.

Run with the debugger virtualenv:
    .venv/Scripts/python.exe tests/parity/gen_policy_reference.py

Calls `RevmDebugSession._should_surface` on a stub session that holds only the fields the
policy reads, so every branch is exercised without a VM. Writes reference/policy.json.
"""

from __future__ import annotations

import itertools
import json
from pathlib import Path
from types import SimpleNamespace

from chasm_debugger.session.revm import RevmDebugSession
from chasm_debugger.session.events import StepMode

REFERENCE = Path(__file__).resolve().parent / "reference" / "policy.json"

MODES = ["run", "stepi", "nexti", "step", "next", "finish", "until"]
REASONS = ["step", "breakpoint", "out_of_gas", "revert"]


class FakeInternal:
    pass


def make_session(state: dict):
    session = RevmDebugSession.__new__(RevmDebugSession)
    session._raw_entry_pending = state["raw_entry"]
    session._opening_stop_pending = state["opening"]
    session._restart_opening = state["restart"]
    session.armed = state["armed"]
    session.stop_on_revert = state["stop_on_revert"]
    session._mode = StepMode(state["mode"])
    session._mode_depth = state["mode_depth"]
    session._mode_internal = state["mode_internal"]
    session._mode_key = None if state["mode_key"] is None else tuple(state["mode_key"])
    session._mode_target_pc = state["target_pc"]
    session._pending_count = state["pending_count"]
    from chasm_debugger.breakpoints import BreakpointSet

    session.breakpoints = BreakpointSet()
    if state["breakpoints"]:
        session.breakpoints.add_pc(0)
    dispatcher = state["dispatcher"]
    session._is_dispatcher = lambda snapshot: dispatcher
    session._frames = [SimpleNamespace(internal=[FakeInternal() for _ in range(state["internal_len"])])]
    return session


def snapshot(state: dict) -> SimpleNamespace:
    return SimpleNamespace(
        stop_reason=state["stop_reason"],
        has_source=state["has_source"],
        file_id=state["file_id"],
        line=state["line"],
        depth=state["depth"],
        pc=state["pc"],
        mnemonic=state["mnemonic"],
    )


def after(session) -> dict:
    return {
        "pending_count": session._pending_count,
        "mode_depth": session._mode_depth,
        "mode_key": None if session._mode_key is None else list(session._mode_key),
        "opening": session._opening_stop_pending,
        "raw_entry": session._raw_entry_pending,
    }


def case(state: dict, hits: list[int]) -> dict:
    session = make_session(state)
    result = session._should_surface(
        {"reason": state["reason"]},
        snapshot(state),
        tuple(hits),
    )
    return {**state, "hits": hits, "surface": bool(result), "after": after(session)}


def state(mode: str, reason: str, **overrides) -> dict:
    base = {
        "mode": mode,
        "mode_depth": 1,
        "mode_internal": 0,
        "mode_key": [0, 10],
        "target_pc": 64,
        "pending_count": 1,
        "opening": False,
        "restart": False,
        "armed": True,
        "stop_on_revert": True,
        "raw_entry": False,
        "breakpoints": True,
        "dispatcher": False,
        "internal_len": 0,
        "reason": reason,
        "stop_reason": reason,
        "has_source": True,
        "file_id": 0,
        "line": 10,
        "depth": 1,
        "pc": 32,
        "mnemonic": "PUSH1",
    }
    base.update(overrides)
    return base


def matrix() -> list[dict]:
    rows = []
    for mode, reason, hits in itertools.product(MODES, REASONS, ([], [3])):
        rows.append(case(state(mode, reason), hits))
        rows.append(case(state(mode, reason, depth=2, pc=64, line=11), hits))
        rows.append(case(state(mode, reason, has_source=False, line=0), hits))
        rows.append(case(state(mode, reason, armed=False), hits))
        rows.append(case(state(mode, reason, breakpoints=False), hits))
        rows.append(case(state(mode, reason, opening=True, restart=True), hits))
        rows.append(case(state(mode, reason, dispatcher=True), hits))
        rows.append(case(state(mode, reason, internal_len=2, mode_internal=1), hits))
        rows.append(case(state(mode, reason, pending_count=2), hits))
        rows.append(case(state(mode, reason, raw_entry=True), hits))
        rows.append(case(state(mode, reason, stop_reason="watchpoint" if reason == "step" else reason), hits))
    return rows


def sequences() -> list[dict]:
    """Multi-step runs, where `_consume_count` carries state across pauses."""
    runs = [
        {
            "label": "step 3 over three lines",
            "steps": [
                state("step", "step", pending_count=3, mode_key=[0, 10]),
                state("step", "step", pending_count=3, mode_key=[0, 10], line=11, pc=40),
                state("step", "step", pending_count=3, mode_key=[0, 10], line=12, pc=48),
            ],
            "hits": [[], [], []],
        },
        {
            "label": "next 2 enters a call and returns",
            "steps": [
                state("next", "step", pending_count=2, mode_key=[0, 10]),
                state("next", "step", pending_count=2, mode_key=[0, 10], depth=2, internal_len=1, mode_internal=0),
                state("next", "step", pending_count=2, mode_key=[0, 10], line=11),
            ],
            "hits": [[], [], []],
        },
        {
            "label": "finish leaves an internal frame",
            "steps": [
                state("finish", "step", mode_depth=1, mode_internal=2, internal_len=2),
                state("finish", "step", mode_depth=1, mode_internal=2, internal_len=1),
                state("finish", "step", mode_depth=1, mode_internal=2, depth=0, internal_len=0),
            ],
            "hits": [[], [], []],
        },
        {
            "label": "step 2 re-anchors depth after entering a call",
            "steps": [
                state("step", "step", pending_count=2, mode_depth=1, mode_key=[0, 10], depth=2, line=10),
                state("step", "step", pending_count=2, mode_depth=1, mode_key=[0, 10], depth=2, line=10, pc=40),
                state("step", "step", pending_count=2, mode_depth=1, mode_key=[0, 10], depth=2, line=11, pc=48),
            ],
            "hits": [[], [], []],
        },
        {
            "label": "until waits for the pc",
            "steps": [
                state("until", "step", target_pc=64, pc=32),
                state("until", "step", target_pc=64, pc=64),
            ],
            "hits": [[], []],
        },
    ]
    recorded = []
    for run in runs:
        session = make_session(run["steps"][0])
        outputs = []
        states = []
        for snapshot_state, hits in zip(run["steps"], run["hits"]):
            session._frames = [SimpleNamespace(internal=[FakeInternal() for _ in range(snapshot_state["internal_len"])])]
            outputs.append(bool(session._should_surface({"reason": snapshot_state["reason"]}, snapshot(snapshot_state), tuple(hits))))
            states.append({"after": after(session), "surface": outputs[-1]})
        recorded.append({"label": run["label"], "steps": [dict(step, hits=hits) for step, hits in zip(run["steps"], run["hits"])], "outputs": states})
    return recorded


def main() -> None:
    payload = {"cases": matrix(), "sequences": sequences()}
    REFERENCE.parent.mkdir(parents=True, exist_ok=True)
    REFERENCE.write_text(json.dumps(payload, indent=1, sort_keys=True) + "\n", encoding="utf-8", newline="\n")
    print(f"wrote {REFERENCE} ({len(payload['cases'])} cases, {len(payload['sequences'])} sequences)")


if __name__ == "__main__":
    main()
