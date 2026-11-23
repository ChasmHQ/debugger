"""Record the evaluator's pure text and binding behaviour for the Rust parity test.

Run with the debugger virtualenv:
    .venv/Scripts/python.exe tests/parity/gen_evaluate_reference.py
"""

from __future__ import annotations

import json
from pathlib import Path

from chasm_debugger.evaluate.bindings import (
    Binding,
    _declared_parameter_type,
    bindings_for,
    msg_bindings,
    rewrite_msg,
    unbindable_reference,
)
from chasm_debugger.evaluate.injection import (
    _abi_type_of,
    _format_value,
    _inject,
    _normalise_type,
    EvalError,
)

REFERENCE = Path(__file__).resolve().parent / "reference" / "evaluate.json"

TYPE_CASES = [
    "uint256",
    "uint256 storage",
    "string memory",
    "string calldata ref",
    "bytes",
    "bool",
    "address payable",
    "address",
    "int_const 5",
    "int_const -1",
    "rational_const 3 / 2",
    "literal_string \"hi\"",
    "contract Token",
    "enum Status",
    "type(uint256)",
    "mapping(address => uint256)",
    "tuple(uint256,uint256)",
    "function (uint256) external",
    "uint256[]",
    "struct Vault.Point",
    "Vault.Point storage pointer",
]

INJECT_SOURCE = """// SPDX-License-Identifier: MIT
pragma solidity ^0.8.20;

contract First {
    uint256 x;
}

contract Second {
    uint256 y;
}
"""

INJECT_CASES = [
    {"expression": "x + 1", "return_type": "uint256", "range": [0, 0], "probe": False, "parameters": ""},
    {"expression": "x + 1", "return_type": None, "range": [0, 0], "probe": False, "parameters": ""},
    {"expression": "x", "return_type": "uint256", "range": [0, 0], "probe": True, "parameters": ""},
    {"expression": "amount - fee", "return_type": "uint256", "range": [0, 0], "probe": False, "parameters": "uint256 amount, uint256 fee"},
]

VALUE_CASES = [
    {"value": True, "abi_type": "bool"},
    {"value": False, "abi_type": "bool"},
    {"value": "hello", "abi_type": "string"},
    {"value": "hello", "abi_type": "bytes"},
    {"value": "0x1111111111111111111111111111111111111111", "abi_type": "address"},
    {"value": b"\x01\x02", "abi_type": "bytes"},
    {"value": [1, "a"], "abi_type": ""},
    {"value": 0, "abi_type": "uint256"},
    {"value": 10**15, "abi_type": "uint256"},
    {"value": 10**15 - 1, "abi_type": "uint256"},
    {"value": 10**27 - 1, "abi_type": "uint256"},
    {"value": 10**18, "abi_type": "uint256"},
    {"value": 2_500_000_000_000_000_000, "abi_type": "uint256"},
    {"value": 10**27, "abi_type": "uint256"},
    {"value": -5, "abi_type": "int256"},
]

LOCAL_CASES = [
    {"name": "amount", "bindable": True, "abi_type": "uint256", "abi_value": 5, "reason": ""},
    {"name": "to", "bindable": True, "abi_type": "address", "abi_value": "0x2222222222222222222222222222222222222222", "reason": ""},
    {"name": "data", "bindable": False, "abi_type": "bytes", "abi_value": b"", "reason": "optimized build"},
]

BIND_CASES = ["amount + fee", "amount + other", "to.balance", "amount", "total", "data.length", "amount + data.length"]

REWRITE_CASES = [
    "msg.data",
    "msg . sig",
    "bytes(\"msg.data\") + msg.data.length",
    "a.msg.data",
    "xmsg.data",
    "msg.sig == msg.data[:4]",
    "msg.datax",
    "'msg.sig'",
]

CALLDATA_CASES = [
    {"calldata": "deadbeef01", "fields": ["sig"]},
    {"calldata": "deadbeef01", "fields": ["data", "sig"]},
    {"calldata": "", "fields": ["sig"]},
    {"calldata": "ab", "fields": ["data"]},
]


def value_json(value):
    if isinstance(value, bool):
        return {"bool": value}
    if isinstance(value, bytes):
        return {"bytes": value.hex()}
    if isinstance(value, int):
        return {"int": str(value)}
    if isinstance(value, str):
        return {"text": value}
    if isinstance(value, (list, tuple)):
        return {"list": [value_json(item) for item in value]}
    raise SystemExit(f"cannot record value {value!r}")


def main() -> None:
    types = []
    for type_string in TYPE_CASES:
        try:
            types.append({"input": type_string, "output": _normalise_type(type_string)})
        except EvalError as error:
            types.append({"input": type_string, "error": str(error)})

    injections = []
    for case in INJECT_CASES:
        injections.append(
            {
                **case,
                "output": _inject(INJECT_SOURCE, case["expression"], case["return_type"], tuple(case["range"]), case["probe"], case["parameters"]),
            }
        )
    injections.append({"expression": "x", "return_type": "uint256", "range": [-1, -1], "probe": False, "parameters": "", "output": _inject("contract A { uint x; }", "x", "uint256", (-1, -1), False, "")})
    try:
        _inject("contract A { uint x;", "x", "uint256", (-1, -1), False, "")
    except EvalError as error:
        injections.append({"expression": "x", "return_type": "uint256", "range": [-1, -1], "probe": False, "parameters": "", "error": str(error)})

    locals_available = [
        type("Local", (), {
            "name": item["name"],
            "bindable": item["bindable"],
            "abi_type": item["abi_type"],
            "abi_value": item["abi_value"],
            "reason": item["reason"],
        })()
        for item in LOCAL_CASES
    ]
    bindings = []
    for expression in BIND_CASES:
        picked = bindings_for(expression, locals_available)
        bindings.append(
            {
                "expression": expression,
                "bindings": [
                    {"name": binding.name, "declared_type": binding.declared_type, "abi_type": binding.abi_type, "value": value_json(binding.value), "parameter": binding.parameter}
                    for binding in picked
                ],
                "unbindable": unbindable_reference(expression, locals_available),
            }
        )

    rewrites = []
    for expression in REWRITE_CASES:
        rewritten, used = rewrite_msg(expression)
        rewrites.append({"input": expression, "output": rewritten, "used": used})

    msgs = []
    for case in CALLDATA_CASES:
        calldata = bytes.fromhex(case["calldata"])
        msgs.append(
            {
                "calldata": case["calldata"],
                "fields": case["fields"],
                "bindings": [
                    {"name": binding.name, "declared_type": binding.declared_type, "abi_type": binding.abi_type, "value": value_json(binding.value)}
                    for binding in msg_bindings(type("Frame", (), {"calldata": calldata})(), case["fields"])
                ],
            }
        )

    declared = [{"input": abi_type, "output": _declared_parameter_type(abi_type)} for abi_type in ["uint256", "address", "string", "bytes", "uint256[]", "(uint256,address)"]]

    payload = {
        "types": types,
        "abi_types": [{"input": declared_type, "output": _abi_type_of(declared_type)} for declared_type in ["uint256", "string memory", "bytes calldata", "Tuple storage"]],
        "injections": injections,
        "values": [{"value": value_json(case["value"]), "abi_type": case["abi_type"], "output": _format_value(case["value"], case["abi_type"])} for case in VALUE_CASES],
        "locals": [
            {**case, "abi_value": value_json(case["abi_value"])}
            for case in LOCAL_CASES
        ],
        "bindings": bindings,
        "rewrites": rewrites,
        "msg_bindings": msgs,
        "declared_parameters": declared,
    }
    REFERENCE.parent.mkdir(parents=True, exist_ok=True)
    REFERENCE.write_text(json.dumps(payload, indent=1, sort_keys=True) + "\n", encoding="utf-8", newline="\n")
    print(f"wrote {REFERENCE}")


if __name__ == "__main__":
    main()
