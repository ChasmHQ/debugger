"""Record `eth_abi.decode` outcomes for the Rust ABI decoder (`abi_decode.rs`).

Run with the debugger virtualenv:
    .venv/Scripts/python.exe tests/parity/gen_abi_reference.py

Valid encodings of nested tuples, fixed and dynamic arrays, wide ints and bytes, plus
corruptions of each (truncation, a flipped padding byte, a bad pointer, invalid UTF-8)
from a fixed seed. Each case records `repr()` and `str()` of every decoded value, or
that decoding failed. Writes reference/abi.json.
"""

from __future__ import annotations

import json
import random
from pathlib import Path

from eth_abi import decode, encode

REFERENCE = Path(__file__).resolve().parent / "reference" / "abi.json"

VALUES = [
    (["uint256", "int256", "int200", "int128", "int8", "uint8"], [2**256 - 1, -(2**255), -(2**199) + 5, 2**127 - 1, -1, 255]),
    (["address", "bool", "bytes4", "bytes32"], ["0x" + "ab" * 20, True, b"\x01\x02\x03\x04", b"\xff" * 32]),
    (["string", "bytes", "string"], ["héllo", b"\x00\xff'\"", ""]),
    (["(uint256,string)[]"], [[(1, "a"), (2, "bb")]]),
    (["(address,bytes)", "uint8[2][]"], [("0x" + "11" * 20, b"\x00\xff"), [[1, 2], [3, 4]]]),
    (["uint256[]", "string[]", "bytes[2]"], [[], ["x", "yz"], [b"a", b""]]),
    (["((uint256,int8),bool)[3]"], [[((1, -1), True), ((2, -2), False), ((3, 3), True)]]),
    (["(uint256)"], [(7,)]),
    (["int256[]", "(string,(bytes,uint16[]))"], [[-5, 5], ("s", (b"b", [1, 2, 65535]))]),
]


def outcome(types: list[str], data: bytes) -> dict:
    try:
        values = decode(types, data)
    except Exception as error:
        return {"ok": False, "error": type(error).__name__}
    return {"ok": True, "repr": [repr(value) for value in values], "str": [str(value) for value in values]}


def main() -> None:
    rng = random.Random(20261202)
    cases = []
    for types, values in VALUES:
        data = encode(types, values)
        cases.append({"types": types, "data": data.hex(), **outcome(types, data)})
        variants = [data[:-1], data[:-32] if len(data) > 32 else data[:1], data + b"\x00" * 32]
        for _ in range(12):
            corrupt = bytearray(data)
            index = rng.randrange(len(corrupt))
            corrupt[index] ^= 1 << rng.randrange(8)
            variants.append(bytes(corrupt))
        for variant in variants:
            cases.append({"types": types, "data": variant.hex(), **outcome(types, variant)})
    # Bad pointers and invalid UTF-8, built by hand.
    word = lambda value: value.to_bytes(32, "big")  # noqa: E731
    for types, data in [
        (["string"], word(32) + word(2) + b"\xff\xfe" + b"\x00" * 30),
        (["string"], word(0) + word(2) + b"ab" + b"\x00" * 30),
        (["string"], word(4096) + word(2)),
        (["uint256[]"], word(64) + word(0) + word(1) + word(5)),
        (["bytes"], word(32) + word(2) + b"ab" + b"\x00" * 29 + b"\x01"),
        (["bool"], word(2)),
        (["address"], b"\x01" * 32),
        (["uint256", "uint256"], word(1) + word(2) + word(3)),
        (["uint256[]"], word(32) + word(2**64)),
        # A dynamic item pointing back into the offsets reads as "" unless the array's
        # pointers are validated.
        (["string[]"], word(32) + word(2) + word(0) + word(64) + word(0)),
        # The head of (uint256[2],string) is three words, not two.
        (["uint256[2]", "string"], word(1) + word(2) + word(64) + b"\x00" * 64),
        (["uint256[2]", "string"], word(1) + word(2) + word(96) + word(1) + b"a" + b"\x00" * 31),
    ]:
        cases.append({"types": types, "data": data.hex(), **outcome(types, data)})
    REFERENCE.write_text(json.dumps({"cases": cases}, indent=1, ensure_ascii=False) + "\n", encoding="utf-8", newline="\n")
    print(f"{len(cases)} cases, {sum(case['ok'] for case in cases)} decode; wrote {REFERENCE}")


if __name__ == "__main__":
    main()
