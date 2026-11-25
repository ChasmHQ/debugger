"""Record console.log decoding for the Rust parity test.

Run with the debugger virtualenv:
    .venv/Scripts/python.exe tests/parity/gen_console_reference.py

Every selector in the console table with representative arguments, plus malformed
payloads (short, bad padding, out-of-range offsets, invalid UTF-8, non-boolean bool).
Writes reference/console.json.
"""

from __future__ import annotations

import json
from itertools import product
from pathlib import Path

from eth_abi import encode as abi_encode
from eth_utils import function_signature_to_4byte_selector

from chasm_debugger.cheatcodes.console import _CONSOLE_EXTRA_SIGS, _CONSOLE_TABLE, decode_console_log

REFERENCE = Path(__file__).resolve().parent / "reference" / "console.json"

SAMPLES = {
    "uint256": [0, 7, 2**256 - 1],
    "int256": [-1, 0, -(2**255), 2**255 - 1],
    "string": ["", "hello world", "ünï [b]"],
    "bool": [True, False],
    "address": ["0x" + "00" * 20, "0x5aaeb6053f3e94c9b9a09f33669435e7ef1beaed"],
    "bytes": [b"", b"\x01\x02", bytes(range(40))],
    "bytes32": [b"\x11" * 32],
}


def payload(signature: str, values: list) -> bytes:
    types = [t for t in signature[signature.index("(") + 1 : -1].split(",") if t]
    return function_signature_to_4byte_selector(signature) + abi_encode(types, values)


def main() -> None:
    cases: list[dict] = []

    def add(data: bytes) -> None:
        cases.append({"data": data.hex(), "line": decode_console_log(data)})

    combos = ("uint256", "string", "bool", "address")
    for size in range(1, 5):
        for index, combo in enumerate(product(combos, repeat=size)):
            values = [SAMPLES[t][(index + position) % len(SAMPLES[t])] for position, t in enumerate(combo)]
            add(payload(f"log({','.join(combo)})", values))
    for signature in _CONSOLE_EXTRA_SIGS:
        types = [t for t in signature[signature.index("(") + 1 : -1].split(",") if t]
        if not types:
            add(payload(signature, []))
            continue
        for value in SAMPLES[types[0]]:
            add(payload(signature, [value]))

    good_string = payload("log(string)", ["hello"])
    good_bool = payload("log(bool)", [True])
    good_address = payload("log(address)", ["0x5aaeb6053f3e94c9b9a09f33669435e7ef1beaed"])
    malformed = [
        b"",
        b"\x01\x02\x03",
        b"\xde\xad\xbe\xef" + b"\x00" * 32,
        good_string[:-1],
        good_string[:4],
        good_string[:-32] + b"hello".ljust(31, b"\x00") + b"\x01",
        good_string[:4] + (2**64).to_bytes(32, "big") + good_string[36:],
        good_string[:4] + (0x1000).to_bytes(32, "big") + good_string[36:],
        good_string[:-32] + b"\xff\xfe".ljust(32, b"\x00"),
        good_bool[:-1] + b"\x02",
        good_bool[:4] + b"\x01" + good_bool[5:],
        good_address[:4] + b"\x01" + good_address[5:],
        payload("log(uint256)", [5]) + b"\x00" * 32,
    ]
    for data in malformed:
        add(data)

    payload_json = {"table_size": len(_CONSOLE_TABLE), "cases": cases}
    REFERENCE.write_text(json.dumps(payload_json, indent=1, sort_keys=True) + "\n", encoding="utf-8", newline="\n")
    print(f"wrote {REFERENCE} ({len(cases)} cases, table {len(_CONSOLE_TABLE)})")


if __name__ == "__main__":
    main()
