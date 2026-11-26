"""Record command-layer transcripts for the Rust parity test.

Run with the debugger virtualenv:
    .venv/Scripts/python.exe tests/parity/gen_command_transcripts.py

Bank and Callee from tests/contracts (bank-build-info.json) on a fresh REVM chain. Each
scenario drives one traced transaction through `session.start`, keeps a
`CommandProcessor` on the main thread, and records every command's full CommandResult
plus the snapshot after it.

The four capabilities the processor normally imports directly are stubbed here and the
stub's calls and answers are recorded, so the Rust replay can supply the same answers
through its traits: the Solidity evaluator, the cheatcode engine, inline assembly, and
the restart target. The clipboard is stubbed for the same reason. Everything else runs
against the real Python session.

Writes reference/commands_live.json.
"""

from __future__ import annotations

import json
import re
import sys
import types
from pathlib import Path

from eth_abi import encode as abi_encode
from eth_utils import keccak

sys.path.insert(0, str(Path(__file__).resolve().parent))

from gen_flow_reference import BUILD_INFO, CALLER, selector  # noqa: E402

import chasm_debugger.assembly as assembly_module  # noqa: E402
import chasm_debugger.clipboard as clipboard_module  # noqa: E402
import chasm_debugger.commands.processor as processor_module  # noqa: E402
import chasm_debugger.session.revm as revm_module  # noqa: E402
from chasm_debugger._revm import RevmChain  # noqa: E402
from chasm_debugger.cheatcodes import CONSOLE_ADDRESS, CheatArg, CheatError  # noqa: E402
from chasm_debugger.commands import CommandProcessor  # noqa: E402
from chasm_debugger.compile.importer import load_build_info  # noqa: E402
from chasm_debugger.evaluate import EvalError, EvalResult  # noqa: E402
from chasm_debugger.session.events import Finished, Paused  # noqa: E402
from chasm_debugger.session.revm import RevmDebugSession  # noqa: E402

HERE = Path(__file__).resolve().parent
REFERENCE = HERE / "reference" / "commands_live.json"

REAL_HAS_BUILTIN_HEAD = assembly_module.has_builtin_head
REAL_LEXES = assembly_module.lexes
REAL_ASM_ERROR = assembly_module.AsmError

DEFAULT_CONSOLE_MESSAGE = "restarted"
RUN_CONSOLE_MESSAGE = "from run"

# The processor of the scenario being recorded, for commands that need the live pc.
CURRENT_PROC: list = [None]


# ======================================================================
# stub answers, recorded per scenario
# ======================================================================


def value_json(value):
    if value is None:
        return {"none": True}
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
    raise TypeError(type(value))


def result_json(result):
    return {
        "expression": result.expression,
        "type_name": result.type_name,
        "abi_type": result.abi_type,
        "value": value_json(result.value),
        "display": result.display,
        "raw": bytes(result.raw).hex(),
        "gas_used": result.gas_used,
        "kept": bool(result.kept),
        "void": bool(result.void),
    }


def make_result(expression, type_name, abi_type, value, display, gas_used=0, void=False):
    return EvalResult(
        expression=expression,
        type_name=type_name,
        abi_type=abi_type,
        value=value,
        display=display,
        raw=b"",
        gas_used=gas_used,
        kept=False,
        void=void,
    )


class Stubs:
    """Every seam the processor normally fills from another module."""

    def __init__(self, bank_address: str, callee_address: str) -> None:
        self.bank = bank_address
        self.callee = callee_address
        self.eval_calls: list[dict] = []
        self.conditions: list[dict] = []
        self.cheat_literals: list[dict] = []
        self.cheat_encode: list[dict] = []
        self.cheat_apply: list[dict] = []
        self.cheat_format: list[dict] = []
        self.asm_runs: list[dict] = []
        self.clipboard: list[dict] = []
        self.restarts: list[dict] = []
        self.builtin_heads: dict[str, bool] = {}
        self.lexes_map: dict[str, bool] = {}
        self.calldata_names: dict[str, str] = {}
        self.state = {"totalDeposits": 0, "fee": 0, "v": 0}

    # -- evaluator -------------------------------------------------------

    def _generic(self, expression: str) -> EvalResult:
        state = self.state
        if expression in ("owner", "msg.sender"):
            return make_result(expression, "address", "address", CALLER, CALLER)
        if expression == "totalDeposits":
            value = state["totalDeposits"]
            return make_result(expression, "uint256", "uint256", value, str(value))
        if expression == "feeBps":
            return make_result(expression, "uint96", "uint96", 25, "25")
        if expression == "fee":
            value = state["fee"]
            return make_result(expression, "uint256", "uint256", value, str(value))
        if expression == "amount":
            return make_result(expression, "uint256", "uint256", 5, "5")
        if expression == "v":
            value = state["v"]
            return make_result(expression, "uint256", "uint256", value, str(value))
        if expression == "1 ether":
            return make_result(expression, "uint256", "uint256", 10**18, "1000000000000000000 (1 ether)")
        if expression == "keccak256(abi.encode(owner))":
            digest = keccak(bytes.fromhex(self.bank[2:]).rjust(32, b"\x00"))
            return make_result(expression, "bytes32", "bytes32", digest, "0x" + digest.hex())
        if expression == "address(this).balance":
            return make_result(expression, "uint256", "uint256", 0, "0")
        if expression == "name":
            return make_result(expression, "string memory", "string", "Main", '"Main"')
        if expression == "bump()":
            return make_result(expression, "void", "", None, "<void>", gas_used=42, void=True)
        if expression == "totalDeposits + 1":
            return make_result(expression, "uint256", "uint256", 1, "1")
        match = re.fullmatch(r"address\((0x[0-9a-fA-F]+)\)", expression)
        if match:
            return make_result(expression, "address", "address", match.group(1), match.group(1))
        match = re.fullmatch(r"([A-Za-z_$][\w$]*)\s*=\s*\((.*)\)", expression)
        if match:
            lhs, rhs = match.group(1), match.group(2).strip()
            value = int(rhs) if rhs.isdigit() else 0
            self.state[lhs] = value
            return make_result(expression, "uint256", "uint256", value, str(value), gas_used=21000)
        if expression.isdigit():
            return make_result(expression, "uint256", "uint256", int(expression), expression)
        raise EvalError(f'Undeclared identifier "{expression}"')

    def _answer(self, expression: str, want_bool: bool):
        if want_bool:
            table = {
                "amount > 1": True,
                "totalDeposits > 100": False,
                "fee > 0": True,
            }
            if expression in table:
                return table[expression]
            raise EvalError(f'Undeclared identifier "{expression}"')
        return self._generic(expression)

    def hook(self, session, frame, computation, expression, keep=False, want_bool=False, bindings=(), **_):
        entry = {"expression": expression, "keep": bool(keep), "want_bool": bool(want_bool)}
        try:
            answer = self._answer(expression, want_bool)
        except EvalError as error:
            entry["error"] = str(error)
            (self.conditions if want_bool else self.eval_calls).append(entry)
            raise
        if want_bool:
            entry["result"] = bool(answer)
            self.conditions.append(entry)
            return bool(answer)
        entry["result"] = result_json(answer)
        self.eval_calls.append(entry)
        return answer

    # -- cheatcodes ------------------------------------------------------

    def is_cheat_literal(self, text: str) -> bool:
        text = text.strip()
        lowered = text.lower()
        literal = bool(
            (text.startswith('"') and text.endswith('"'))
            or (text.startswith("'") and text.endswith("'"))
            or lowered in ("true", "false")
            or re.fullmatch(r"0[xX][0-9a-fA-F]+", text)
            or re.fullmatch(r"\d+", text)
            or re.fullmatch(r"\d+\s*(wei|gwei|szabo|finney|ether)", lowered)
        )
        self.cheat_literals.append({"text": text, "result": literal})
        return literal

    def encode_cheat_call(self, name: str, args: list[CheatArg]) -> bytes:
        shown = [arg.shown for arg in args]
        entry = {"name": name, "args": shown}
        if name == "nope":
            entry["error"] = "unknown cheatcode: nope"
            self.cheat_encode.append(entry)
            raise CheatError(entry["error"])
        if not shown:
            entry["error"] = f"{name}() does not fit any declared overload"
            self.cheat_encode.append(entry)
            raise CheatError(entry["error"])
        calldata = bytes.fromhex("c0de") + keccak(("|".join([name, *shown])).encode())[:20]
        self.calldata_names[calldata.hex()] = name
        entry["calldata"] = calldata.hex()
        self.cheat_encode.append(entry)
        return calldata

    def apply_cheat(self, cheats, state, data: bytes, caller) -> bytes:
        name = self.calldata_names.get(bytes(data).hex(), "")
        entry = {"name": name, "calldata": bytes(data).hex()}
        if name == "assertEq":
            entry["error"] = "assertion failed: 1 != 2"
            self.cheat_apply.append(entry)
            raise CheatError(entry["error"])
        output = keccak(data) if name == "load" else b""
        entry["output"] = output.hex()
        self.cheat_apply.append(entry)
        return output

    def format_cheat_result(self, name: str, output: bytes) -> str:
        shown = "0x" + bytes(output).hex() if output else "ok"
        self.cheat_format.append({"name": name, "output": bytes(output).hex(), "result": shown})
        return shown

    # -- assembly --------------------------------------------------------

    def has_builtin_head(self, line: str) -> bool:
        result = REAL_HAS_BUILTIN_HEAD(line)
        self.builtin_heads[line] = result
        return result

    def lexes(self, source: str) -> bool:
        result = REAL_LEXES(source)
        self.lexes_map[source] = result
        return result

    def run_assembly(self, session, computation, source: str):
        entry = {"source": source}
        if source.startswith("mstore("):
            rows = [{"text": source, "value": None, "gas": 3}]
        elif source.startswith("mload("):
            rows = [{"text": source, "value": 0x80, "gas": 3}]
        elif source.startswith("sload("):
            rows = [{"text": source, "value": 0, "gas": 3}]
        elif source.startswith("pop("):
            rows = [{"text": source, "value": None, "gas": 2}]
        else:
            entry["error"] = f"unsupported assembly: {source}"
            self.asm_runs.append(entry)
            raise REAL_ASM_ERROR(entry["error"])
        entry["rows"] = rows
        self.asm_runs.append(entry)
        return rows

    def copy(self, text: str) -> str:
        self.clipboard.append({"text": text})
        return "stub-clipboard"

    # -- serialisation ---------------------------------------------------

    def record(self) -> dict:
        return {
            "eval": self.eval_calls,
            "conditions": self.conditions,
            "cheat_literals": self.cheat_literals,
            "cheat_encode": self.cheat_encode,
            "cheat_apply": self.cheat_apply,
            "cheat_format": self.cheat_format,
            "asm_runs": self.asm_runs,
            "clipboard": self.clipboard,
            "restarts": self.restarts,
            "builtin_heads": self.builtin_heads,
            "lexes": self.lexes_map,
        }


# ======================================================================
# scenario plumbing
# ======================================================================


def snapshot_summary(snapshot) -> dict | None:
    if snapshot is None:
        return None
    return {
        "pc": str(snapshot.pc),
        "step": str(snapshot.step),
        "line": str(snapshot.line),
        "depth": str(snapshot.depth),
        "gas_remaining": str(snapshot.gas_remaining),
        "gas_used": str(snapshot.gas_used),
        "gas_refund": str(snapshot.gas_refund),
        "stack_len": str(len(snapshot.stack)),
        "memory_size": str(snapshot.memory_size),
        "backtrace_len": str(len(snapshot.backtrace)),
        "stop_reason": snapshot.stop_reason,
        "mnemonic": snapshot.mnemonic,
        "contract_name": snapshot.contract_name,
        "source_key": snapshot.source_key,
        "annotation": snapshot.annotation,
        "hit_breakpoints": list(snapshot.hit_breakpoints),
        "function": snapshot.function.signature if snapshot.function else None,
    }


def event_summary(event) -> dict | None:
    if event is None:
        return None
    if isinstance(event, Paused):
        return {"kind": "paused", "snapshot": snapshot_summary(event.snapshot)}
    if isinstance(event, Finished):
        return {"kind": "finished", "ok": bool(event.ok), "error": event.error}
    return {"kind": type(event).__name__}


def command_record(proc, entry) -> dict:
    CURRENT_PROC[0] = proc
    line = entry() if callable(entry) else entry
    result = proc.execute(line)
    return {
        "command": line,
        "result": {
            "lines": list(result.lines),
            "notice": result.notice,
            "error": result.error,
            "resumed": bool(result.resumed),
            "quit": bool(result.quit),
            "mutated": bool(result.mutated),
            "event": event_summary(result.event),
        },
        "snapshot": snapshot_summary(proc.session.last_snapshot),
    }


def console_payload(message: str) -> bytes:
    return keccak(text="log(string)")[:4] + abi_encode(["string"], [message])


def request_json(request: dict) -> dict:
    return {"to": request["to"], "data": request["data"].hex(), "value": str(request["value"])}


def run_scenario(project, spec: dict) -> dict:
    chain = RevmChain()
    session = RevmDebugSession(project, chain_factory=lambda: chain, stop_at_start=False)

    # Setup transactions run to completion before the traced one; no stops are armed.
    created: list[str] = []
    setup_requests: list[dict] = []
    for builder in spec["setup"]:
        request = builder(created)
        result = session.transact(
            to=request["to"],
            data=request["data"],
            value=request["value"],
            gas_limit=30_000_000,
            commit=True,
        )
        if not result.get("success"):
            raise SystemExit(f"{spec['name']}: setup failed: {result}")
        address = result.get("created_address")
        if address:
            created.append(address.lower())
        setup_requests.append(request_json(request))

    address = created[0] if created else "0x" + "00" * 20
    callee = created[1] if len(created) > 1 else address
    stubs = Stubs(address, callee)

    # Patch the seams. The processor resolves these as module globals.
    processor_module.has_builtin_head = stubs.has_builtin_head
    processor_module.lexes = stubs.lexes
    processor_module.is_cheat_literal = stubs.is_cheat_literal
    processor_module.parse_cheat_arg = lambda text: text
    processor_module.encode_cheat_call = stubs.encode_cheat_call
    processor_module.format_cheat_result = stubs.format_cheat_result
    revm_module.apply_cheat = stubs.apply_cheat
    revm_module.cheat_name = lambda data: ""
    revm_module.assembly = types.SimpleNamespace(run=stubs.run_assembly, AsmError=REAL_ASM_ERROR)
    clipboard_module.copy = stubs.copy

    session.set_eval_hook(stubs.hook)

    for breakpoint in spec.get("breakpoints", []):
        if breakpoint["op"] == "function":
            session.break_at_function(breakpoint["name"])
        else:
            session.break_at_line(breakpoint["source"], breakpoint["line"])

    default_payload = console_payload(DEFAULT_CONSOLE_MESSAGE)
    console_address = "0x" + CONSOLE_ADDRESS.hex()

    def factory(argv):
        if argv:
            if not argv[0].startswith("0x"):
                raise revm_module.SessionError("script arguments must start with 0x")
            data = bytes.fromhex(argv[0][2:])
        else:
            data = default_payload
        stubs.restarts.append({"argv": list(argv), "data": data.hex()})

        def target():
            return session.transact(to=console_address, data=data, value=0, gas_limit=30_000_000, commit=True)

        return target

    session.set_restart_factory(factory, [])

    if spec.get("opening"):
        session._opening_stop_pending = True

    trace = spec["trace"](address, callee)
    outcome: dict = {}

    def target():
        try:
            outcome["result"] = session.transact(
                to=trace["to"],
                data=trace["data"],
                value=trace["value"],
                gas_limit=30_000_000,
                commit=True,
            )
        except BaseException as error:  # reported through Finished(ok=False)
            outcome["error"] = f"{type(error).__name__}: {error}"

    session.start(target)
    event = None
    while event is None and outcome.get("result") is None and "error" not in outcome:
        event = session.wait(timeout=0.05)
    if not isinstance(event, Paused):
        raise SystemExit(f"{spec['name']}: first event was {event!r}")

    proc = CommandProcessor(session, None)
    records = [command_record(proc, entry) for entry in spec["commands"]]
    final = {
        "listing": session.breakpoints.listing(),
        "console_lines": list(session.cheats.console_lines),
        "last_revert": session.last_revert,
        "finished": bool(session.finished),
        "last_snapshot": snapshot_summary(session.last_snapshot),
        "stubs": stubs.record(),
    }
    session.detach()

    return {
        "name": spec["name"],
        "setup": setup_requests,
        "breakpoints": spec.get("breakpoints", []),
        "opening": bool(spec.get("opening")),
        "trace": request_json(trace),
        "commands": records,
        "final": final,
    }


# ======================================================================
# the corpus
# ======================================================================


def main() -> None:
    project = load_build_info(str(BUILD_INFO))
    bank = project.artifact("Bank")
    callee = project.artifact("Callee")
    deposit_selector = selector(bank, "deposit()")
    deposit_sig_selector = "0x" + deposit_selector.hex()
    forward_selector = selector(bank, "forward(address,uint256)")
    withdraw_selector = selector(bank, "withdraw(uint256)")
    deployed_hex = bank.deployed_bytecode.hex()

    def create_bank(name: str = "Main", value: int = 100) -> dict:
        return {"to": None, "data": bank.bytecode + abi_encode(["string"], [name]), "value": value}

    def create_callee() -> dict:
        return {"to": None, "data": callee.bytecode, "value": 0}

    def deposit(target: str, value: int) -> dict:
        return {"to": target, "data": deposit_selector, "value": value}

    def forward(target: str, other: str, value: int) -> dict:
        return {"to": target, "data": forward_selector + abi_encode(["address", "uint256"], [other, value]), "value": 0}

    death = "0xdeadbeefdeadbeefdeadbeefdeadbeefdeadbeef"
    run_payload = "0x" + console_payload(RUN_CONSOLE_MESSAGE).hex()

    scenarios = [
        {
            "name": "inspect at a deposit stop",
            "setup": [lambda c: create_bank("Main", 100), lambda c: create_callee(), lambda c: deposit(c[0], 5)],
            "opening": True,
            "trace": lambda address, _callee: deposit(address, 10),
            "commands": [
                "info registers",
                "info",
                "info bogus",
                "i r",
                "info reg",
                "info frame",
                "info args",
                "info locals",
                "info breakpoints",
                "info watchpoints",
                "info storage",
                "info storage Bank",
                "info storage Nope",
                "info gas",
                "info sources",
                "info functions",
                "info functions deposit",
                "info functions Nope",
                "info address",
                "info address deposit",
                f"info address {deposit_sig_selector}",
                "info address Nope.foo",
                "info logs",
                "bt",
                "backtrace",
                "where",
                "frame",
                "frame 0",
                "frame 9",
                "frame x",
                "f 0",
                "up",
                "down",
                "list",
                "l 40",
                "list Bank.sol:40",
                "l nonsense",
                "list Bank.sol:zz",
                "disassemble",
                "disas",
                "x/8xg 0x40",
                "x/32xb 0x40",
                "x/4xw 0x80",
                "x/2xh 0x40",
                "x/4xb 0x40",
                "x/1d 0x40",
                "x/4dg 0x40",
                "x/4u 0x40",
                "x/4o 0x40",
                "x/4t 0x40",
                "x/4c 0x40",
                "x/s 0xa0",
                "x",
                "x/2xb",
                "x/4xz 0",
                "x bad",
                "find 6052",
                "find zz",
                "find",
                f"parity Bank 0x{deployed_hex}",
                "parity 0xdeadbeef",
                "parity",
                "provenance",
                "provenance status",
                "provenance on",
                "provenance status",
                "why 0",
                "why",
                "why x",
                "provenance off",
                "sig",
                "sig deposit",
                f"sig {deposit_sig_selector}",
                "sig deposit(uint256)",
                "sig Bank.deposit",
                "selector deposit",
                "sig Nope.foo",
                "print owner",
                "p",
                "p nope",
                "p owner",
                "p $1",
                "p $stack[0]",
                "p $storage[0]",
                "p $pc",
                "p $gas",
                "p $depth",
                "p $step",
                "p $sp",
                "p $mem[0x40]",
                "p $9",
                "p $gasused",
                "p 1 ether",
                "p totalDeposits + 1",
                "p name",
                "inspect owner",
                "ptype owner",
                "ptype",
                "call bump()",
                "call nope()",
                "call",
                "display owner",
                "display totalDeposits",
                "display",
                "undisplay 1",
                "display",
                "undisplay",
                "undisplay zz",
                "vm.warp(1735689600)",
                "vm.deal(owner, 1 ether)",
                f"vm.load({death}, 0x01)",
                "vm.assertEq(1, 2)",
                "vm.nope(1)",
                "vm.warp()",
                "mstore(0x80, 1)",
                "mload(0x40)",
                "sload($storage[0])",
                "asm mstore(0x40, 0xa0)",
                "assembly mload(0x40)",
                "yul pop(1)",
                "asm",
                "copy p owner",
                "copy",
                "y",
                "copy nonsense",
                "help",
                "h",
                "?",
                "help print",
                "help info",
                "help selectors",
                "help breakpoints",
                "help memory",
                "help mutation",
                "help gas",
                "help locals",
                "help assembly",
                "help asm",
                "help yul",
                "help foundry",
                "help cheatcodes",
                "help vm",
                "help nope",
                "brekapoint 12",
                "condition 1 2",
                "ignore 1 2",
                "bogusop(1)",
                "b Bank.sol:53 if amount > 1",
                "b Bank.sol:56 if totalDeposits > 100",
                "b Bank.sol:53 if nope > 1",
                "b LOG2",
                "info breakpoints",
                "c",
                "info breakpoints",
                "info logs",
                "c",
                "info logs",
                "stepi",
                "info logs",
                "info frame",
                "info args",
                "bt",
                "delete",
                "c",
                "info registers",
                "continue",
                "cont",
                "bt",
                "quit",
                "exit",
            ],
        },
        {
            "name": "breakpoints and watchpoints",
            "setup": [lambda c: create_bank("Main", 0), lambda c: create_callee(), lambda c: deposit(c[0], 20)],
            "opening": True,
            "trace": lambda address, _callee: deposit(address, 10),
            "commands": [
                "b",
                "break Bank.sol:53",
                "br Bank.sol:56",
                "b deposit",
                "b SSTORE",
                "b *0x0",
                "b receiveValue",
                "b nope",
                "tbreak Callee.receiveValue",
                "b Bank.sol:53 if amount > 1",
                "b Bank.sol:56 if totalDeposits > 100",
                "b Bank.sol:56 if nope > 1",
                "info breakpoints",
                "watch totalDeposits",
                "rwatch feeBps",
                "awatch balances[msg.sender]",
                "watch *0x80",
                "rwatch *0x80",
                "watch bogus",
                "watch",
                "info breakpoints",
                "disable 2",
                "info breakpoints",
                "enable 2",
                "enable",
                "disable",
                "info breakpoints",
                "enable",
                "d 99",
                "delete x",
                "delete 14 13",
                "info breakpoints",
                "c",
                "info breakpoints",
                "c",
                "c",
                "delete 11 12",
                "c",
                "info breakpoints",
                "delete",
                "info breakpoints",
                "c",
                "cont",
                "continue",
                "q",
            ],
        },
        {
            "name": "stepping",
            "setup": [lambda c: create_bank("Main", 0)],
            "opening": True,
            "trace": lambda address, _callee: deposit(address, 10),
            "commands": [
                "step",
                "stepi",
                "stepi 2",
                "si",
                "nexti",
                "nexti 2",
                "ni",
                "next",
                "next 2",
                "n",
                "s",
                "until 47",
                "u",
                "until 48",
                "advance Bank.sol:49",
                "finish",
                "fin",
                "c",
                "cont",
                "continue",
                "q",
            ],
        },
        {
            "name": "nested frame and locals",
            "setup": [lambda c: create_bank("Main", 0), lambda c: create_callee()],
            "breakpoints": [{"op": "function", "name": "receiveValue"}],
            "opening": False,
            "trace": lambda address, callee_address: forward(address, callee_address, 7),
            "commands": [
                "bt",
                "where",
                "frame 0",
                "frame 1",
                "up",
                "down",
                "f 1",
                "info frame",
                "info args",
                "info locals",
                "info registers",
                "info gas",
                "info storage",
                "info storage Callee",
                lambda: f"jump 0x{CURRENT_PROC[0].session.last_snapshot.pc:x}",
                "set var v = 3",
                "set var v = 4",
                "bind v = $stack[0]",
                "bind v $stack[0]",
                "bind",
                "bind x",
                "reseat",
                "reseat --push",
                "reseat 5",
                "reseat abc",
                "info registers",
                "x/4xg 0x40",
                "find 00",
                "ptype v",
                "p v",
                "display v",
                "undisplay",
                "list",
                "disas",
                "c",
                "c",
                "reset",
                "info",
                "run " + run_payload,
                "info registers",
                "r",
                "q",
            ],
        },
        {
            "name": "mutation",
            "setup": [lambda c: create_bank("Main", 0)],
            "opening": True,
            "trace": lambda address, _callee: deposit(address, 50),
            "commands": [
                "set var totalDeposits = 5",
                "set totalDeposits = 7",
                "set var fee = 1",
                "set fee = 2",
                "set $gas = 1000000",
                "set $stack[0] = 1",
                "set $mem[0x40] = 1",
                "set $storage[9] = 2",
                "set $bogus = 1",
                "set",
                "set var",
                "set $gas = two",
                lambda: f"set $pc = 0x{CURRENT_PROC[0].session.last_snapshot.pc:x}",
                "info registers",
                "info storage",
                lambda: f"jump 0x{CURRENT_PROC[0].session.last_snapshot.pc:x}",
                "jump",
                "jump zz",
                "asm mstore(0x80, 1)",
                "c",
                "reset",
                "quit",
            ],
        },
        {
            "name": "require revert",
            "setup": [lambda c: create_bank("Main", 0)],
            "opening": True,
            "trace": lambda address, _callee: {
                "to": address,
                "data": withdraw_selector + abi_encode(["uint256"], [10**30]),
                "value": 0,
            },
            "commands": [
                "c",
                "info registers",
                "info frame",
                "bt",
                "list",
                "x/4xg 0x40",
                "info logs",
                "c",
                "info",
                "continue",
                "quit",
            ],
        },
    ]

    recorded = [run_scenario(project, spec) for spec in scenarios]
    payload = {
        "caller": CALLER,
        "console_message": DEFAULT_CONSOLE_MESSAGE,
        "run_message": RUN_CONSOLE_MESSAGE,
        "console_address": "0x" + CONSOLE_ADDRESS.hex(),
        "stop_at_start": False,
        "scenarios": recorded,
    }
    REFERENCE.write_text(json.dumps(payload, indent=1, sort_keys=True) + "\n", encoding="utf-8", newline="\n")
    print(f"wrote {REFERENCE}")


if __name__ == "__main__":
    main()
