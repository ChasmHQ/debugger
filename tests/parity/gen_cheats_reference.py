"""Record the Foundry cheatcode engine for the Rust parity test.

Run with the debugger virtualenv:
    .venv/Scripts/python.exe tests/parity/gen_cheats_reference.py

The corpus calls every registered selector at least once against a deterministic
in-memory fake chain (the same fake `MemoryHost` implements on the Rust side), then
walks the error paths: bad selectors, short calldata, malformed ABI, handler errors
and every assertion formatting branch. Each case records the calldata, caller, output
or error text, and the whole mutable state afterwards, so cross-call behaviour (prank
persistence, nonces, `setEnv`, RNG advancement) is compared too.

Writes reference/cheats.json.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from unittest.mock import patch

from eth_abi import encode as abi_encode
from eth_utils import function_signature_to_4byte_selector

from chasm_debugger.cheatcodes import (
    CheatArg,
    CheatError,
    CheatState,
    apply_cheat,
    cheat_name,
    encode_cheat_call,
    format_cheat_result,
    is_cheat_literal,
    parse_cheat_arg,
    registry,
)
from chasm_debugger.cheatcodes.registry import _fmt

REFERENCE = Path(__file__).resolve().parent / "reference" / "cheats.json"

CALLER = b"\x11" * 20
ADDRESS_A = "0x" + "11" * 20
ADDRESS_B = "0x" + "22" * 20
ADDRESS_C = "0x" + "ab" * 20
HASH = bytes(range(32))
SALT = b"\x42" * 32
INIT_HASH = b"\x24" * 32
MNEMONIC = "test test test test test test test test test test test junk"
BAD_CHECKSUM_MNEMONIC = "zoo " * 11 + "test"

# The fake environment, patched over os.environ for the whole run.
FIXED_ENV = {
    "ENV_UINT": "42",
    "ENV_INT": "-7",
    "ENV_BOOL": "true",
    "ENV_ADDRESS": "0x" + "ab" * 20,
    "ENV_BYTES32": "0x" + "11" * 31 + "22",
    "ENV_BYTES": "0x1234",
    "ENV_STRING": "hello",
    "ENV_UINT_LIST": "1,2,3",
    "ENV_INT_LIST": "-1, -2",
    "ENV_BOOL_LIST": "true,false",
    "ENV_ADDRESS_LIST": "0x" + "ab" * 20 + ",0x" + "cd" * 20,
    "ENV_BYTES32_LIST": "0x" + "11" * 32 + ",0x" + "22" * 32,
    "ENV_BYTES_LIST": "0x01,0x0203",
    "ENV_STRING_LIST": "a, b ,c",
}


class FakeExecutionContext:
    """`_RevmExecutionContext` on an in-memory chain."""

    def __init__(self) -> None:
        self._block_number = 1
        self._timestamp = 1000
        self._base_fee_per_gas = 7
        self._chain_id = 31337
        self._coinbase = b"\x00" * 20
        self._mix_hash = b"\x00" * 32
        self._difficulty = 0

    @property
    def block_number(self) -> int:
        return self._block_number

    @property
    def timestamp(self) -> int:
        return self._timestamp

    @property
    def chain_id(self) -> int:
        return self._chain_id


class FakeState:
    """The Python mirror of the Rust `MemoryHost`."""

    def __init__(self) -> None:
        self.execution_context = FakeExecutionContext()
        self.balances: dict[bytes, int] = {}
        self.code: dict[bytes, bytes] = {}
        self.storage: dict[tuple[bytes, int], int] = {}
        self.nonces: dict[bytes, int] = {}
        self.warm: set[tuple[bytes, int]] = set()

    def get_balance(self, address: bytes) -> int:
        return self.balances.get(address, 0)

    def set_balance(self, address: bytes, value: int) -> None:
        self.balances[address] = value

    def get_code(self, address: bytes) -> bytes:
        return self.code.get(address, b"")

    def set_code(self, address: bytes, code: bytes) -> None:
        self.code[address] = code

    def get_storage(self, address: bytes, slot: int) -> int:
        return self.storage.get((address, slot), 0)

    def set_storage(self, address: bytes, slot: int, value: int) -> None:
        self.storage[(address, slot)] = value

    def get_nonce(self, address: bytes) -> int:
        return self.nonces.get(address, 0)

    def set_nonce(self, address: bytes, value: int) -> None:
        self.nonces[address] = value

    def mark_storage_warm(self, address: bytes, slot: int) -> None:
        self.warm.add((address, slot))


def snapshot(cheats: CheatState, state: FakeState) -> dict:
    context = state.execution_context
    prank = cheats.prank
    return {
        "balances": sorted([[address.hex(), str(value)] for address, value in state.balances.items()]),
        "code": sorted([[address.hex(), code.hex()] for address, code in state.code.items()]),
        "nonces": sorted([[address.hex(), str(value)] for address, value in state.nonces.items()]),
        "storage": sorted([[address.hex(), str(slot), str(value)] for (address, slot), value in state.storage.items()]),
        "warm": sorted([[address.hex(), str(slot)] for address, slot in state.warm]),
        "block": {
            "number": str(context._block_number),
            "timestamp": str(context._timestamp),
            "base_fee": str(context._base_fee_per_gas),
            "chain_id": str(context._chain_id),
            "coinbase": bytes(context._coinbase).hex(),
            "prevrandao": bytes(context._mix_hash).hex(),
            "difficulty": str(context._difficulty),
        },
        "env": sorted([[name, value] for name, value in os.environ.items()]),
        "labels": sorted([[address.hex(), label] for address, label in cheats.labels.items()]),
        "prank": None
        if prank is None
        else {
            "caller": None if prank.caller is None else prank.caller.hex(),
            "new_sender": prank.new_sender.hex(),
            "persistent": prank.persistent,
            "new_origin": None if prank.new_origin is None else prank.new_origin.hex(),
            "delegate": prank.delegate,
        },
        "seed": str(cheats.seed),
        "console_lines": list(cheats.console_lines),
    }


def call(cheats: CheatState, state: FakeState, data: bytes, caller: bytes | None) -> dict:
    try:
        output = apply_cheat(cheats, state, data, caller)
        error = None
        output_hex = output.hex()
    except CheatError as exc:
        error = str(exc)
        output_hex = None
    except Exception as exc:  # mirrors the session's f"{type(exc).__name__}: {exc}"
        error = f"{type(exc).__name__}: {exc}"
        output_hex = None
    return {"calldata": data.hex(), "caller": None if caller is None else caller.hex(), "output": output_hex, "error": error, "state_after": snapshot(cheats, state)}


def encode(signature: str, values: list) -> bytes:
    types = [kind.strip() for kind in signature[signature.index("(") + 1 : -1].split(",") if kind.strip()]
    return function_signature_to_4byte_selector(signature) + (abi_encode(types, values) if types else b"")


def sample(type_name: str) -> object:
    if type_name == "address":
        return ADDRESS_A
    if type_name == "bool":
        return True
    if type_name == "uint256":
        return 1
    if type_name == "uint64":
        return 5
    if type_name == "uint32":
        return 1
    if type_name == "int256":
        return -1
    if type_name == "bytes32":
        return b"\x11" * 32
    if type_name == "bytes":
        return b"\x01\x02"
    if type_name == "string":
        return "sample"
    if type_name.endswith("[]"):
        return [sample(type_name[:-2])]
    raise AssertionError(type_name)


def assertion_values(name: str, types: list[str]) -> list:
    if name in ("assertTrue", "assertFalse"):
        values = [name == "assertTrue"]
        if len(types) > 1:
            values.append("msg")
        return values
    decimal = "Decimal" in name
    approximate = name.startswith("assertApprox")
    equality = name in ("assertEq", "assertNotEq") or name in ("assertEqDecimal", "assertNotEqDecimal")
    if approximate:
        if decimal:
            limit, decimals = (0, 2)
            values = [1000, 1000, limit, decimals]
        else:
            values = [100, 100, 0]
        if len(types) > (4 if decimal else 3):
            values.append("msg")
        return values
    if equality:
        equal = name.startswith("assertEq")
        kind = types[0]
        if kind == "bool":
            left, right = True, (True if equal else False)
        elif kind == "uint256":
            left, right = 1, (1 if equal else 2)
        elif kind == "int256":
            left, right = -1, (-1 if equal else 2)
        elif kind == "address":
            left, right = ADDRESS_A, (ADDRESS_A if equal else ADDRESS_B)
        elif kind == "bytes32":
            left, right = b"\x11" * 32, (b"\x11" * 32 if equal else b"\x22" * 32)
        elif kind == "string":
            left, right = "same", ("same" if equal else "different")
        elif kind == "bytes":
            left, right = b"\x01", (b"\x01" if equal else b"\x02")
        elif kind == "uint256[]":
            left, right = [1, 2], ([1, 2] if equal else [3])
        elif kind == "int256[]":
            left, right = [-1, 2], ([-1, 2] if equal else [3])
        elif kind == "bool[]":
            left, right = [True, False], ([True, False] if equal else [True])
        elif kind == "address[]":
            left, right = [ADDRESS_A], ([ADDRESS_A] if equal else [ADDRESS_B])
        elif kind == "bytes32[]":
            left, right = [b"\x11" * 32], ([b"\x11" * 32] if equal else [b"\x22" * 32])
        elif kind == "string[]":
            left, right = ["a", "b"], (["a", "b"] if equal else ["c"])
        elif kind == "bytes[]":
            left, right = [b"\x01"], ([b"\x01"] if equal else [b"\x02"])
        else:
            raise AssertionError(kind)
        values = [left, right]
        if decimal:
            values.append(2 if kind != "int256" else 0)
        if len(types) > (3 if decimal else 2):
            values.append("msg")
        return values
    # ordering
    decreasing = name.startswith(("assertGt", "assertGe"))
    kind = types[0]
    base = 1000 if decimal else 1
    values = [base * 2, base] if decreasing else [base, base * 2]
    if decimal:
        values.append(2)
    if len(types) > (3 if decimal else 2):
        values.append("msg")
    return values


def spec_values(spec) -> list:
    name = spec.name
    types = spec.arg_types
    if name.startswith("assert"):
        return assertion_values(name, types)
    if name == "warp":
        return [1_700_000_001]
    if name == "roll":
        return [12_345_678]
    if name == "fee":
        return [1_000_000_000]
    if name == "chainId":
        return [31_337]
    if name == "coinbase":
        return [ADDRESS_A]
    if name == "deal":
        return [ADDRESS_A, 10**18]
    if name == "etch":
        return [ADDRESS_A, b"\x60\x00\x60\x00\x00"]
    if name == "store":
        return [ADDRESS_A, b"\x11" * 32, b"\x22" * 32]
    if name == "load":
        return [ADDRESS_A, b"\x11" * 32]
    if name in ("prank", "startPrank"):
        values = [ADDRESS_A]
        if "address" in types[1:]:
            values.append(ADDRESS_B)
        if types[-1] == "bool":
            values.append(True)
        return values
    if name == "stopPrank":
        return []
    if name in ("addr", "rememberKey"):
        return [2]
    if name == "sign":
        return [2, HASH]
    if name == "assume":
        return [True]
    if name == "label":
        return [ADDRESS_B, "label-b"]
    if name == "getLabel":
        return [ADDRESS_A]
    if name == "getNonce":
        return [ADDRESS_A]
    if name == "setNonce":
        return [ADDRESS_A, 5]
    if name == "setNonceUnsafe":
        return [ADDRESS_A, 9]
    if name == "resetNonce":
        return [ADDRESS_A]
    if name == "prevrandao":
        return [b"\x33" * 32] if types[0] == "bytes32" else [123]
    if name == "difficulty":
        return [456]
    if name in ("getBlockNumber", "getBlockTimestamp", "getChainId", "pauseGasMetering", "resumeGasMetering", "resetGasMetering", "randomAddress", "randomBool", "randomBytes4", "randomBytes8"):
        return []
    if name == "warmSlot":
        return [ADDRESS_A, b"\x11" * 32]
    if name == "skip":
        return [True] if len(types) == 1 else [True, "not today"]
    if name == "setSeed":
        return [123_456_789]
    if name == "randomUint":
        if types == ["uint256"]:
            return [16]
        if types == ["uint256", "uint256"]:
            return [10, 20]
        return []
    if name == "randomInt":
        return [8] if types else []
    if name == "randomBytes":
        return [4]
    if name == "toString":
        kind = types[0]
        return {
            "address": [ADDRESS_C],
            "uint256": [42],
            "int256": [-42],
            "bytes32": [b"\x11" * 32],
            "bytes": [b"\x01\x02\x03"],
            "bool": [True],
        }[kind]
    if name == "parseUint":
        return ["0x2a"]
    if name == "parseInt":
        return ["-7"]
    if name == "parseBool":
        return ["true"]
    if name == "parseAddress":
        return [ADDRESS_C]
    if name == "parseBytes":
        return ["0x0102"]
    if name == "parseBytes32":
        return ["0x" + "11" * 32]
    if name in ("toBase64", "toBase64URL"):
        return [b"\x00\x01\xfe\xff"] if types[0] == "bytes" else ["hi there"]
    if name == "toLowercase":
        return ["MiXeD Case"]
    if name == "toUppercase":
        return ["MiXeD Case"]
    if name == "trim":
        return ["  trim me  "]
    if name == "replace":
        return ["a-b-a", "a", "x"]
    if name == "contains":
        return ["hello world", "world"]
    if name == "indexOf":
        return ["hello world", "world"]
    if name == "split":
        return ["a,b,,c", ","]
    if name == "computeCreateAddress":
        return [ADDRESS_A, 7]
    if name == "computeCreate2Address":
        return [SALT, INIT_HASH, ADDRESS_C] if len(types) == 3 else [SALT, INIT_HASH]
    if name == "envExists":
        return ["ENV_UINT"]
    if name == "setEnv":
        return ["CHEAT_NEW", "newval"]
    if name.startswith("envOr"):
        if len(types) == 2:
            defaults = {"bool": True, "uint256": 99, "int256": -5, "address": "0x" + "cd" * 20, "bytes32": b"\x33" * 32, "bytes": b"\xaa\xbb", "string": "fallback"}
            return ["MISSING_ENV", defaults[types[1]]]
        defaults = {
            "bool[]": [True, False],
            "uint256[]": [1, 2],
            "int256[]": [-1, 2],
            "address[]": [ADDRESS_A, ADDRESS_B],
            "bytes32[]": [b"\x33" * 32],
            "bytes[]": [b"\x01"],
            "string[]": ["x", "y"],
        }
        return ["MISSING_ENV", ",", defaults[types[2]]]
    if name.startswith("env"):
        kind = name[3:]
        key = {
            "Uint": "ENV_UINT",
            "Int": "ENV_INT",
            "Address": "ENV_ADDRESS",
            "Bool": "ENV_BOOL",
            "Bytes32": "ENV_BYTES32",
            "Bytes": "ENV_BYTES",
            "String": "ENV_STRING",
        }[kind]
        if len(types) == 1:
            return [key]
        return [key + "_LIST", ","]
    if name == "deriveKey":
        return [MNEMONIC, 0] if len(types) == 2 else [MNEMONIC, "m/44'/60'/0'/0/", 1]
    if name == "signCompact":
        return [2, HASH]
    if name == "createWallet":
        if types == ["uint256"]:
            return [3]
        if types == ["string"]:
            return ["alice"]
        return [4, "bob"]
    return [sample(kind) for kind in types]


def main() -> None:
    fixed_env = dict(FIXED_ENV)
    with patch.dict(os.environ, fixed_env, clear=True):
        cheats = CheatState()
        state = FakeState()
        initial = snapshot(cheats, state)
        cases: list[dict] = []
        covered: set[bytes] = set()

        # ---- every registered selector, once -------------------------------
        for spec in registry.all_specs():
            values = spec_values(spec)
            data = encode(spec.signature, values)
            covered.add(data[:4])
            cases.append(call(cheats, state, data, CALLER))

        # ---- selector / calldata shape errors ------------------------------
        for data in [b"", b"\x01", b"\x01\x02\x03", bytes.fromhex("deadbeef"), bytes.fromhex("ffffffff") + b"\x00" * 32]:
            cases.append(call(cheats, state, data, CALLER))

        # ---- ABI decoding errors -------------------------------------------
        warp = function_signature_to_4byte_selector("warp(uint256)")
        for body in [b"", b"\x00" * 31, (5).to_bytes(32, "big") + b"\x00" * 32]:
            cases.append(call(cheats, state, warp + body, CALLER))
        assume = function_signature_to_4byte_selector("assume(bool)")
        cases.append(call(cheats, state, assume + (2).to_bytes(32, "big"), CALLER))
        cases.append(call(cheats, state, assume + b"\x00" * 31 + b"\x01", CALLER))
        label = function_signature_to_4byte_selector("label(address,string)")
        dirty_address = b"\x01" + b"\x00" * 31
        tail = abi_encode(["string"], ["x"])
        cases.append(call(cheats, state, label + dirty_address + tail, CALLER))
        cases.append(call(cheats, state, label + b"\x00" * 12 + b"\x22" * 20 + (0).to_bytes(32, "big") + tail, CALLER))
        parse_bool = function_signature_to_4byte_selector("parseBool(string)")
        cases.append(call(cheats, state, parse_bool + abi_encode(["string"], ["true"]), CALLER))
        invalid_utf8 = (32).to_bytes(32, "big") + (2).to_bytes(32, "big") + b"\xff\xfe".ljust(32, b"\x00")
        cases.append(call(cheats, state, parse_bool + invalid_utf8, CALLER))
        short_len = (32).to_bytes(32, "big") + (1000).to_bytes(32, "big")
        cases.append(call(cheats, state, parse_bool + short_len, CALLER))
        dirty_pad = (32).to_bytes(32, "big") + (2).to_bytes(32, "big") + b"ab" + b"\x01" + b"\x00" * 29
        cases.append(call(cheats, state, parse_bool + dirty_pad, CALLER))
        derive = function_signature_to_4byte_selector("deriveKey(string,uint32)")
        cases.append(call(cheats, state, derive + abi_encode(["string"], [MNEMONIC]) + b"\x00" * 28 + b"\x00\x00\x00\x01", CALLER))
        dirty_uint = derive + abi_encode(["string"], [MNEMONIC]) + b"\x00" * 27 + b"\x01" + b"\x00\x00\x00\x01"
        cases.append(call(cheats, state, dirty_uint, CALLER))

        # ---- handler error paths -------------------------------------------
        def call_signature(signature: str, values: list, caller: bytes | None = CALLER) -> None:
            cases.append(call(cheats, state, encode(signature, values), caller))

        for text in ["zz", "0x", "1.5", ""]:
            call_signature("parseUint(string)", [text])
        call_signature("parseInt(string)", [str(2**255)])
        call_signature("parseInt(string)", [str(-2**255 - 1)])
        call_signature("parseUint(string)", ["-1"])
        for text in ["010", "00", "0", "0x1f", "0b_1", "0o_7", "0x_1", "0x_", "0_1", "1_0", "-010", "+0x10", " 12 "]:
            call_signature("parseUint(string)", [text])
        for text in ["010", "0x_", "0_1"]:
            call_signature("parseInt(string)", [text])
        # Python's str.strip() also strips U+001C..U+001F; upper/lower follow Unicode.
        for text in ["7", "　7 ", "7"]:
            call_signature("parseUint(string)", [text])
        for text in ["ab", "　x ", "​w"]:
            call_signature("trim(string)", [text])
        for text in ["straße", "ǅ", "İ", "ΑΣ"]:
            call_signature("toUppercase(string)", [text])
            call_signature("toLowercase(string)", [text])
        call_signature("parseBool(string)", ["x"])
        call_signature("parseAddress(string)", ["0xnope"])
        call_signature("parseAddress(string)", ["0xcafe"])
        call_signature("parseBytes(string)", ["0x123"])
        call_signature("parseBytes(string)", ["0xzz"])
        call_signature("parseBytes32(string)", ["0x12"])
        call_signature("assume(bool)", [False])
        call_signature("randomUint(uint256)", [257])
        call_signature("randomInt(uint256)", [257])
        call_signature("randomUint(uint256,uint256)", [20, 10])
        call_signature("setNonceUnsafe(address,uint64)", [ADDRESS_C, 10])
        call_signature("setNonce(address,uint64)", [ADDRESS_C, 3])
        call_signature("getNonce(address)", [ADDRESS_C])
        call_signature("envUint(string)", ["MISSING_ENV"])
        call_signature("envUint(string,string)", ["MISSING_ENV", ","])
        call_signature("envBool(string)", ["ENV_UINT"])
        call_signature("envUint(string)", ["ENV_STRING"])
        call_signature("envAddress(string)", ["ENV_STRING"])
        call_signature("envBytes32(string)", ["ENV_BYTES"])
        call_signature("envString(string,string)", ["ENV_STRING", ""])
        call_signature("envOr(string,uint256)", ["ENV_STRING", 7])
        call_signature("envOr(string,string,uint256[])", ["MISSING_ENV", "", [1]])
        call_signature("addr(uint256)", [0])
        call_signature("addr(uint256)", [0xFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFEBAAEDCE6AF48A03BBFD25E8CD0364141])
        call_signature("sign(uint256,bytes32)", [0, HASH])
        call_signature("rememberKey(uint256)", [2**256 - 1])
        call_signature("signCompact(uint256,bytes32)", [0, HASH])
        call_signature("deriveKey(string,uint32)", ["not a valid mnemonic at all here now", 0])
        call_signature("deriveKey(string,uint32)", [BAD_CHECKSUM_MNEMONIC, 0])
        call_signature("deriveKey(string,string,uint32)", [MNEMONIC, "x/", 0])
        call_signature("deriveKey(string,string,uint32)", [MNEMONIC, "m/44'/60'/x/", 0])
        call_signature("deriveKey(string,string,uint32)", [MNEMONIC, "", 0])
        call_signature("setEnv(string,string)", ["ENV_RUNTIME", "present"])
        call_signature("envString(string)", ["ENV_RUNTIME"])
        call_signature("envExists(string)", ["ENV_RUNTIME"])
        call_signature("envOr(string,string)", ["ENV_RUNTIME", "unused"])
        call_signature("envOr(string,string,uint256[])", ["ENV_RUNTIME", ",", [5]])
        call_signature("envOr(string,string,string[])", ["ENV_STRING_LIST", ",", ["unused"]])
        call_signature("stopPrank()", [])
        call_signature("prank(address)", [ADDRESS_A], caller=None)
        call_signature("getLabel(address)", [ADDRESS_A])
        call_signature("getLabel(address)", [ADDRESS_C])
        call_signature("startPrank(address,address,bool)", [ADDRESS_A, ADDRESS_B, True])
        call_signature("prank(address,bool)", [ADDRESS_C, False])
        call_signature("stopPrank()", [])
        call_signature("createWallet(string)", ["carol"])
        call_signature("getLabel(address)", [bytes.fromhex("328809bc894f92807417d2dad6b7c998c1afdac6")])

        # ---- assertion formatting branches ---------------------------------
        assertion_cases = [
            ("assertEq(uint256,uint256)", [1, 2]),
            ("assertEq(uint256,uint256,string)", [1, 2, "boom"]),
            ("assertNotEq(uint256,uint256)", [3, 3]),
            ("assertNotEq(bytes32,bytes32,string)", [b"\x01" * 32, b"\x01" * 32, "they match"]),
            ("assertEq(int256,int256)", [-5, 7]),
            ("assertEq(bool,bool)", [True, False]),
            ("assertEq(address,address)", [ADDRESS_A, ADDRESS_B]),
            ("assertEq(string,string)", ["a", "b"]),
            ("assertEq(bytes,bytes)", [b"\x01", b""]),
            ("assertEq(uint256[],uint256[])", [[1, 2], [3]]),
            ("assertEq(string[],string[])", [["a", "b"], ["a"]]),
            ("assertEqDecimal(uint256,uint256,uint256)", [1500, 2500, 2]),
            ("assertEqDecimal(uint256,uint256,uint256,string)", [1, 2, 3, "dec"]),
            ("assertNotEqDecimal(int256,int256,uint256)", [-1500, -1500, 2]),
            ("assertLt(uint256,uint256)", [5, 5]),
            ("assertLt(uint256,uint256,string)", [5, 5, "lt"]),
            ("assertGt(int256,int256)", [-1, -2]),
            ("assertGe(uint256,uint256)", [1, 2]),
            ("assertLeDecimal(uint256,uint256,uint256,string)", [2000, 1000, 3, "le"]),
            ("assertGeDecimal(int256,int256,uint256)", [-1500, -1600, 2]),
            ("assertApproxEqAbs(uint256,uint256,uint256)", [100, 110, 5]),
            ("assertApproxEqAbs(int256,int256,uint256,string)", [-100, 0, 5, "abs"]),
            ("assertApproxEqAbsDecimal(uint256,uint256,uint256,uint256)", [100, 111, 15, 1]),
            ("assertApproxEqAbsDecimal(int256,int256,uint256,uint256,string)", [-101, 100, 0, 2, "absd"]),
            ("assertApproxEqRel(uint256,uint256,uint256)", [100, 110, 10**16]),
            ("assertApproxEqRel(uint256,uint256,uint256)", [100, 0, 1]),
            ("assertApproxEqRel(uint256,uint256,uint256,string)", [100, 0, 1, "rel"]),
            ("assertApproxEqRel(int256,int256,uint256)", [110, 100, 2 * 10**16]),
            ("assertApproxEqRelDecimal(int256,int256,uint256,uint256)", [1100, 1000, 10**15, 2]),
            ("assertApproxEqRel(uint256,uint256,uint256)", [0, 0, 0]),
            ("assertTrue(bool)", [False]),
            ("assertTrue(bool,string)", [False, "truthy"]),
            ("assertFalse(bool)", [True]),
            ("assertFalse(bool,string)", [True, "falsy"]),
            ("assertTrue(bool)", [True]),
            ("assertFalse(bool)", [False]),
        ]
        for signature, values in assertion_cases:
            call_signature(signature, values)

        # ---- _fmt ----------------------------------------------------------
        fmt_cases = []
        for value, decimals in [
            (0, None),
            (123, None),
            (-123, None),
            (True, None),
            (False, None),
            (b"\x01\x02", None),
            ("hi", None),
            ([1, 2], None),
            ([b"\x01", True, "x"], None),
            (-1500000000000000000, 18),
            (15, 1),
            (-5, 0),
            (0, 18),
            (123456789, None),
            (2**255, 18),
            (-(2**255), 18),
            ([[1, -2], [3]], 1),
        ]:
            fmt_cases.append({"value": fmt_json(value), "decimals": decimals, "rendered": _fmt(value, decimals)})

        # ---- cheat_name ----------------------------------------------------
        cheat_names = []
        for data in [b"", b"\x01\x02\x03", warp + b"\x00" * 32, bytes.fromhex("deadbeef"), encode("label(address,string)", [ADDRESS_A, "x"])]:
            cheat_names.append({"calldata": data.hex(), "name": cheat_name(data)})

        # ---- args.py -------------------------------------------------------
        args_parse = []
        for text in ["42", "-7", "1 ether", "2 gwei", "1_000", "0x10", ADDRESS_A, "true", "False", '"hello world"', "'a b'", "hello", "", "1.5"]:
            parsed = parse_cheat_arg(text)
            if isinstance(parsed, bool):
                kind, value = "bool", parsed
            elif isinstance(parsed, int):
                kind, value = "int", str(parsed)
            else:
                kind, value = "text", parsed
            args_parse.append({"text": text, "literal": is_cheat_literal(text), "kind": kind, "value": value})

        def arg(value) -> dict:
            if isinstance(value, bool):
                return {"kind": "bool", "value": value}
            if isinstance(value, int):
                return {"kind": "int", "value": str(value)}
            return {"kind": "text", "value": value}

        args_encode = []
        for name, values in [
            ("warp", [42]),
            ("assertEq", [1, 2]),
            ("prank", ["0xcafe"]),
            ("deal", [ADDRESS_A, 10**18]),
            ("label", [ADDRESS_B, "hello"]),
            ("envUint", ["ENV_UINT"]),
            ("assertEq", [True, False]),
            ("assertEq", ["1", "2"]),
            ("nope", [1]),
            ("warp", [1, 2]),
            ("warp", ["hello"]),
        ]:
            arguments = [CheatArg(value=value) for value in values]
            try:
                calldata = encode_cheat_call(name, arguments)
                error = None
                calldata_hex = calldata.hex()
            except CheatError as exc:
                error = str(exc)
                calldata_hex = None
            args_encode.append({"name": name, "args": [arg(value) for value in values], "calldata": calldata_hex, "error": error})

        # Arguments as `_cheat_arg` builds them: a literal keeps its text, a Solidity
        # fallback its note, and an evaluated expression carries solc's ABI type and the
        # decoded Python value (bytes, tuples for arrays, None for a void call).
        def typed_value(value) -> dict:
            if value is None:
                return {"kind": "none"}
            if isinstance(value, bool):
                return {"kind": "bool", "value": value}
            if isinstance(value, int):
                return {"kind": "int", "value": str(value)}
            if isinstance(value, bytes):
                return {"kind": "bytes", "value": value.hex()}
            if isinstance(value, tuple):
                return {"kind": "list", "value": [typed_value(item) for item in value]}
            return {"kind": "text", "value": value}

        addr = "0x" + "ab" * 20
        typed_cases = [
            ("assertEq", [CheatArg((1, 2), "uint256[]", "xs"), CheatArg((1, 2), "uint256[]", "ys")]),
            ("assertEq", [CheatArg((1, -2), "int256[]", "xs"), CheatArg((1,), "uint256[]", "ys")]),
            ("assertEq", [CheatArg((-1, 2**255 - 1), "int256[]", "xs"), CheatArg((), "int256[]", "ys")]),
            ("assertEq", [CheatArg((addr,), "address[]", "xs"), CheatArg((), "address[]", "ys")]),
            ("assertEq", [CheatArg((True, False), "bool[]", "xs"), CheatArg((True,), "bool[]", "ys")]),
            ("assertEq", [CheatArg((b"\x01" * 32,), "bytes32[]", "xs"), CheatArg((b"\x02" * 32,), "bytes32[]", "ys")]),
            ("assertEq", [CheatArg((b"a", b""), "bytes[]", "xs"), CheatArg((b"\xff",), "bytes[]", "ys")]),
            ("assertEq", [CheatArg(("a", "\u00e9"), "string[]", "xs"), CheatArg(("b",), "string[]", "ys")]),
            ("assertEq", [CheatArg((b"a",), "bytes[]", "p"), CheatArg((b"a" * 40,), "bytes32[]", "q")]),
            ("assertEq", [CheatArg((b"ab",), "bytes2[]", "p"), CheatArg((b"cd",), "bytes2[]", "q")]),
            ("assertEq", [CheatArg((1, 2), "uint8[2]", "p"), CheatArg((1, 2), "uint256[]", "q")]),
            ("assertEq", [CheatArg(b"ab", "bytes", "p"), "0x6162"]),
            ("assertEq", [CheatArg(b"ab", "bytes", "p"), CheatArg(b"", "bytes", "q")]),
            ("assertNotEq", [CheatArg(b"\x00\xff", "bytes", "p"), CheatArg(b"\x00", "bytes", "q", "a note")]),
            ("etch", [ADDRESS_A, CheatArg(b"\x60\x00", "bytes", "code")]),
            ("etch", [CheatArg(bytes.fromhex(ADDRESS_A[2:]), "bytes20", "raw"), CheatArg(b"", "bytes", "code")]),
            ("toString", [CheatArg(b"\x01" * 20, "bytes20", "b20")]),
            ("toString", [CheatArg(b"12", "bytes2", "b2")]),
            ("toString", [CheatArg(b"\x01\x02", "bytes", "b")]),
            ("toString", [CheatArg(addr, "address", "who")]),
            ("toBase64", [CheatArg(b"hello", "bytes", "msg")]),
            ("label", [CheatArg(b"\x11" * 20, "bytes20", "b"), "x"]),
            ("label", [ADDRESS_A, CheatArg(None, "", "f()")]),
            ("warp", [CheatArg(b"12", "bytes2", "b")]),
            ("warp", [CheatArg(b" 1_2 ", "bytes5", "b")]),
            ("warp", [CheatArg(b"\x01", "bytes1", "b")]),
            ("warp", [CheatArg(None, "", "f()")]),
            ("warp", [CheatArg((1,), "uint256[]", "xs")]),
            ("warp", [CheatArg(True, "bool", "flag")]),
            ("warp", [CheatArg(2**256, "uint256", "big")]),
            # An int256 out of range does not encode, so the next overload is tried.
            ("assertEq", [CheatArg(2**255, "int256", "x"), CheatArg(0, "int256", "y")]),
            ("assertGe", [CheatArg(-(2**255) - 1, "int256", "x"), CheatArg(0, "int256", "y")]),
            ("deal", [CheatArg(b"\x11" * 19, "bytes19", "b"), 1]),
            ("deal", [ADDRESS_A, -1]),
            ("deal", [CheatArg(addr, "address", "who"), CheatArg(10**18, "uint256", "1 ether")]),
            ("deal", [CheatArg("bad", text="bad", note="solc says no"), 1]),
            ("prank", [CheatArg("zz", text="zz", note="boom")]),
            ("store", [ADDRESS_A, CheatArg(b"\x05", "bytes1", "k"), CheatArg(7, "uint8", "v")]),
            ("store", [ADDRESS_A, CheatArg(b"a" * 33, "bytes", "k"), 1]),
            ("store", [ADDRESS_A, CheatArg((1, 2, 300), "uint256[]", "k"), 1]),
            ("store", [ADDRESS_A, CheatArg((1, 2), "uint256[]", "k"), 1]),
            ("store", [ADDRESS_A, True, False]),
            ("toString", [False]),
            ("envOr", ["NAME", CheatArg(b"\x01", "bytes", "fallback")]),
            ("envOr", ["NAME", ",", CheatArg((1, 2), "uint256[]", "fallback")]),
            ("envOr", ["NAME", ",", CheatArg((addr, "0x" + "AB" * 20), "address[]", "fallback")]),
            ("envOr", ["NAME", ",", CheatArg(("0x12",), "address[]", "fallback")]),
            ("envOr", ["NAME", ",", CheatArg((b"x",), "string[]", "fallback")]),
        ]
        args_typed = []
        for name, values in typed_cases:
            arguments = [value if isinstance(value, CheatArg) else CheatArg(value=value) for value in values]
            try:
                calldata_hex, error = encode_cheat_call(name, arguments).hex(), None
            except CheatError as exc:
                calldata_hex, error = None, str(exc)
            args_typed.append(
                {
                    "name": name,
                    "args": [{"value": typed_value(arg.value), "abi_type": arg.abi_type, "text": arg.text, "note": arg.note} for arg in arguments],
                    "calldata": calldata_hex,
                    "error": error,
                }
            )

        args_format = []
        for name, output in [
            ("load", b"\x00" * 31 + b"\x05"),
            ("stopPrank", b""),
            ("nope", b""),
            ("getLabel", abi_encode(["string"], ["unlabeled:0x" + "11" * 20])),
            # `split` is the one name with an unambiguous array return, so it is what
            # exercises Python's `str(list)` rendering; `sign` covers several returns.
            ("split", abi_encode(["string[]"], [["a", "b"]])),
            ("split", abi_encode(["string[]"], [["a"]])),
            ("split", abi_encode(["string[]"], [[]])),
            ("sign", abi_encode(["uint8", "bytes32", "bytes32"], [27, b"\x11" * 32, b"\x22" * 32])),
        ]:
            try:
                rendered = format_cheat_result(name, output)
                error = None
            except Exception as exc:
                rendered = None
                error = str(exc) if isinstance(exc, CheatError) else f"{type(exc).__name__}: {exc}"
            args_format.append({"name": name, "output": output.hex(), "rendered": rendered, "error": error})

        payload = {
            "registry_size": len(registry._REGISTRY),
            "specs": [
                {
                    "name": spec.name,
                    "signature": spec.signature,
                    "selector": function_signature_to_4byte_selector(spec.signature).hex(),
                    "arg_types": list(spec.arg_types),
                    "ret_types": list(spec.ret_types),
                    "doc": spec.doc,
                    "family": spec.family,
                }
                for spec in registry.all_specs()
            ],
            "listing": [{"name": row.name, "signature": row.signature, "doc": row.doc} for row in registry.listing()],
            "initial_state": initial,
            "cases": cases,
            "covered_selectors": len(covered),
            "fmt_cases": fmt_cases,
            "cheat_name_cases": cheat_names,
            "args_parse": args_parse,
            "args_encode": args_encode,
            "args_typed": args_typed,
            "args_format": args_format,
        }

    REFERENCE.write_text(json.dumps(payload, indent=1, sort_keys=True) + "\n", encoding="utf-8", newline="\n")
    print(f"wrote {REFERENCE} ({len(cases)} cases, {len(covered)} selectors, registry {len(registry._REGISTRY)})")


def fmt_json(value):
    if isinstance(value, (list, tuple)):
        return {"kind": "list", "value": [fmt_json(item) for item in value]}
    if isinstance(value, bool):
        return {"kind": "bool", "value": value}
    if isinstance(value, int):
        return {"kind": "int", "value": str(value)}
    if isinstance(value, (bytes, bytearray)):
        return {"kind": "bytes", "value": bytes(value).hex()}
    return {"kind": "text", "value": value}


if __name__ == "__main__":
    main()
