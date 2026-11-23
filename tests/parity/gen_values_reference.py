"""Record the Python locals value decoder the Rust port is checked against.

Run with the debugger virtualenv:
    .venv/Scripts/python.exe tests/parity/gen_values_reference.py

Writes tests/parity/reference/values.json. The Rust test
`rust/debugger/tests/parity_values.rs` reads that file, so the comparison is
deterministic and needs no Python at test time.

Every input is recorded too: stack words top-first (matching `FrameSnapshot.stack`),
sparse memory segments, synthetic `LocalVar` fields, internal-frame slot positions and
source offsets. ABI payloads are recorded JSON-safely: booleans stay booleans and every
other scalar is a string (integers in decimal, bytes as 0x hex), because a 256-bit word
does not fit a JSON number.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

from chasm_debugger.compile.importer import load_build_info
from chasm_debugger.frames import EvmFrame, FunctionIndex, InternalFrame
from chasm_debugger.locals import (
    KIND_LOCAL,
    KIND_PARAM,
    KIND_RETURN,
    LocalsIndex,
    LocalVar,
    declaration_pcs,
    decode_value_type,
    read_local,
)
from chasm_debugger.session.framelocals import read_frame_locals
from chasm_debugger.srcmap import PcMap, build_line_indexes

ROOT = Path(__file__).resolve().parents[2]
BUILD_INFO = ROOT / "examples" / "web-debugger" / "build-info.json"
REFERENCE = Path(__file__).resolve().parent / "reference" / "values.json"

WITHDRAW = 75
FEE = 33


def hex_word(value: int) -> str:
    return f"0x{int(value):x}"


def abi_json(value: object) -> object:
    """The JSON-safe projection of a Python ABI payload."""
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, bytes):
        return "0x" + value.hex()
    if isinstance(value, int):
        return str(value)
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return [abi_json(item) for item in value]
    raise TypeError(f"unexpected ABI value {type(value)!r}")


def local_json(value) -> dict:
    return {
        "name": value.name,
        "type_label": value.type_label,
        "display": value.display,
        "available": value.available,
        "reason": value.reason,
        "kind": value.kind,
        "abi_type": value.abi_type,
        "abi_value": abi_json(value.abi_value),
        "words": [hex_word(word) for word in value.words],
        "position": value.position,
        "writable": value.writable,
        "bindable": value.bindable,
    }


def segmented_reader(segments: list[tuple[int, bytes]]):
    """A memory reader over sparse segments; gaps and reads past the end are zero."""

    def read(start: int, size: int) -> bytes:
        data = bytearray(size)
        for offset, chunk in segments:
            low = max(start, offset)
            high = min(start + size, offset + len(chunk))
            if low < high:
                data[low - start : high - start] = chunk[low - offset : high - offset]
        return bytes(data)

    return read


class Memory:
    def __init__(self) -> None:
        self.segments: list[tuple[int, bytes]] = []

    def put(self, offset: int, data: bytes) -> None:
        self.segments.append((offset, bytes(data)))

    def word(self, offset: int, value: int) -> None:
        self.put(offset, int(value).to_bytes(32, "big"))

    def reader(self):
        return segmented_reader(self.segments)

    def json(self) -> list[dict]:
        return [{"offset": offset, "hex": data.hex()} for offset, data in self.segments]


def local_var(
    name: str,
    type_string: str,
    location: str = "default",
    kind: str = KIND_LOCAL,
) -> LocalVar:
    return LocalVar(
        ast_id=-1,
        name=name,
        type_string=type_string,
        location=location,
        kind=kind,
        file_id=0,
        start=0,
        length=0,
        scope_start=0,
        scope_end=0,
    )


def decode_cases() -> list[dict]:
    address = int("1234567890abcdef1234567890abcdef12345678", 16)
    other = int("ffffffffffffffffffffffffffffffffffffffff", 16)
    bytes32 = int.from_bytes(bytes(range(32)), "big")
    rows = [
        ("bool false", 0, "bool"),
        ("bool true", 1, "bool"),
        ("bool any nonzero word", 2, "bool"),
        ("address", address, "address"),
        ("address payable", address, "address payable"),
        ("contract", address, "contract WorkshopVault"),
        ("bytes1", 0xAB << 248, "bytes1"),
        ("bytes4", 0xDEADBEEF << 224, "bytes4"),
        ("bytes32", bytes32, "bytes32"),
        ("enum", 2, "enum Direction"),
        ("int8 -1", (1 << 256) - 1, "int8"),
        ("int256 -123", (1 << 256) - 123, "int256"),
        ("int256 minimum", 1 << 255, "int256"),
        ("int bare", 7, "int"),
        ("uint8", 255, "uint8"),
        ("uint96", 2**96 - 1, "uint96"),
        ("uint128", 2**128 - 1, "uint128"),
        ("uint bare", 42, "uint"),
        ("uint256 zero", 0, "uint256"),
        ("uint256 one", 1, "uint256"),
        ("uint256 below ether formatting", 10**15 - 1, "uint256"),
        ("uint256 ether floor", 10**15, "uint256"),
        ("uint256 one ether", 10**18, "uint256"),
        ("uint256 one and a half ether", 1_500_000_000_000_000_000, "uint256"),
        ("uint256 six-decimal rounding", 1_234_567_890_123_456_789, "uint256"),
        ("uint256 division is correctly rounded", 613_318_917_112_157_557_222_454_332, "uint256"),
        ("uint256 ether ceiling minus one", 10**27 - 1, "uint256"),
        ("uint256 ether ceiling", 10**27, "uint256"),
        ("uint256 maximum", (1 << 256) - 1, "uint256"),
        ("uint256 memory suffix", 5, "uint256 memory"),
        ("int8 memory suffix", (1 << 256) - 1, "int8 memory"),
        ("bytes32 calldata suffix", bytes32, "bytes32 calldata"),
        ("address storage suffix", other, "address storage"),
    ]
    cases = []
    for label, word, type_string in rows:
        display, abi_type, abi_value = decode_value_type(word, type_string)
        cases.append(
            {
                "name": label,
                "type_string": type_string,
                "word": hex_word(word),
                "expected": {
                    "display": display,
                    "abi_type": abi_type,
                    "abi_value": abi_json(abi_value),
                },
            }
        )
    return cases


def local_cases() -> list[dict]:
    cases: list[dict] = []

    def add(label: str, var: LocalVar, words: list[int], memory: Memory | None = None) -> None:
        memory = memory or Memory()
        value = read_local(var, tuple(words), memory.reader())
        cases.append(
            {
                "name": label,
                "var": {
                    "name": var.name,
                    "type_string": var.type_string,
                    "location": var.location,
                    "kind": var.kind,
                },
                "words": [hex_word(word) for word in words],
                "memory": memory.json(),
                "expected": local_json(value),
            }
        )

    address = int("1234567890abcdef1234567890abcdef12345678", 16)
    other = int("ffffffffffffffffffffffffffffffffffffffff", 16)
    bytes32 = int.from_bytes(bytes(range(32)), "big")

    # One-word value types: the word is the value, so these are writable.
    add("bool true", local_var("flag", "bool"), [1])
    add("bool false", local_var("flag", "bool"), [0])
    add("uint256 ether", local_var("amount", "uint256"), [2 * 10**18])
    add("int256 negative", local_var("negative", "int256"), [(1 << 256) - 7])
    add("address", local_var("who", "address"), [address])
    add("contract", local_var("vault", "contract WorkshopVault"), [address])
    add("enum param", local_var("direction", "enum Direction", kind=KIND_PARAM), [1])
    add("bytes1", local_var("tag", "bytes1"), [0xAB << 248])
    add("bytes32", local_var("hash", "bytes32"), [bytes32])
    add("unnamed return", local_var("", "uint256", kind=KIND_RETURN), [9])
    add("unnamed local memory", local_var("", "struct Point memory", "memory"), [0x80])
    add("memory location still a value type", local_var("v", "uint256 memory", "memory"), [42])
    add("memory bytes1 is a value type", local_var("b", "bytes1 memory", "memory"), [0xCD << 248])

    # Locations read before the type: both are references, never writable.
    add("storage slot", local_var("p", "uint256", "storage"), [5])
    add("storage slot above sixteen bits", local_var("p", "struct Point storage", "storage"), [0x10000])
    add("storage slot zero", local_var("p", "uint256[] storage", "storage"), [0])
    add("calldata bytes reference", local_var("payload", "bytes calldata", "calldata"), [0x40, 3])
    add("calldata dynamic array reference", local_var("items", "uint256[] calldata", "calldata"), [0x80, 4])
    add("calldata fixed array reference", local_var("fixed", "uint256[3] calldata", "calldata"), [0x60])
    add("calldata value reference", local_var("size", "uint256 calldata", "calldata"), [3])

    # Fall-through: the type has no decoder, so the row says why.
    add("string is not a stack value", local_var("s", "string"), [1])
    add("struct has no stack decoder", local_var("point", "struct Point"), [1])
    add(
        "external function has no decoder",
        local_var("cb", "function (uint256) external returns (uint256)"),
        [0x1234, 0x5678],
    )

    # Memory references: string/bytes.
    memory = Memory()
    memory.word(0x80, 5)
    memory.put(0xA0, b"hello")
    add("string memory", local_var("label", "string memory", "memory"), [0x80], memory)

    memory = Memory()
    memory.word(0x80, 0)
    add("empty string memory", local_var("label", "string memory", "memory"), [0x80], memory)

    text = "héllo".encode()
    memory = Memory()
    memory.word(0x80, len(text))
    memory.put(0xA0, text)
    add("utf-8 string memory", local_var("label", "string memory", "memory"), [0x80], memory)

    memory = Memory()
    memory.word(0x80, 2)
    memory.put(0xA0, b"\xff\xfe")
    add("string memory that is not utf-8", local_var("raw", "string memory", "memory"), [0x80], memory)

    memory = Memory()
    memory.word(0x80, 5)
    memory.put(0xA0, b"hello")
    add("bytes memory", local_var("raw", "bytes memory", "memory"), [0x80], memory)

    memory = Memory()
    memory.word(0x80, 0)
    add("empty bytes memory", local_var("raw", "bytes memory", "memory"), [0x80], memory)

    add("bytes pointer into unwritten memory", local_var("raw", "bytes memory", "memory"), [0x777])
    add(
        "bytes with an implausible length",
        local_var("raw", "bytes memory", "memory"),
        [0x100],
        _word_memory(0x100, (1 << 20) + 1),
    )

    # Memory references: arrays.
    memory = Memory()
    memory.word(0x80, 3)
    memory.word(0xA0, 10)
    memory.word(0xC0, 20)
    memory.word(0xE0, 30)
    add("dynamic uint256 array", local_var("list", "uint256[] memory", "memory"), [0x80], memory)

    memory = Memory()
    memory.word(0x80, 0)
    add("empty dynamic array", local_var("list", "uint256[] memory", "memory"), [0x80], memory)

    add(
        "dynamic array with too many elements",
        local_var("list", "uint256[] memory", "memory"),
        [0x80],
        _word_memory(0x80, 257),
    )

    memory = Memory()
    memory.word(0x80, 1)
    memory.word(0xA0, 2)
    memory.word(0xC0, 255)
    add("fixed uint8 array", local_var("list", "uint8[3] memory", "memory"), [0x80], memory)

    add("zero-length fixed array", local_var("list", "uint256[0] memory", "memory"), [0x80])

    memory = Memory()
    memory.word(0x80, address)
    memory.word(0xA0, other)
    add("fixed address array", local_var("list", "address[2] memory", "memory"), [0x80], memory)

    memory = Memory()
    memory.word(0x80, 1)
    memory.word(0xA0, 0)
    add("fixed bool array", local_var("list", "bool[2] memory", "memory"), [0x80], memory)

    memory = Memory()
    memory.word(0x80, bytes32)
    memory.word(0xA0, address)
    add("fixed bytes32 array", local_var("list", "bytes32[2] memory", "memory"), [0x80], memory)

    memory = Memory()
    memory.word(0x80, (1 << 256) - 1)
    memory.word(0xA0, 5)
    add("fixed signed array", local_var("list", "int256[2] memory", "memory"), [0x80], memory)

    memory = Memory()
    memory.word(0x80, 2)
    memory.word(0xA0, 0x120)
    memory.word(0xC0, 0x160)
    memory.word(0x120, 5)
    memory.put(0x140, b"hello")
    memory.word(0x160, 5)
    memory.put(0x180, b"world")
    add("dynamic string array", local_var("list", "string[] memory", "memory"), [0x80], memory)

    memory = Memory()
    memory.word(0x80, 2)
    memory.word(0xA0, 0x100)
    memory.word(0xC0, 0x200)
    memory.word(0x100, 2)
    memory.word(0x120, 1)
    memory.word(0x140, 2)
    memory.word(0x200, 1)
    memory.word(0x220, 3)
    add("nested dynamic arrays", local_var("list", "uint256[][] memory", "memory"), [0x80], memory)

    memory = Memory()
    memory.word(0x80, 2)
    memory.word(0xA0, 0x200)
    memory.word(0xC0, 0x500)
    memory.word(0x200, 1)
    memory.word(0x220, 0x300)
    memory.word(0x300, 1)
    memory.word(0x320, 0x400)
    memory.word(0x400, 2)
    memory.word(0x420, 7)
    memory.word(0x440, 8)
    memory.word(0x500, 1)
    memory.word(0x520, 0x600)
    memory.word(0x600, 1)
    memory.word(0x620, 0x700)
    memory.word(0x700, 1)
    memory.word(0x720, 9)
    add("four nested arrays is allowed", local_var("list", "uint256[][][][] memory", "memory"), [0x80], memory)

    memory = Memory()
    memory.word(0x80, 1)
    memory.word(0xA0, 0x200)
    memory.word(0x200, 1)
    memory.word(0x220, 0x300)
    memory.word(0x300, 1)
    memory.word(0x320, 0x400)
    memory.word(0x400, 1)
    memory.word(0x420, 0xDEAD)
    add("five nested arrays is too deep", local_var("list", "uint256[][][][][] memory", "memory"), [0x80], memory)

    add("struct memory has no decoder", local_var("point", "struct Point memory", "memory"), [0x80])

    memory = Memory()
    memory.word(0x80, 0)
    memory.word(0xA0, 0)
    add("array of structs has no decoder", local_var("points", "struct Point[2] memory", "memory"), [0x80], memory)

    add(
        "fixed array with too many elements",
        local_var("list", "string[257] memory", "memory"),
        [0x80],
    )
    add(
        "fixed array with a leading-zero size",
        local_var("list", "uint256[0257] memory", "memory"),
        [0x80],
    )
    add(
        "fixed array with an enormous size",
        local_var("list", "uint256[99999999999999999999] memory", "memory"),
        [0x80],
    )

    return cases


def _word_memory(offset: int, value: int) -> Memory:
    memory = Memory()
    memory.word(offset, value)
    return memory


def frame_cases(index: LocalsIndex, pcmap: PcMap, functions: dict[int, object], declarations: list[list[int]]) -> list[dict]:
    cases: list[dict] = []

    def make_internal(
        ast_id: int | None,
        entry_sp: int | None = None,
        slots: dict[int, int] | None = None,
        call_site_pc: int = -1,
    ) -> InternalFrame:
        return InternalFrame(
            function=None if ast_id is None else functions[ast_id],
            entry_pc=0,
            call_site_pc=call_site_pc,
            return_pc=None,
            entry_sp=entry_sp,
            slots=dict(slots or {}),
        )

    def add(
        label: str,
        internals: list[InternalFrame],
        program_counter: int,
        stack_bottom: list[int],
        internal_index: int | None = None,
        unavailable_reason: str | None = None,
    ) -> None:
        decls = {}
        for pc, ast_id in declarations:
            var = index.by_ast_id(ast_id)
            assert var is not None, ast_id
            decls[pc] = var
        frame = EvmFrame(
            depth=1,
            address=b"",
            code_address=b"",
            sender=b"",
            value=0,
            calldata=b"",
            is_static=False,
            is_create=False,
            internal=internals,
            pc_map=pcmap,
            decl_pcs=decls,
        )
        computation = SimpleNamespace(
            code=SimpleNamespace(program_counter=program_counter),
            _stack=SimpleNamespace(values=list(stack_bottom)),
            _memory=SimpleNamespace(_bytes=b""),
        )
        rows = read_frame_locals(index, frame, computation, internal_index, unavailable_reason=unavailable_reason)
        cases.append(
            {
                "name": label,
                "program_counter": program_counter,
                "internal_index": internal_index,
                "unavailable_reason": unavailable_reason,
                "internals": [
                    {
                        "function_ast_id": None if internal.function is None else internal.function.ast_id,
                        "entry_pc": internal.entry_pc,
                        "call_site_pc": internal.call_site_pc,
                        "return_pc": internal.return_pc,
                        "entry_sp": internal.entry_sp,
                        "slots": [[ast_id, position] for ast_id, position in internal.slots.items()],
                    }
                    for internal in internals
                ],
                "decl_pcs": declarations,
                "stack": [hex_word(word) for word in reversed(stack_bottom)],
                "memory": [],
                "expected": [local_json(row) for row in rows],
            }
        )

    def stack_of(size: int, values: dict[int, int]) -> list[int]:
        words = [0] * size
        for position, value in values.items():
            words[position] = value
        return words

    withdraw_stack = stack_of(6, {2: 0x33, 3: 2 * 10**18, 4: 5 * 10**15})

    add(
        "withdraw: fee is still inside its initialiser",
        [make_internal(WITHDRAW, entry_sp=4, slots={49: 4})],
        441,
        withdraw_stack,
    )
    add(
        "withdraw: both locals allocated after the initialiser",
        [make_internal(WITHDRAW, entry_sp=4, slots={49: 4})],
        454,
        withdraw_stack,
    )
    add(
        "withdraw: stopped on the instruction that allocates fee",
        [make_internal(WITHDRAW, entry_sp=4)],
        441,
        withdraw_stack,
    )
    add(
        "withdraw: fee not allocated later in the function",
        [make_internal(WITHDRAW, entry_sp=4)],
        454,
        withdraw_stack,
    )
    add(
        "withdraw: frame entry was never observed",
        [make_internal(WITHDRAW, entry_sp=None)],
        454,
        withdraw_stack,
    )
    add(
        "fee: parameter slot has been popped",
        [make_internal(FEE, entry_sp=3)],
        695,
        stack_of(2, {0: 1, 1: 2}),
    )
    add(
        "withdraw: fee pending while its slot is below the stack top",
        [make_internal(WITHDRAW, entry_sp=4, slots={49: 4})],
        441,
        stack_of(2, {0: 1, 1: 2}),
    )
    add(
        "withdraw: a negative recorded slot is out of scope",
        [make_internal(WITHDRAW, entry_sp=4, slots={49: -1})],
        454,
        withdraw_stack,
    )
    add(
        "withdraw: optimized/viaIR locals are unavailable",
        [make_internal(WITHDRAW, entry_sp=4, slots={49: 4})],
        454,
        withdraw_stack,
        unavailable_reason="optimized/viaIR local reconstruction is unsupported",
    )
    add(
        "not innermost uses the callee call site",
        [
            make_internal(WITHDRAW, entry_sp=4),
            make_internal(FEE, entry_sp=3, call_site_pc=440),
        ],
        454,
        withdraw_stack,
        internal_index=0,
    )
    add(
        "out-of-range internal index clamps to the innermost frame",
        [make_internal(WITHDRAW, entry_sp=4, slots={49: 4})],
        454,
        withdraw_stack,
        internal_index=99,
    )
    add("no internal frames", [], 454, withdraw_stack)
    add(
        "compiler-generated internal frame",
        [make_internal(None, entry_sp=4)],
        454,
        withdraw_stack,
    )
    add(
        "program counter with no source location",
        [make_internal(WITHDRAW, entry_sp=4, slots={49: 4})],
        1549,
        withdraw_stack,
    )

    cases.append(
        _return_case(index, pcmap, functions, declarations)
    )
    return cases


def _return_case(index: LocalsIndex, pcmap: PcMap, functions: dict[int, object], declarations: list[list[int]]) -> dict:
    """A named parameter next to an unnamed return, which `info locals` omits."""
    internals = [
        InternalFrame(
            function=functions[FEE],
            entry_pc=0,
            call_site_pc=-1,
            return_pc=None,
            entry_sp=3,
            slots={},
        )
    ]
    decls = {}
    for pc, ast_id in declarations:
        var = index.by_ast_id(ast_id)
        assert var is not None, ast_id
        decls[pc] = var
    frame = EvmFrame(
        depth=1,
        address=b"",
        code_address=b"",
        sender=b"",
        value=0,
        calldata=b"",
        is_static=False,
        is_create=False,
        internal=internals,
        pc_map=pcmap,
        decl_pcs=decls,
    )
    computation = SimpleNamespace(
        code=SimpleNamespace(program_counter=691),
        _stack=SimpleNamespace(values=[0, 0, 42]),
        _memory=SimpleNamespace(_bytes=b""),
    )
    rows = read_frame_locals(index, frame, computation)
    return {
        "name": "unnamed return parameter is not listed",
        "program_counter": 691,
        "internal_index": None,
        "unavailable_reason": None,
        "internals": [
            {
                "function_ast_id": FEE,
                "entry_pc": 0,
                "call_site_pc": -1,
                "return_pc": None,
                "entry_sp": 3,
                "slots": [],
            }
        ],
        "decl_pcs": declarations,
        "stack": [hex_word(word) for word in reversed([0, 0, 42])],
        "memory": [],
        "expected": [local_json(row) for row in rows],
    }


def main() -> None:
    project = load_build_info(str(BUILD_INFO))
    artifact = project.artifact("WorkshopVault")
    if artifact is None:
        raise SystemExit("WorkshopVault artifact missing from the build-info")
    pcmap = PcMap(artifact.deployed_bytecode, artifact.deployed_source_map, build_line_indexes(project.sources.values()))
    index = LocalsIndex(project.asts)
    functions = {function.ast_id: function for function in FunctionIndex(project.asts).functions}
    declarations = sorted([pc, var.ast_id] for pc, var in declaration_pcs(pcmap, index).items())

    reference = {
        "contract": "WorkshopVault",
        "decode_value_type": decode_cases(),
        "read_local": local_cases(),
        "frame_locals": frame_cases(index, pcmap, functions, declarations),
    }
    REFERENCE.parent.mkdir(parents=True, exist_ok=True)
    REFERENCE.write_text(json.dumps(reference, indent=2, ensure_ascii=True) + "\n", encoding="utf-8")
    print(
        f"wrote {REFERENCE}: {len(reference['decode_value_type'])} decode, "
        f"{len(reference['read_local'])} local, {len(reference['frame_locals'])} frame cases"
    )


if __name__ == "__main__":
    main()
