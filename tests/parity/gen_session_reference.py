"""Record the Python session frame transitions, backtrace and breakpoint hits.

Run with the debugger virtualenv:
    .venv/Scripts/python.exe tests/parity/gen_session_reference.py

Writes reference/session.json. The frame transitions replay real JUMP markers from the
WorkshopVault source map, so the `i`/`o` handling is exercised on real code.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

from chasm_debugger.breakpoints import BreakpointSet
from chasm_debugger.compile.importer import load_build_info
from chasm_debugger.frames import FunctionIndex
from chasm_debugger.session.snapshots import build_backtrace
from chasm_debugger.locals import LocalsIndex, declaration_pcs
from chasm_debugger.session.revm import RevmDebugSession
from chasm_debugger.srcmap import LineIndex, PcMap

REFERENCE = Path(__file__).resolve().parent / "reference" / "session.json"
ROOT = Path(__file__).resolve().parents[2]


class FakeInternalFrame:
    def __init__(self, function, entry_pc: int, call_site_pc=None, entry_sp=None) -> None:
        self.function = function
        self.entry_pc = entry_pc
        self.call_site_pc = call_site_pc
        self.return_pc = None
        self.entry_sp = entry_sp
        self.slots: dict = {}

    @property
    def name(self) -> str:
        return self.function.signature if self.function is not None else "<compiler-generated>"

    @property
    def is_generated(self) -> bool:
        return self.function is None


class FakeComputation:
    def __init__(self, program_counter: int, stack_len: int = 0) -> None:
        # Mirrors _CodeView: the computation reports the pre-op pc plus one.
        self.code = SimpleNamespace(program_counter=program_counter + 1)
        self._stack = SimpleNamespace(values=[0] * stack_len)


class FakeFrame:
    def __init__(self, pcmap, decl_pcs, artifact, functions, address: bytes, pc: int) -> None:
        self.pcmap = pcmap
        self.decl_pcs = decl_pcs
        self.artifact = artifact
        self.functions = functions
        self.artifact_name = artifact.name
        self.kind = "call"
        self.depth = 0
        self.address = address
        self.internal: list = []
        self.computation = FakeComputation(pc)

    def location(self, pc: int):
        return self.pcmap.at(pc)


def internal_json(internal) -> dict:
    return {
        "ast_id": None if internal.function is None else internal.function.ast_id,
        "name": internal.name,
        "entry_pc": internal.entry_pc,
        "call_site_pc": internal.call_site_pc,
        "entry_sp": internal.entry_sp,
        "slots": {str(key): value for key, value in internal.slots.items()},
    }


def raw(pc: int, mnemonic: str, depth: int, address: bytes, stack_len: int) -> dict:
    return {
        "pc": pc,
        "mnemonic": mnemonic,
        "depth": depth,
        "address": "0x" + address.hex(),
        "stack": ["0x" + "00" * 32] * stack_len,
        "step": 0,
        "opcode": 0,
    }


def workshop():
    project = load_build_info(str(ROOT / "examples" / "web-debugger" / "build-info.json"))
    functions = FunctionIndex(project.asts)
    locals_index = LocalsIndex(project.asts)
    artifact = project.artifact("WorkshopVault")
    line_indexes = {source.file_id: LineIndex(source.text) for source in project.sources.values() if source.file_id >= 0}
    pcmap = PcMap(artifact.deployed_bytecode, artifact.deployed_source_map, line_indexes)
    return project, functions, locals_index, artifact, pcmap


def pick_function_entry(pcmap, functions, jump: str):
    """A JUMP pc with this jump marker, and a destination inside a named function."""
    for pc in pcmap.pcs:
        loc = pcmap.at(pc)
        if loc is None or loc.jump != jump:
            continue
        if jump == "o":
            return pc, pc + 2
        for candidate in pcmap.pcs:
            target = pcmap.at(candidate)
            if target is None or target.is_generated:
                continue
            function = functions.at_location(target)
            if function is None:
                continue
            if loc.entry.start == function.start and loc.entry.length == function.length:
                return pc, candidate
    raise SystemExit(f"no {jump} jump found")


def advance_cases(project, functions, locals_index, artifact, pcmap):
    decl_pcs = declaration_pcs(pcmap, locals_index)
    address = bytes.fromhex("11" * 20)
    session = RevmDebugSession.__new__(RevmDebugSession)
    session.functions = functions
    session.locals = locals_index
    session._last_raw = None
    # A declaration pc with a matching internal frame records a slot.
    decl_pc = next((pc for pc, var in decl_pcs.items() if var.kind in ("local", "return")), None)
    var = decl_pcs.get(decl_pc) if decl_pc is not None else None
    function = None
    if var is not None:
        for candidate in functions.functions:
            if candidate.ast_id == var.function_id:
                function = candidate
                break
    cases = []
    scenarios = []
    if decl_pc is not None and function is not None:
        # The first raw step becomes the previous step; the slot is recorded on the next.
        scenarios.append((
            "declaration slot",
            [raw(decl_pc, "PUSH1", 0, address, 1), raw(decl_pc + 1, "PUSH32", 0, address, 3)],
            decl_pc,
            function,
        ))
    jump_in, jump_in_target = pick_function_entry(pcmap, functions, "i")
    target_function = functions.at_location(pcmap.at(jump_in_target))
    scenarios.append(("jump into a function", [raw(jump_in, "JUMP", 0, address, 4), raw(jump_in_target, "JUMPDEST", 0, address, 4)], jump_in_target, None))
    jump_out, jump_out_target = pick_function_entry(pcmap, functions, "o")
    scenarios.append(("jump out of a function", [raw(jump_out, "JUMP", 0, address, 2), raw(jump_out_target, "JUMPDEST", 0, address, 2)], jump_out_target, functions.find("WorkshopVault.withdraw")[0]))

    for label, steps, final_pc, seeded in scenarios:
        frame = FakeFrame(pcmap, decl_pcs, artifact, functions, address, final_pc)
        if seeded is not None:
            frame.internal.append(FakeInternalFrame(seeded, final_pc, -1, 0))
        session._frames = [frame]
        session._last_raw = None
        recorded = []
        previous_step = None
        for step in steps:
            # _advance_internal sees the previous event's computation view.
            seen = previous_step if previous_step is not None else step
            frame.computation._stack = SimpleNamespace(values=[0] * len(seen["stack"]))
            before = [internal_json(item) for item in frame.internal]
            session._advance_internal(step)
            recorded.append({"raw": step, "before": before, "after": [internal_json(item) for item in frame.internal]})
            session._last_raw = step
            previous_step = step
        cases.append({"label": label, "initial_previous": None, "steps": recorded})

    # A no-op jump (`pc + 1`) must not create or pop a frame. The previous raw step is
    # the JUMP; the current one is the fallthrough.
    frame = FakeFrame(pcmap, decl_pcs, artifact, functions, address, jump_in + 1)
    session._frames = [frame]
    previous = raw(jump_in, "JUMP", 0, address, 1)
    session._last_raw = previous
    before = [internal_json(item) for item in frame.internal]
    current = raw(jump_in + 1, "PUSH1", 0, address, 1)
    frame.computation._stack = SimpleNamespace(values=[0] * len(previous["stack"]))
    session._advance_internal(current)
    cases.append({
        "label": "a fallthrough jump is ignored",
        "initial_previous": previous,
        "steps": [{"raw": current, "before": before, "after": [internal_json(item) for item in frame.internal]}],
    })
    return cases


def backtrace_cases(project, functions, artifact, pcmap):
    address = bytes.fromhex("22" * 20)
    pcs = [pc for pc in pcmap.pcs if (loc := pcmap.at(pc)) is not None and not loc.is_generated][:40]
    fee = functions.find("WorkshopVault._fee")[0]
    withdraw = functions.find("WorkshopVault.withdraw")[0]

    def frame(pc: int, internals):
        frame = FakeFrame(pcmap, {}, artifact, functions, address, pc)
        frame.internal = internals
        return frame

    def internal(function, call_site_pc, entry_pc):
        return FakeInternalFrame(function, entry_pc, call_site_pc)

    session = RevmDebugSession.__new__(RevmDebugSession)
    session.project = project
    session.functions = functions
    session._frames = [
        frame(pcs[-1], [internal(withdraw, 10, pcs[0]), internal(fee, pcs[5], pcs[6])]),
        frame(pcs[20], []),
    ]
    rows = build_backtrace(session)

    generated_session = RevmDebugSession.__new__(RevmDebugSession)
    generated_session.project = project
    generated_session.functions = functions
    # A generated frame in the middle collapses; one at the top (execution is inside it)
    # stays visible.
    generated_frames = [
        frame(pcs[-1], [internal(withdraw, 10, pcs[0]), internal(None, pcs[3], pcs[4]), internal(fee, pcs[5], pcs[6]), internal(None, pcs[7], pcs[8])]),
    ]
    generated_session._frames = generated_frames
    generated_rows = build_backtrace(generated_session)

    def rows_json(items):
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
            for row in items
        ]

    extra = {
        "rows": rows_json(generated_rows),
        "case": {
            "frames": [
                {"pc": pcs[-1], "internals": [
                    {"ast_id": withdraw.ast_id, "call_site_pc": 10, "entry_pc": pcs[0]},
                    {"ast_id": None, "call_site_pc": pcs[3], "entry_pc": pcs[4]},
                    {"ast_id": fee.ast_id, "call_site_pc": pcs[5], "entry_pc": pcs[6]},
                    {"ast_id": None, "call_site_pc": pcs[7], "entry_pc": pcs[8]},
                ]},
            ],
            "address": address.hex(),
        },
    }
    return {
        "_generated": extra,
        "rows": [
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
        ],
        "case": {
            "frames": [
                {"pc": pcs[-1], "internals": [{"ast_id": withdraw.ast_id, "call_site_pc": 10, "entry_pc": pcs[0]}, {"ast_id": fee.ast_id, "call_site_pc": pcs[5], "entry_pc": pcs[6]}]},
                {"pc": pcs[20], "internals": []},
            ],
            "address": address.hex(),
        },
    }


def breakpoint_cases(project, functions, locals_index, artifact, pcmap):
    source = SimpleNamespace(file_id=0, key="WorkshopVault.sol")
    address = bytes.fromhex("33" * 20)
    frame = FakeFrame(pcmap, {}, artifact, functions, address, 0)
    loc = SimpleNamespace(file_id=0, line=12)

    session = RevmDebugSession.__new__(RevmDebugSession)
    session.breakpoints = BreakpointSet()
    session.frame_locals = lambda *args, **kwargs: []
    session.breakpoints.add_function("withdraw", 0, 12, [100, 104], False, "amount > 0", "WorkshopVault")
    session.breakpoints.add_function("withdraw", 0, 12, [100, 104], False, "amount > 10", "WorkshopVault")
    session.breakpoints.add_line("temporary", 0, 12, [104], True, None, None)
    ignored = session.breakpoints.add_line("ignored", 0, 12, [100], False, None, None)
    ignored.ignore_count = 1
    session.breakpoints.add_pc(999)

    conditions = iter([True, False, RuntimeError("no such variable"), True])
    seen = []

    def hook(_session, _frame, _computation, condition, want_bool=False, bindings=None):
        value = next(conditions)
        if isinstance(value, Exception):
            raise value
        return value

    session._eval_hook = hook
    results = []
    for label in ["first", "second"]:
        hits = session._breakpoint_hits(frame, {"pc": 100, "mnemonic": "PUSH1"}, loc)
        results.append(
            {
                "label": label,
                "hits": list(hits),
                "breakpoints": [
                    {
                        "number": bp.number,
                        "hit_count": bp.hit_count,
                        "ignore_count": bp.ignore_count,
                        "condition_error": bp.condition_error,
                        "enabled": bp.enabled,
                        "pcs": sorted(bp.pcs),
                    }
                    for bp in sorted(session.breakpoints.breakpoints.values(), key=lambda bp: bp.number)
                ],
            }
        )
    return {
        "results": results,
        "setup": [
            {"kind": "function", "location": "withdraw", "file_id": 0, "line": 12, "pcs": [100, 104], "temporary": False, "condition": "amount > 0", "contract": "WorkshopVault"},
            {"kind": "function", "location": "withdraw", "file_id": 0, "line": 12, "pcs": [100, 104], "temporary": False, "condition": "amount > 10", "contract": "WorkshopVault"},
            {"kind": "line", "location": "temporary", "file_id": 0, "line": 12, "pcs": [104], "temporary": True, "condition": None, "contract": None},
            {"kind": "line", "location": "ignored", "file_id": 0, "line": 12, "pcs": [100], "temporary": False, "condition": None, "contract": None, "ignore": 1},
            {"kind": "pc", "pc": 999},
        ],
        "conditions": ["ok:true", "ok:false", "error:no such variable", "ok:true"],
    }


def main() -> None:
    project, functions, locals_index, artifact, pcmap = workshop()
    backtrace = backtrace_cases(project, functions, artifact, pcmap)
    generated = backtrace.pop("_generated")
    payload = {
        "advance": advance_cases(project, functions, locals_index, artifact, pcmap),
        "backtrace": backtrace,
        "generated": generated,
        "breakpoint_hits": breakpoint_cases(project, functions, locals_index, artifact, pcmap),
    }
    REFERENCE.parent.mkdir(parents=True, exist_ok=True)
    REFERENCE.write_text(json.dumps(payload, indent=1, sort_keys=True) + "\n", encoding="utf-8", newline="\n")
    print(f"wrote {REFERENCE}")


if __name__ == "__main__":
    main()
