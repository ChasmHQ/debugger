"""Freeze the terminal UI's geometry and pane text for the Rust port.

Run with the debugger virtualenv, from the repository root:
    .venv/Scripts/python.exe tests/parity/gen_tui_reference.py

Writes tests/parity/reference/tui.json. Two independent halves:

* `regions` records what Textual resolves for the widget tree in `chasm.tcss` at a
  grid of terminal sizes. The Rust `LayoutSpec` resolver must reproduce every
  rectangle, including the floor-based rounding percentages and `fr` units use.
* `panes` records the exact plain text and styled spans the pane renderers produce
  for synthetic snapshots. The pane classes are the real ones, rendered inside a
  headless Textual app so `Content.from_rich_text` resolves styles the same way the
  live UI does; a subclass fixes `inner_width` so a case can probe any pane width.

No DebugSession, project or VM is involved: the inputs are plain dataclasses.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

from textual.app import App
from textual.color import Color
from textual.containers import Horizontal, Vertical
from textual.content import Content
from textual.style import Style
from textual.widgets import Input

from chasm_debugger.frames import BacktraceRow, FrameSnapshot, FunctionInfo, StackEntry
from chasm_debugger.locals.values import LocalValue
from chasm_debugger.tui.app import CSS_PATH
from chasm_debugger.tui.layout import (
    _hex_compact,
    _is_zero,
    local_stack_labels,
    memory_region,
    pending_storage_slot,
)
from chasm_debugger.tui.panes import (
    CallStackPane,
    CommandLog,
    DisassemblyPane,
    MemoryPane,
    SourcePane,
    StackPane,
    StatusBar,
    StoragePane,
    VariablesPane,
)

HERE = Path(__file__).resolve().parent
REFERENCE = HERE / "reference" / "tui.json"
ROOT = HERE.parents[1]

WIDGET_IDS = [
    "status",
    "main",
    "left",
    "source",
    "lowlevel",
    "disasm",
    "stack",
    "memory",
    "right",
    "callstack",
    "variables",
    "storage",
    "log",
    "prompt",
]

PANE_IDS = [
    "source",
    "disasm",
    "stack",
    "memory",
    "callstack",
    "variables",
    "storage",
    "log",
]

# Sizes chosen to walk the percentages through every interesting remainder without
# falling into the screen-scrollbar overflow that only happens below ten rows.
REGION_SIZES = [
    (width, height)
    for width in (60, 80, 99, 100, 120, 150, 151, 200)
    for height in (16, 20, 24, 30, 36, 46, 60)
]

LAYOUT_SPEC = {
    "status_height": 1,
    "log_height_percent": 30,
    "log_min_height": 4,
    "prompt_height": 3,
    "left_width_percent": 67,
    "right_width_percent": 33,
    "source_min_height": 6,
    "lowlevel_height_percent": 45,
    "lowlevel_min_height": 8,
    "disasm_width_percent": 25,
    "stack_width_percent": 31,
    "memory_width_percent": 44,
    "callstack_height_percent": 30,
    "callstack_min_height": 5,
    "variables_height_percent": 34,
    "variables_min_height": 5,
    "storage_min_height": 5,
}


def verify_layout_spec() -> None:
    """The copy above must stay identical to the frozen CSS inventory."""
    inventory = json.loads(
        (HERE / "reference" / "inventory.json").read_text(encoding="utf-8")
    )
    layout = inventory["tui_layout"]

    def cells(entry: dict, key: str) -> int:
        return int(entry[key])

    def percent(entry: dict, key: str) -> int:
        value = entry[key]
        assert value.endswith("%"), (entry, key)
        return int(value[:-1])

    recorded = {
        "status_height": cells(layout["status"], "height"),
        "log_height_percent": percent(layout["log"], "height"),
        "log_min_height": cells(layout["log"], "min-height"),
        "prompt_height": cells(layout["prompt"], "height"),
        "left_width_percent": percent(layout["left"], "width"),
        "right_width_percent": percent(layout["right"], "width"),
        "source_min_height": cells(layout["source"], "min-height"),
        "lowlevel_height_percent": percent(layout["lowlevel"], "height"),
        "lowlevel_min_height": cells(layout["lowlevel"], "min-height"),
        "disasm_width_percent": percent(layout["disasm"], "width"),
        "stack_width_percent": percent(layout["stack"], "width"),
        "memory_width_percent": percent(layout["memory"], "width"),
        "callstack_height_percent": percent(layout["callstack"], "height"),
        "callstack_min_height": cells(layout["callstack"], "min-height"),
        "variables_height_percent": percent(layout["variables"], "height"),
        "variables_min_height": cells(layout["variables"], "min-height"),
        "storage_min_height": cells(layout["storage"], "min-height"),
    }
    if recorded != LAYOUT_SPEC:
        raise SystemExit(f"layout spec drifted from inventory.json: {recorded!r}")


def compose_tree():
    # Same tree as ChasmApp.compose, so the CSS resolves exactly as it does live.
    yield StatusBar(id="status")
    with Horizontal(id="main"):
        with Vertical(id="left"):
            yield SourcePane(id="source")
            with Horizontal(id="lowlevel"):
                yield DisassemblyPane(id="disasm")
                yield StackPane(id="stack")
                yield MemoryPane(id="memory")
        with Vertical(id="right"):
            yield CallStackPane(id="callstack")
            yield VariablesPane(id="variables")
            yield StoragePane(id="storage")
    yield CommandLog(id="log")
    yield Input(placeholder="(chasm) type a gdb command, or `help`", id="prompt")


class ProbeApp(App):
    CSS_PATH = CSS_PATH

    def __init__(self) -> None:
        super().__init__()
        self.theme = "ansi-dark"

    def compose(self):
        yield from compose_tree()


# ==================================================================
# span normalisation
# ==================================================================


def style_attributes(style: Style | str) -> dict:
    """Canonical attributes for a Content span style.

    Textual keeps a span style either as a raw markup string (`Content.stylize`) or as a
    parsed `Style` (`Content.from_rich_text`); both mean the same thing here. Only the
    load-bearing attributes are recorded, so the Rust model does not need to mirror
    Textual's whole style object.
    """
    if isinstance(style, str):
        try:
            style = Style.parse(style)
        except Exception:
            return {"raw": style}
    attributes: dict[str, object] = {}
    for name in ("bold", "dim", "italic", "underline", "reverse"):
        if getattr(style, name, None):
            attributes[name] = True
    foreground = style.foreground
    if foreground is not None:
        attributes["fg"] = color_name(foreground)
    background = style.background
    if background is not None:
        attributes["bg"] = color_name(background)
    return attributes


def color_name(color: Color) -> str:
    if color.ansi is not None:
        return f"ansi:{color.ansi}"
    return f"#{color.r:02x}{color.g:02x}{color.b:02x}"


def record(content: Content, inner_width: int | None = None) -> dict:
    record = {
        "plain": content.plain,
        "spans": [
            {"start": span.start, "end": span.end, "style": style_attributes(span.style)}
            for span in content.spans
        ],
    }
    if inner_width is not None:
        record["inner_width"] = inner_width
    return record


def fixed(cls, width: int):
    """The real pane class with a fixed inner width, for probing arbitrary widths."""

    class Fixed(cls):
        @property
        def inner_width(self) -> int:
            return max(12, width)

    Fixed.__name__ = f"Fixed{cls.__name__}"
    return Fixed


# ==================================================================
# synthetic snapshots
# ==================================================================


def sample_function() -> FunctionInfo:
    return FunctionInfo(
        name="deposit",
        kind="function",
        contract="Bank",
        file_id=0,
        start=120,
        length=90,
        parameters=(("uint256", "amount"), ("address", "who")),
    )


def sample_locals() -> tuple[LocalValue, ...]:
    return (
        LocalValue(
            name="amount",
            type_label="uint256",
            display="2000000000000000000 (2 ether)",
            kind="param",
            position=5,
            words=(1,),
        ),
        LocalValue(
            name="who",
            type_label="address",
            display="0x000000000000000000000000000000000000a11ce",
            kind="param",
            position=4,
            words=(1,),
        ),
        # Two words: the calldata pointer and its length.
        LocalValue(
            name="label",
            type_label="string",
            display="hello",
            kind="local",
            position=2,
            words=(1, 2),
        ),
        LocalValue(
            name="nickname",
            type_label="string",
            display="",
            available=False,
            reason="not allocated yet",
            kind="local",
            position=None,
            words=(),
        ),
    )


def sample_backtrace() -> tuple[BacktraceRow, ...]:
    return (
        BacktraceRow(
            index=0,
            name="Bank.deposit(uint256,address)",
            line=46,
            pc=0x42,
            kind="solidity",
            source_key="Bank.sol",
        ),
        BacktraceRow(
            index=1,
            name="Bank._fee(uint256)",
            line=32,
            pc=0x99,
            kind="solidity",
            detail="internal",
        ),
        BacktraceRow(
            index=2,
            name="<compiler-generated>",
            line=0,
            pc=0x101,
            kind="evm",
            detail="delegatecall",
        ),
        BacktraceRow(
            index=3,
            name="Vault.withdraw(uint256,address,bytes)",
            line=0,
            pc=0x1234,
            kind="solidity",
            detail="a very long detail that will not fit",
        ),
    )


def locals_with_edge() -> tuple[LocalValue, ...]:
    """The sample locals plus one measured at the frame base (index -1, so absent)."""
    return (
        *sample_locals(),
        LocalValue(
            name="edge",
            type_label="uint256",
            display="0",
            kind="local",
            position=len(sample_snapshot().stack),
            words=(1,),
        ),
    )


def sample_snapshot(**overrides) -> FrameSnapshot:
    stack = (
        StackEntry(index=0, value=0xDEADBEEF, raw=b""),
        StackEntry(index=1, value=0x40, raw=b""),
        StackEntry(index=2, value=0x1234, raw=b""),
        StackEntry(index=3, value=(1 << 255) + 123456789, raw=b""),
        StackEntry(index=4, value=0, raw=b""),
        StackEntry(index=5, value=2000000000000000000, raw=b""),
    )
    base = {
        "step": 12,
        "pc": 0x42,
        "opcode": 0x55,
        "mnemonic": "SSTORE",
        "depth": 1,
        "gas_remaining": 123456,
        "gas_used": 2345,
        "gas_limit": 1_000_000,
        "gas_refund": 0,
        "address": bytes.fromhex("00" * 19 + "01"),
        "code_address": bytes.fromhex("00" * 19 + "01"),
        "sender": bytes.fromhex("00" * 19 + "02"),
        "origin": bytes.fromhex("00" * 19 + "02"),
        "value": 2 * 10**18,
        "calldata": b"\x6e\x55\x3f\x65",
        "is_static": False,
        "stack": stack,
        "memory_size": 0x200,
        "memory": bytes(range(0xA0)),
        "contract_name": "Bank",
        "source_key": "Bank.sol",
        "file_id": 0,
        "line": 11,
        "col": 8,
        "end_line": 11,
        "jump": "-",
        "function": sample_function(),
        "backtrace": sample_backtrace(),
        "locals": sample_locals(),
        "stop_reason": "step",
        "hit_breakpoints": (),
        "static_gas": 42,
        "annotation": "",
    }
    base.update(overrides)
    return FrameSnapshot(**base)


def frame_json(snapshot: FrameSnapshot | None) -> dict | None:
    if snapshot is None:
        return None
    function = snapshot.function
    return {
        "mnemonic": snapshot.mnemonic,
        "stack": [
            {"index": entry.index, "value": f"0x{entry.value:x}"}
            for entry in snapshot.stack
        ],
        "memory": snapshot.memory.hex(),
        "memory_size": snapshot.memory_size,
        "source_key": snapshot.source_key,
        "line": snapshot.line,
        "contract_name": snapshot.contract_name,
        "function": (
            None
            if function is None
            else {
                "contract": function.contract,
                "name": function.name,
                "kind": function.kind,
                "parameters": [kind for kind, _name in function.parameters],
            }
        ),
        "backtrace": [
            {
                "index": entry.index,
                "name": entry.name,
                "line": entry.line,
                "pc": entry.pc,
                "kind": entry.kind,
                "detail": entry.detail,
                "source_key": entry.source_key,
            }
            for entry in snapshot.backtrace
        ],
        "locals": [
            {
                "name": local.name,
                "kind": local.kind,
                "available": local.available,
                "position": local.position,
                "words": len(local.words or ()),
            }
            for local in snapshot.locals
        ],
        "static_gas": snapshot.static_gas,
        "gas_remaining": snapshot.gas_remaining,
        "gas_limit": snapshot.gas_limit,
        "depth": snapshot.depth,
        "pc": snapshot.pc,
        "is_static": snapshot.is_static,
        "stop_reason": snapshot.stop_reason,
        "annotation": snapshot.annotation,
    }


# ==================================================================
# geometry
# ==================================================================


async def measure_regions() -> list[dict]:
    cases = []
    for width, height in REGION_SIZES:
        app = ProbeApp()
        async with app.run_test(size=(width, height)) as pilot:
            await pilot.pause()
            rects = {}
            inner_widths = {}
            for widget_id in WIDGET_IDS:
                widget = app.query_one(f"#{widget_id}")
                x, y, w, h = widget.region
                rects[widget_id] = [x, y, w, h]
                if widget_id in PANE_IDS:
                    inner_widths[widget_id] = widget.inner_width
        cases.append(
            {
                "width": width,
                "height": height,
                "rects": rects,
                "inner_widths": inner_widths,
            }
        )
    return cases


# ==================================================================
# pane text
# ==================================================================


def source_snippet() -> str:
    return """// SPDX-License-Identifier: MIT
pragma solidity ^0.8.20;

contract Bank {
    mapping(address => uint256) public balances;
    uint256 public fee = 1;
    bytes32 public constant TAG = keccak256("deposit");
    bytes4 private constant SELECTOR = 0xdeadbeef;

    event Deposited(address indexed who, uint256 amount);

    function deposit() external payable {
        require(msg.value > fee, "too small");
        balances[msg.sender] += msg.value - fee;
        uint256 zero = 42;
        // a very long comment that keeps going and going so the source pane has to ellipsise it right here
        emit Deposited(msg.sender, zero);
    }
}
"""


async def render_panes() -> list[dict]:
    cases: list[dict] = []

    app = ProbeApp()
    async with app.run_test(size=(150, 46)) as pilot:
        await pilot.pause()
        status_bar = app.query_one("#status", StatusBar)
        log = app.query_one("#log", CommandLog)

        def add_source(
            name: str, snapshot, source_text, breakpoints, gas, width: int
        ) -> None:
            pane = fixed(SourcePane, width)()
            pane.render_source(snapshot, source_text, set(breakpoints), dict(gas))
            cases.append(
                {
                    "pane": "source",
                    "name": name,
                    "input": {
                        "frame": frame_json(snapshot),
                        "source_text": source_text,
                        "breakpoints": list(breakpoints),
                        "gas_by_line": {str(line): spent for line, spent in gas.items()},
                    },
                    **record(pane._rendered, pane.inner_width),
                }
            )

        def add_call_stack(name: str, snapshot, selected: int, width: int) -> None:
            pane = fixed(CallStackPane, width)()
            pane.render_stack(snapshot, selected=selected)
            cases.append(
                {
                    "pane": "call_stack",
                    "name": name,
                    "input": {"frame": frame_json(snapshot), "selected": selected},
                    **record(pane._rendered, pane.inner_width),
                }
            )

        def add_variables(
            name: str,
            snapshot,
            state_vars,
            args,
            displays,
            locals_,
            width: int,
        ) -> None:
            pane = fixed(VariablesPane, width)()
            pane.render_variables(
                snapshot,
                [tuple(row) for row in state_vars],
                [tuple(row) for row in args],
                [tuple(row) for row in displays],
                [tuple(row) for row in locals_],
            )
            cases.append(
                {
                    "pane": "variables",
                    "name": name,
                    "input": {
                        "frame": frame_json(snapshot),
                        "state_vars": [list(row) for row in state_vars],
                        "args": [list(row) for row in args],
                        "displays": [list(row) for row in displays],
                        "locals": [list(row) for row in locals_],
                    },
                    **record(pane._rendered, pane.inner_width),
                }
            )

        def add_storage(name: str, snapshot, rows, pending, width: int) -> None:
            pane = fixed(StoragePane, width)()
            pane.render_storage(snapshot, [tuple(row) for row in rows], pending)
            cases.append(
                {
                    "pane": "storage",
                    "name": name,
                    "input": {
                        "frame": frame_json(snapshot),
                        "rows": [list(row) for row in rows],
                        "pending_slot": pending,
                    },
                    **record(pane._rendered, pane.inner_width),
                }
            )

        def add_disassembly(name: str, rows, snapshot, width: int) -> None:
            pane = fixed(DisassemblyPane, width)()
            pane.render_disassembly([dict(row) for row in rows], snapshot)
            cases.append(
                {
                    "pane": "disassembly",
                    "name": name,
                    "input": {
                        "rows": [dict(row) for row in rows],
                        "frame": frame_json(snapshot),
                    },
                    **record(pane._rendered, pane.inner_width),
                }
            )

        def add_stack(name: str, snapshot, limit: int, width: int) -> None:
            pane = fixed(StackPane, width)()
            pane.render_stack_values(snapshot, limit=limit)
            cases.append(
                {
                    "pane": "stack",
                    "name": name,
                    "input": {"frame": frame_json(snapshot), "limit": limit},
                    **record(pane._rendered, pane.inner_width),
                }
            )

        def add_memory(name: str, snapshot, width: int) -> None:
            pane = fixed(MemoryPane, width)()
            pane.render_memory(snapshot)
            cases.append(
                {
                    "pane": "memory",
                    "name": name,
                    "input": {"frame": frame_json(snapshot)},
                    **record(pane._rendered, pane.inner_width),
                }
            )

        def add_status(name: str, snapshot, running: bool) -> None:
            status_bar.render_status(snapshot, running=running)
            content = status_bar.content
            cases.append(
                {
                    "pane": "status",
                    "name": name,
                    "input": {"frame": frame_json(snapshot), "running": running},
                    **record(
                        content if isinstance(content, Content) else Content(str(content))
                    ),
                }
            )

        def add_log(name: str, writes: list[str]) -> None:
            log.clear()
            for markup in writes:
                log.write(markup)
            cases.append(
                {
                    "pane": "log",
                    "name": name,
                    "input": {"writes": writes},
                    **record(log._rendered, log.inner_width),
                }
            )

        snippet = source_snippet()
        full_source = (ROOT / "tests/contracts/Bank.sol").read_text(encoding="utf-8")

        # -- source ----------------------------------------------------
        add_source("no snapshot", None, None, [], {}, 92)
        add_source("no source text", sample_snapshot(), None, [], {}, 92)
        add_source(
            "frame without source",
            sample_snapshot(line=0, source_key=None),
            "ignored",
            [],
            {},
            92,
        )
        for width in (92, 60, 44, 20, 12):
            add_source(
                f"bank snippet width {width}",
                sample_snapshot(),
                snippet,
                [4, 11],
                {4: 1234, 11: 7, 5: 0, 12: 1_234_567},
                width,
            )
        add_source(
            "bank.sol whole file",
            sample_snapshot(line=46, source_key="Bank.sol", function=None),
            full_source,
            [46],
            {46: 98765},
            92,
        )
        add_source("empty source text", sample_snapshot(line=1), "", [1], {}, 44)
        add_source(
            "crlf and surrounding newlines",
            sample_snapshot(line=1),
            "\n\ncontract A {\r\n}\r\n\r\n",
            [2],
            {},
            44,
        )
        add_source(
            "pragma range and lexer edges",
            sample_snapshot(line=5),
            """pragma solidity >= 0.8.0 < 0.9.0;
contract Edges {
    function f(address a, uint256 b) public pure returns (bool) {
        int128 n = -7;
        bytes4 tag = 0xdeadbeef;
        bool flag = a != address(0) && b > 1;
        string memory s = "unterminated;
        string memory s2 = 'single';
        uint256 h = 0XAbC;
        uint256 $bad = 2;
        block.timestamp; tx.origin;
        return flag;
    }
}
""",
            [4],
            {},
            60,
        )
        add_source(
            "block comments and tabs",
            sample_snapshot(line=3),
            '/* block\n   comment */\ncontract Tabs {\n\tuint256\tpublic\tvalue;\n\tfunction f() public {\n\t\temit E("a\\"b");\n\t}\n}\n',
            [2, 4],
            {},
            44,
        )
        add_source(
            "unicode comments and strings",
            sample_snapshot(line=3),
            '/* naïve block */\ncontract Unicode {\n    // café ☕\n    string public name = "héllo";\n    uint256 café = 1;\n    éther;\n}\n',
            [2],
            {},
            44,
        )

        # -- call stack ------------------------------------------------
        add_call_stack("selected internal frame", sample_snapshot(), 1, 42)
        add_call_stack("narrow", sample_snapshot(), 3, 20)
        add_call_stack("very narrow", sample_snapshot(), 0, 12)
        add_call_stack("no frames", sample_snapshot(backtrace=()), 0, 42)
        add_call_stack("no snapshot", None, 0, 42)

        # -- variables -------------------------------------------------
        state_vars = [
            ("owner", "address", "0x000000000000000000000000000000000000a11ce"),
            ("balances", "mapping(address => uint256)", "<mapping: query a key>"),
        ]
        args = [
            ("who", "address", "0x000000000000000000000000000000000000a11ce"),
            ("amount", "uint256", "2000000000000000000 (2 ether)"),
        ]
        displays = [("balances[who]", "2000000000000000000"), ("$stack[0]", "0xdeadbeef")]
        locals_ = [
            ("fee", "uint256", "5"),
            ("nickname", "string", "<unavailable>"),
            ("labelWithAVeryLongName", "string", "hello world"),
        ]
        for width in (42, 30, 12):
            add_variables(
                f"all four groups width {width}",
                sample_snapshot(),
                state_vars,
                args,
                displays,
                locals_,
                width,
            )
        add_variables("empty", sample_snapshot(), [], [], [], [], 42)
        add_variables("no snapshot", None, state_vars, args, displays, locals_, 42)
        add_variables(
            "state and watches only", sample_snapshot(), state_vars, [], displays, [], 30
        )

        # -- storage ---------------------------------------------------
        storage_rows = [
            (0, 0, "owner", "address", "0x000000000000000000000000000000000000a11ce"),
            (0, 12, "feeBps", "uint96", "25"),
            (2, 0, "balances", "mapping(address => uint256)", "<mapping: query a key>"),
            (5, 0, "name", "string", "token name"),
            (4294967296, 0, "farAway", "uint256", "0"),
        ]
        for width in (42, 30, 12):
            add_storage(
                f"layout width {width}", sample_snapshot(), storage_rows, 2, width
            )
        add_storage("no pending slot", sample_snapshot(), storage_rows[:4], None, 42)
        add_storage("no rows", sample_snapshot(), [], None, 42)
        add_storage("no snapshot", None, storage_rows, 2, 42)

        # -- disassembly -----------------------------------------------
        disassembly_rows = [
            {
                "pc": 0x40,
                "text": "PUSH1 0x80",
                "current": False,
                "jumpdest": False,
                "line": 10,
            },
            {
                "pc": 0x42,
                "text": "JUMPDEST",
                "current": True,
                "jumpdest": True,
                "line": 11,
            },
            {
                "pc": 0x43,
                "text": "SSTORE",
                "current": False,
                "jumpdest": False,
                "line": 11,
            },
            {
                "pc": 0x44,
                "text": "PUSH2 0x1234",
                "current": False,
                "jumpdest": False,
                "line": 0,
            },
            {
                "pc": 0x1234,
                "text": "CALL",
                "current": False,
                "jumpdest": False,
                "line": 0,
            },
        ]
        for width in (44, 30, 17):
            add_disassembly(
                f"window width {width}", disassembly_rows, sample_snapshot(), width
            )
        add_disassembly(
            "no static gas", disassembly_rows, sample_snapshot(static_gas=None), 44
        )
        add_disassembly("no rows", [], sample_snapshot(), 44)

        # -- stack -----------------------------------------------------
        for width in (23, 30, 12):
            add_stack(f"operands and locals width {width}", sample_snapshot(), 0, width)
        add_stack("limited to three", sample_snapshot(), 3, 30)
        add_stack("empty stack", sample_snapshot(stack=()), 0, 30)
        add_stack("no snapshot", None, 0, 30)
        add_stack(
            "call with six operands",
            sample_snapshot(mnemonic="DELEGATECALL"),
            0,
            30,
        )
        add_stack(
            "local at the frame base",
            sample_snapshot(locals=locals_with_edge()),
            0,
            30,
        )

        # -- memory ----------------------------------------------------
        for width in (36, 60, 100, 125, 17, 12):
            add_memory(f"scratch to zero slot width {width}", sample_snapshot(), width)
        add_memory(
            "all zeroes",
            sample_snapshot(memory=bytes(0x40), memory_size=0x40),
            36,
        )
        add_memory(
            "short and exact",
            sample_snapshot(memory=bytes(range(0x30)), memory_size=0x30),
            60,
        )
        add_memory(
            "partial giant in a multi-giant row",
            sample_snapshot(memory=bytes(range(0x25)), memory_size=0x80),
            60,
        )
        add_memory("empty memory", sample_snapshot(memory=b"", memory_size=0), 60)
        add_memory("no snapshot", None, 60)

        # -- status ----------------------------------------------------
        add_status("running", None, True)
        add_status("not running", None, False)
        add_status("paused with source", sample_snapshot(), False)
        add_status(
            "static error",
            sample_snapshot(is_static=True, stop_reason="error", annotation="out of gas"),
            False,
        )
        add_status(
            "no function, named contract",
            sample_snapshot(function=None),
            False,
        )
        add_status(
            "unknown code",
            sample_snapshot(function=None, contract_name=None, source_key=None, line=0),
            False,
        )
        add_status(
            "delegatecall hint",
            sample_snapshot(
                mnemonic="DELEGATECALL", gas_remaining=9_876_543, gas_limit=12_345_678
            ),
            False,
        )

        # -- log -------------------------------------------------------
        add_log("welcome", ["[bold]Chasm[/bold]  Solidity/EVM debugger on REVM"])
        add_log(
            "echo and error",
            [
                "[bold green](chasm)[/bold green] step",
                "[bold red]error:[/bold red] keep going",
            ],
        )
        add_log("dim notice", ["[dim]low-level panes shown[/dim]"])
        add_log(
            "multi line and escapes",
            [
                "[bold]one[/bold]\n[dim]two[/dim]",
                "p balances\\[who]",
                "a \\[literal] bracket",
            ],
        )
        add_log(
            "nested and auto close",
            ["[bold][red]both[/red][/bold]", "[bold green]a[/] b"],
        )
        add_log("parse failure falls back to text", ["[/]"])
        add_log("unparsable tag falls back to text", ["[bold>]x[/bold>]"])
        add_log("semicolon tag falls back to text", ["[bold;red]x[/]"])
        add_log("unclosed tag extends to the end", ["[bold]still bold"])
        add_log(
            "style abbreviations",
            ["[b]bold[/b] [i]italic[/i] [u]underline[/u] [r]reverse[/r]"],
        )
        add_log(
            "hex colour and reordered close",
            ["[#ff0000]red[/]", "[bold red]x[/red bold]"],
        )
        add_log("markup spanning lines", ["[bold]a\nb[/bold]"])
        backslash = "\\"
        add_log(
            "backslash runs before a bracket",
            [
                "a" + backslash + "[b]",
                "a" + backslash * 2 + "[b]",
                "a" + backslash * 3 + "[b]",
                "a" + backslash * 2 + "b",
                "[bold]x[/bold]" + backslash,
                "path C:" + backslash + "Users" + backslash + "[x]",
            ],
        )
        add_log(
            "bounded scrollback", ["\n".join(f"line-{index}" for index in range(2002))]
        )

    return cases


# ==================================================================
# pure helpers from layout.py
# ==================================================================


def record_helpers() -> dict:
    offsets = [0x00, 0x20, 0x3F, 0x40, 0x41, 0x5F, 0x60, 0x7F, 0x80, 0x100]
    hex_values = [0, 1, 7, 0x0F, 0x10, 0x40, 0x0700, 0x0012, 0xDEADBEEF, (1 << 255) + 123456789, (1 << 256) - 1]
    words = ["", "0", "0000  ", "0x0", "100", "0001", "   ", "abc0"]
    mnemonic_snapshots = [
        ("sstore", sample_snapshot(mnemonic="SSTORE")),
        ("sload", sample_snapshot(mnemonic="SLOAD")),
        ("add", sample_snapshot(mnemonic="ADD")),
        ("empty stack", sample_snapshot(mnemonic="SSTORE", stack=())),
        ("none", None),
    ]
    label_frames = [
        ("sample locals", sample_snapshot()),
        ("edge local", sample_snapshot(locals=locals_with_edge())),
        ("no locals", sample_snapshot(locals=())),
        ("none", None),
    ]
    return {
        "memory_region": [
            {"offset": offset, "region": memory_region(offset)} for offset in offsets
        ],
        "hex_compact": [
            {
                "value": f"0x{value:x}",
                "budget": budget,
                "text": _hex_compact(value, budget),
            }
            for value in hex_values
            for budget in (20, 10, 4)
        ],
        "is_zero": [{"word": word, "zero": _is_zero(word)} for word in words],
        "pending_storage_slot": [
            {
                "name": name,
                "frame": frame_json(snapshot),
                "slot": None
                if snapshot is None
                else (
                    None
                    if pending_storage_slot(snapshot) is None
                    else f"0x{pending_storage_slot(snapshot):x}"
                ),
            }
            for name, snapshot in mnemonic_snapshots
        ],
        "local_stack_labels": [
            {
                "name": name,
                "frame": frame_json(snapshot),
                "labels": (
                    {}
                    if snapshot is None
                    else {
                        str(index): [label, kind]
                        for index, (label, kind) in sorted(
                            local_stack_labels(snapshot).items()
                        )
                    }
                ),
            }
            for name, snapshot in label_frames
        ],
    }


# ==================================================================
# main
# ==================================================================


async def main() -> None:
    verify_layout_spec()
    regions = await measure_regions()
    panes = await render_panes()
    reference = {
        "layout_spec": LAYOUT_SPEC,
        "regions": regions,
        "panes": panes,
        "helpers": record_helpers(),
    }
    REFERENCE.parent.mkdir(parents=True, exist_ok=True)
    REFERENCE.write_text(json.dumps(reference, indent=1) + "\n", encoding="utf-8")
    print(f"wrote {REFERENCE} ({len(regions)} region cases, {len(panes)} pane cases)")


if __name__ == "__main__":
    asyncio.run(main())
