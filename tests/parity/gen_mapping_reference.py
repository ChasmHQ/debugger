"""Record the Python reference outputs the Rust port is checked against.

Run with the debugger virtualenv:
    .venv/Scripts/python.exe tests/parity/gen_mapping_reference.py

Writes tests/parity/reference/mapping.json. The Rust test
`rust/debugger/tests/parity_mapping.rs` reads that file, so the comparison is
deterministic and needs no Python at test time.
"""

from __future__ import annotations

import json
from pathlib import Path

from chasm_debugger.disasm import CALL_OPCODES, HALT_OPCODES, OPCODES, disassemble
from chasm_debugger.srcmap import LineIndex, instruction_pcs, parse_source_map

REFERENCE = Path(__file__).resolve().parent / "reference" / "mapping.json"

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
    }
    REFERENCE.parent.mkdir(parents=True, exist_ok=True)
    REFERENCE.write_text(json.dumps(payload, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    print(f"wrote {REFERENCE}")


if __name__ == "__main__":
    main()
