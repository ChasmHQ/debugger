"""Record the Python reference outputs the Rust port is checked against.

Run with the debugger virtualenv:
    .venv/Scripts/python.exe tests/parity/gen_mapping_reference.py

Writes tests/parity/reference/modules.json. The Rust test
`rust/debugger/tests/parity_mapping.rs` reads that file, so the comparison is
deterministic and needs no Python at test time.
"""

from __future__ import annotations

import json
from pathlib import Path

from chasm_debugger.compile.model import Artifact, Project, SourceFile, _strip_metadata, compare_runtime
from chasm_debugger.disasm import CALL_OPCODES, HALT_OPCODES, OPCODES, disassemble
from chasm_debugger.srcmap import LineIndex, instruction_pcs, parse_source_map

REFERENCE = Path(__file__).resolve().parent / "reference" / "modules.json"

SOURCE_MAPS = [
    "",
    "1:2:0:i:0",
    "1:2:0:i:0;;3:::o;::-1",
    "1:2:0:-:0;x:y:z:-:0",
    "1:2:0",
    "1:2:0:i:0:9:9",
    "a:b:0:ii:0",
    "-1:-2:-3:o:-4",
    " 1 : 2 : 0 : - : 0",
    "5",
    "5:6:7:o:8;",
    "0:0:-1:-:0;1:2:3:i:4;5:6:7:o:8",
]

CODES = [
    "",
    "0x00",
    "0x60015f61dead00",
    "0x5f60017f11111111",
    "0x60",
    "0x7f112233",
    "0x5b5b00",
    "0x5f5f5f",
    "0xfe00",
]

LINE_CASES = [
    {"text": "alpha\nbeta\ngamma", "offsets": [0, 1, 5, 6, 10, 11, 16, 99]},
    {"text": "a\n\nb\n", "offsets": [0, 1, 2, 3, 4, 5]},
    {"text": "", "offsets": [0, 1]},
    {"text": "héllo\nwörld", "offsets": [0, 1, 6, 7, 13]},
]

LINE_RANGES = [
    (0, 5),
    (6, 4),
    (0, 0),
    (0, -3),
    (3, 100),
]

PROGRAM = bytes.fromhex("6001600201")


def cbor_metadata(pairs: list[tuple[str, object]]) -> bytes:
    """Encode the tiny CBOR map solc appends, plus its two-byte length."""
    out = bytes([0xA0 | len(pairs)])
    for key, value in pairs:
        encoded = key.encode()
        out += bytes([0x60 | len(encoded)]) + encoded
        if isinstance(value, bool):
            out += bytes([0xF5 if value else 0xF4])
        elif isinstance(value, int):
            out += bytes([value])
        elif isinstance(value, bytes):
            out += bytes([0x58, len(value)]) + value
        else:
            text = value.encode()
            out += bytes([0x60 | len(text)]) + text
    return out + len(out).to_bytes(2, "big")


METADATA_CODES = {
    "no tail": PROGRAM,
    "short": b"\x00",
    "valid ipfs": PROGRAM + cbor_metadata([("ipfs", b"\x11" * 34)]),
    "valid solc text": PROGRAM + cbor_metadata([("solc", "0.8.28")]),
    "experimental only": PROGRAM + cbor_metadata([("experimental", True)]),
    "unknown key": PROGRAM + cbor_metadata([("foo", 1)]),
    "ipfs wrong size": PROGRAM + cbor_metadata([("ipfs", b"\x11" * 20)]),
    "zero size": PROGRAM + b"\x00\x00",
    "size past code": PROGRAM + b"\xff\xff",
    "truncated tail": PROGRAM + cbor_metadata([("ipfs", b"\x11" * 34)])[:-3],
    "not a map": PROGRAM + bytes([0x01, 0x00, 0x01]),
}


def artifact(name: str, deployed: bytes, immutables: dict | None = None) -> Artifact:
    return Artifact(
        name=name,
        source_key="Parity.sol",
        abi=[],
        bytecode=b"",
        deployed_bytecode=deployed,
        source_map="",
        deployed_source_map="",
        storage_layout={},
        method_identifiers={},
        immutable_references=immutables or {},
    )


def runtime_cases() -> list[dict]:
    body = bytes.fromhex("6001600201") + b"\xaa" * 8
    immutable_body = bytes.fromhex("6001") + b"\x11" * 32 + bytes.fromhex("00")
    cases = []

    compiled = artifact("Plain", body)
    cases.append({"deployed": body.hex(), "reference": body.hex(), "immutables": {}, "result": compare_runtime(compiled, body)})
    cases.append({"deployed": body.hex(), "reference": (body + bytes.fromhex("00")).hex(), "immutables": {}, "result": compare_runtime(compiled, body + b"\x00")})
    same_body_new_metadata = body + cbor_metadata([("ipfs", b"\x22" * 34)])
    cases.append({"deployed": (body + cbor_metadata([("ipfs", b"\x11" * 34)])).hex(), "reference": same_body_new_metadata.hex(), "immutables": {}, "result": compare_runtime(artifact("Meta", body + cbor_metadata([("ipfs", b"\x11" * 34)])), same_body_new_metadata)})

    masked = artifact("Masked", immutable_body, {"Masked": [{"start": 2, "length": 32}]})
    other = bytes.fromhex("6001") + b"\x99" * 32 + bytes.fromhex("00")
    cases.append({"deployed": immutable_body.hex(), "reference": other.hex(), "immutables": {"Masked": [{"start": 2, "length": 32}]}, "result": compare_runtime(masked, other)})
    return cases


def lookup_cases() -> list[dict]:
    immutable_body = bytes.fromhex("6001") + b"\x11" * 32 + bytes.fromhex("00")
    other = bytes.fromhex("6001") + b"\x99" * 32 + bytes.fromhex("00")
    plain = bytes.fromhex("60036004")
    project = Project(
        sources={},
        artifacts={
            "Parity.sol:Plain": artifact("Plain", plain),
            "Parity.sol:Masked": artifact("Masked", immutable_body, {"Masked": [{"start": 2, "length": 32}]}),
        },
        asts={},
        solc_version="0.8.28",
    )
    queries = [plain, plain + b"\x00", immutable_body, other, b"", b"\x60\x00"]
    return [
        {
            "artifacts": {
                "Parity.sol:Plain": {"deployed": plain.hex(), "immutables": {}},
                "Parity.sol:Masked": {"deployed": immutable_body.hex(), "immutables": {"Masked": [{"start": 2, "length": 32}]}},
            },
            "queries": [
                {"code": query.hex(), "found": None if (hit := project.artifact_for_code(query)) is None else hit.qualified_name}
                for query in queries
            ],
        }
    ]


def frames_case() -> dict:
    """FunctionIndex over the real WorkshopVault AST embedded in build-info."""
    from chasm_debugger.compile.importer import load_build_info
    from chasm_debugger.frames import FunctionIndex

    root = Path(__file__).resolve().parents[2]
    project = load_build_info(str(root / "examples" / "web-debugger" / "build-info.json"))
    index = FunctionIndex(project.asts)

    def info(function) -> dict:
        return {
            "name": function.name,
            "kind": function.kind,
            "contract": function.contract,
            "file_id": function.file_id,
            "start": function.start,
            "length": function.length,
            "visibility": function.visibility,
            "state_mutability": function.state_mutability,
            "parameters": [list(pair) for pair in function.parameters],
            "returns": [list(pair) for pair in function.returns],
            "ast_id": function.ast_id,
            "display_name": function.display_name,
            "signature": function.signature,
            "end": function.end,
        }

    offsets = {0, 5, 40, 100, 200}
    for function in index.functions:
        offsets |= {function.start, function.start + function.length - 1, function.start + function.length}
        if function.start > 0:
            offsets.add(function.start - 1)

    return {
        "functions": [info(function) for function in index.functions],
        "contracts": [[file_id, start, end, name] for file_id, ranges in index.contracts.items() for start, end, name in ranges],
        "lookups": [
            {
                "file_id": 0,
                "offset": offset,
                "function": None if (hit := index.at_offset(0, offset)) is None else hit.display_name,
                "contract": index.contract_at(0, offset),
            }
            for offset in sorted(offsets)
        ],
        "finds": {
            name: [function.display_name for function in index.find(name)]
            for name in ["_fee", "WorkshopVault.withdraw", "withdraw", "nope"]
        },
    }


def breakpoints_case() -> dict:
    """A scripted breakpoint/watchpoint session, replayed by the Rust test."""
    from chasm_debugger import breakpoints as bp_mod

    state = bp_mod.BreakpointSet()
    steps: list[dict] = []

    def snapshot() -> dict:
        return {
            "listing": state.listing(),
            "breakpoints": [
                {
                    "number": bp.number,
                    "kind": bp.kind,
                    "location": bp.location,
                    "enabled": bp.enabled,
                    "temporary": bp.temporary,
                    "condition": bp.condition,
                    "ignore_count": bp.ignore_count,
                    "hit_count": bp.hit_count,
                    "file_id": bp.file_id,
                    "line": bp.line,
                    "pcs": sorted(bp.pcs),
                    "opcode": bp.opcode,
                    "contract": bp.contract,
                    "pending": bp.pending,
                    "condition_error": bp.condition_error,
                    "describe": bp.describe(),
                }
                for bp in sorted(state.breakpoints.values(), key=lambda bp: bp.number)
            ],
            "watchpoints": [
                {
                    "number": wp.number,
                    "kind": wp.kind,
                    "expression": wp.expression,
                    "mode": wp.mode,
                    "enabled": wp.enabled,
                    "hit_count": wp.hit_count,
                    "address": None if wp.address is None else wp.address.hex(),
                    "slot": wp.slot,
                    "offset": wp.offset,
                    "size": wp.size,
                    "describe": wp.describe(),
                }
                for wp in sorted(state.watchpoints.values(), key=lambda wp: wp.number)
            ],
            "is_empty": state.is_empty,
            "has_watchpoints": state.has_watchpoints,
        }

    def step(op: dict, result) -> None:
        steps.append({"op": op, "result": result, "state": snapshot()})

    def run(op: dict):
        kind = op["op"]
        if kind == "add_line":
            return state.add_line(op["location"], op["file_id"], op["line"], op["pcs"], op["temporary"], op["condition"], op["contract"]).number
        if kind == "add_function":
            return state.add_function(op["location"], op["file_id"], op["line"], op["pcs"], op["temporary"], op["condition"], op["contract"]).number
        if kind == "add_pc":
            return state.add_pc(op["pc"], op["temporary"], op["condition"]).number
        if kind == "add_opcode":
            return state.add_opcode(op["mnemonic"], op["temporary"], op["condition"]).number
        if kind == "add_watch":
            return state.add_watch(op["expression"], op["kind"], op["mode"], None if op["address"] is None else bytes.fromhex(op["address"]), op["slot"], op["offset"], op["size"]).number
        if kind == "match":
            return [bp.number for bp in state.match(op["pc"], op["mnemonic"], op["file_id"], op["line"], op["contract"])]
        if kind == "resolve_pending":
            return [bp.number for bp in state.resolve_pending(op["file_id"], op["line"], op["pcs"])]
        if kind == "set_enabled":
            return state.set_enabled(op["number"], op["enabled"])
        if kind == "remove":
            return state.remove(op["number"])
        if kind == "clear":
            state.clear()
            return None
        raise SystemExit(f"unknown breakpoint op {kind}")

    operations = [
        {"op": "add_line", "location": "Bank.sol:12", "file_id": 0, "line": 12, "pcs": [100, 104], "temporary": False, "condition": "x > 0", "contract": "Bank"},
        {"op": "add_function", "location": "Bank._fee", "file_id": 0, "line": 30, "pcs": [200], "temporary": False, "condition": None, "contract": "Bank"},
        {"op": "add_pc", "pc": 264, "temporary": False, "condition": None},
        {"op": "add_opcode", "mnemonic": "sstore", "temporary": False, "condition": None},
        {"op": "add_line", "location": "Pending.sol:9", "file_id": 0, "line": 9, "pcs": [], "temporary": False, "condition": None, "contract": None},
        {"op": "add_watch", "expression": "balances[who]", "kind": "storage", "mode": "w", "address": "11" * 20, "slot": 3, "offset": None, "size": 32},
        {"op": "add_watch", "expression": "mem[0x40]", "kind": "memory", "mode": "a", "address": None, "slot": None, "offset": 64, "size": 32},
        {"op": "match", "pc": 100, "mnemonic": "PUSH1", "file_id": 0, "line": 12, "contract": "Bank"},
        {"op": "match", "pc": 100, "mnemonic": "PUSH1", "file_id": 0, "line": 12, "contract": "Other"},
        {"op": "match", "pc": 200, "mnemonic": "JUMPDEST", "file_id": 0, "line": 30, "contract": None},
        {"op": "match", "pc": 264, "mnemonic": "PUSH1", "file_id": 0, "line": 0, "contract": None},
        {"op": "match", "pc": 0, "mnemonic": "SSTORE", "file_id": 0, "line": 0, "contract": None},
        {"op": "resolve_pending", "file_id": 0, "line": 9, "pcs": [9]},
        {"op": "set_enabled", "number": 2, "enabled": False},
        {"op": "match", "pc": 200, "mnemonic": "JUMPDEST", "file_id": 0, "line": 30, "contract": "Bank"},
        {"op": "set_enabled", "number": None, "enabled": True},
        {"op": "remove", "number": 3},
        {"op": "remove", "number": 999},
        {"op": "clear"},
    ]
    for operation in operations:
        step(operation, run(operation))
    return {"steps": steps}


def locals_case() -> dict:
    """The static locals index over the WorkshopVault AST, plus declaration pcs."""
    from chasm_debugger.compile.importer import load_build_info
    from chasm_debugger.locals import LocalsIndex, declaration_pcs, referenced_names
    from chasm_debugger.srcmap import PcMap

    root = Path(__file__).resolve().parents[2]
    project = load_build_info(str(root / "examples" / "web-debugger" / "build-info.json"))
    index = LocalsIndex(project.asts)

    def var_json(var) -> dict:
        return {
            "ast_id": var.ast_id,
            "name": var.name,
            "type_string": var.type_string,
            "location": var.location,
            "kind": var.kind,
            "file_id": var.file_id,
            "start": var.start,
            "length": var.length,
            "scope_start": var.scope_start,
            "scope_end": var.scope_end,
            "statement_start": var.statement_start,
            "statement_end": var.statement_end,
            "function_id": var.function_id,
            "index": var.index,
            "end": var.end,
            "slots": var.slots,
            "display_type": var.display_type,
            "modifier_owned": index.owned_by_modifier(var),
        }

    functions = []
    for function_id in sorted(index.by_function):
        entry = index.by_function[function_id]
        functions.append(
            {
                "function_id": function_id,
                "params": [var_json(var) for var in entry.params],
                "returns": [var_json(var) for var in entry.returns],
                "body": [var_json(var) for var in entry.body],
            }
        )

    entries = [(function_id, entry) for function_id, entry in sorted(index.by_function.items())]
    offsets = set()
    for _, entry in entries:
        for var in entry.all:
            offsets |= {var.start, var.start - 1, var.start + var.length, var.scope_end - 1, var.scope_end}
    visible = []
    for function_id, _ in entries:
        for offset in sorted(offsets):
            visible.append(
                {
                    "function_id": function_id,
                    "offset": offset,
                    "vars": [var.ast_id for var in index.visible(function_id, offset)],
                }
            )

    artifact = project.artifact("WorkshopVault")
    line_indexes = {source.file_id: LineIndex(source.text) for source in project.sources.values() if source.file_id >= 0}
    pc_map = PcMap(artifact.deployed_bytecode, artifact.deployed_source_map, line_indexes)
    declarations = declaration_pcs(pc_map, index)

    from chasm_debugger.locals.layout import stack_slots

    slot_cases = [
        ("uint256", "default"),
        ("bool", "default"),
        ("string", "memory"),
        ("string", "calldata"),
        ("bytes", "calldata"),
        ("uint256[]", "calldata"),
        ("uint256[]", "memory"),
        ("function () external", "default"),
        ("function () internal", "default"),
        ("", "default"),
        ("  uint256   storage  ", "default"),
    ]

    return {
        "functions": functions,
        "by_range": [
            {
                "file_id": var.file_id,
                "start": var.start,
                "length": var.length,
                "ast_id": None if (found := index.at_range(var.file_id, var.start, var.length)) is None else found.ast_id,
            }
            for _, entry in entries
            for var in entry.all
        ],
        "by_ast_id": [
            {"ast_id": var.ast_id, "name": var.name}
            for _, entry in entries
            for var in entry.all
        ],
        "visible": visible,
        "declarations": [{"pc": pc, "ast_id": var.ast_id} for pc, var in sorted(declarations.items())],
        "referenced": {
            expression: sorted(referenced_names(expression))
            for expression in ["balances[msg.sender] + 100 ether", "a.b + c", "$stack[3] + _x", "ü + x", "a1_b$c", "msg.sender"]
        },
        "slots": {f"{type_string}|{location}": stack_slots(type_string, location) for type_string, location in slot_cases},
    }


SHADOW_AST = {
    "Shadow.sol": {
        "nodeType": "SourceUnit", "id": 100, "src": "0:400:0",
        "nodes": [{
            "nodeType": "ContractDefinition", "id": 101, "name": "Shadow", "src": "0:400:0",
            "nodes": [{
                "nodeType": "FunctionDefinition", "id": 102, "name": "f", "kind": "function", "src": "10:300:0",
                "parameters": {"parameters": [
                    {"nodeType": "VariableDeclaration", "id": 110, "name": "x", "scope": 102, "src": "20:9:0",
                     "storageLocation": "default", "typeDescriptions": {"typeString": "uint256"}}
                ]},
                "returnParameters": {"parameters": [
                    {"nodeType": "VariableDeclaration", "id": 111, "name": "x", "scope": 102, "src": "40:9:0",
                     "storageLocation": "default", "typeDescriptions": {"typeString": "uint256"}}
                ]},
                "body": {"nodeType": "Block", "id": 103, "src": "60:240:0", "statements": [
                    {"nodeType": "VariableDeclarationStatement", "id": 120, "src": "70:20:0", "declarations": [
                        {"nodeType": "VariableDeclaration", "id": 112, "name": "y", "scope": 103, "src": "70:9:0",
                         "storageLocation": "default", "typeDescriptions": {"typeString": "uint256"}}
                    ]},
                    {"nodeType": "Block", "id": 104, "src": "100:50:0", "statements": [
                        {"nodeType": "VariableDeclarationStatement", "id": 121, "src": "105:20:0", "declarations": [
                            {"nodeType": "VariableDeclaration", "id": 113, "name": "y", "scope": 104, "src": "105:9:0",
                             "storageLocation": "default", "typeDescriptions": {"typeString": "uint256"}}
                        ]}
                    ]}
                ]}
            }]
        }]
    }
}


def shadow_case() -> dict:
    from chasm_debugger.locals import LocalsIndex

    index = LocalsIndex(SHADOW_AST)
    return {
        "ast": SHADOW_AST,
        "visible": [
            {"offset": offset, "vars": [var.ast_id for var in index.visible(102, offset)]}
            for offset in [15, 25, 45, 65, 80, 110, 120, 149, 150, 200, 299, 300]
        ],
    }


def code_index_case() -> dict:
    """A synthetic source-mapped program, so stop-line lookups are differential too."""
    from chasm_debugger.session.code import CodeIndex

    class Breakpoints:
        breakpoints: dict = {}

    code = bytes.fromhex("6001600201 00")
    source_map = "2:1:0:-:0;4:1:0:-:0;0:1:0:-:0;2:1:0:-:0"
    text = "a\nb\nc\n"
    source = SourceFile(key="Parity.sol", abs_path="/tmp/workspace/Parity.sol", text=text, file_id=0)
    contract = Artifact(
        name="Synth",
        source_key="Parity.sol",
        abi=[],
        bytecode=b"",
        deployed_bytecode=code,
        source_map="",
        deployed_source_map=source_map,
        storage_layout={},
        method_identifiers={},
    )
    project = Project(sources={"Parity.sol": source}, artifacts={"Parity.sol:Synth": contract}, asts={}, solc_version="0.8.28")
    index = CodeIndex(project, {0: LineIndex(text)}, None, Breakpoints())
    return {
        "code": code.hex(),
        "source_map": source_map,
        "text": text,
        "file_id": 0,
        "file_lookups": {
            name: index.file_id_for(name)
            for name in ["Parity.sol", "workspace/Parity.sol", "ty.sol", "Nope.sol"]
        },
        "lines": [
            {"line": line, "snapped": (resolved := index.resolve_line(0, line))[0], "pcs": resolved[1]}
            for line in range(0, 6)
        ],
    }


def entries(source_map: str) -> list[dict]:
    return [
        {
            "start": entry.start,
            "length": entry.length,
            "file_id": entry.file_id,
            "jump": entry.jump,
            "modifier_depth": entry.modifier_depth,
            "is_generated": entry.is_generated,
        }
        for entry in parse_source_map(source_map)
    ]


def instructions(code: bytes) -> list[dict]:
    return [
        {
            "pc": instruction.pc,
            "opcode": instruction.opcode,
            "mnemonic": instruction.mnemonic,
            "immediate": None if instruction.immediate is None else instruction.immediate.hex(),
            "render": instruction.render(),
            "text": str(instruction),
        }
        for instruction in disassemble(code)
    ]


def main() -> None:
    payload = {
        "source_maps": [
            {"input": source_map, "entries": entries(source_map)}
            for source_map in SOURCE_MAPS
        ],
        "codes": [
            {
                "code": code.hex(),
                "pcs": instruction_pcs(code),
                "instructions": instructions(code),
            }
            for code in (bytes.fromhex(code.removeprefix("0x")) for code in CODES)
        ],
        "line_indexes": [
            {
                "text": case["text"],
                "offsets": case["offsets"],
                "line_count": (index := LineIndex(case["text"])).line_count,
                "line_col": [list(index.line_col(offset)) for offset in case["offsets"]],
                "line_ranges": [list(index.line_range(*args)) for args in LINE_RANGES],
                "offsets_of_lines": [index.offset_of_line(line) for line in (0, 1, 2, 99)],
            }
            for case in LINE_CASES
        ],
        "opcodes": {
            "names": {str(opcode): name for opcode, name in OPCODES.items()},
            "call_opcodes": sorted(CALL_OPCODES),
            "halt_opcodes": sorted(HALT_OPCODES),
        },
        "metadata": [
            {"name": name, "code": code.hex(), "stripped": _strip_metadata(code).hex()}
            for name, code in METADATA_CODES.items()
        ],
        "runtime": runtime_cases(),
        "lookups": lookup_cases(),
        "code_index": code_index_case(),
        "frames": frames_case(),
        "breakpoints": breakpoints_case(),
        "locals": locals_case(),
        "shadow": shadow_case(),
    }
    REFERENCE.parent.mkdir(parents=True, exist_ok=True)
    REFERENCE.write_text(json.dumps(payload, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    print(f"wrote {REFERENCE}")


if __name__ == "__main__":
    main()
