"""Freeze the fullscreen Textual app shell for the Rust port.

Run with the debugger virtualenv, from the repository root:
    .venv/Scripts/python.exe tests/parity/gen_tui_app_reference.py

Writes tests/parity/reference/tui_app.json.

The oracle is the real `chasm_debugger.tui.app.ChasmApp`: its compose tree, CSS,
bindings, focus handling, scrolling, prompt, log and pane anchoring all run exactly as
they do in the terminal. Only the VM is replaced, by a scripted `FakeSession` plus
`FakeCommands`, so a key sequence produces the same screen on every run (a live chain
would use random account addresses and real timing). Each recorded command also carries
the frame and pane payload it produced, which is what the Rust fake executor replays.

Every step records the full composited screen: one run list per row (cell count plus a
style-table index), the cursor, focus, prompt text/cursor, per-pane scroll offsets and
anchor state. Cursor blinking is pinned off before the first capture (`--` a flashing
cursor would make the recording time-dependent); the cursor cell is still rendered, only
the blink timer is stopped.

Two Textual quirks are recorded rather than smoothed over:

* `app.cursor_position` is stale (the value from the Input's first layout) until the
  Input's value changes, so the gate compares `prompt.cursor_screen_offset` -- the
  Input's own logical cursor -- which is the meaningful one. Both values are in the
  recording.
* The command palette (`super+p`) is a Textual modal screen. Its own overlay is listed
  in each step's `unsupported_regions` (the union of its widget boxes); the Rust port
  keeps the base screen underneath exact and compares every cell outside that box.
  The open/close state, active screen name and focus are still compared.
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from rich.color import ColorType

from chasm_debugger.commands import CommandResult
from chasm_debugger.frames import BacktraceRow, FrameSnapshot, FunctionInfo, StackEntry
from chasm_debugger.locals.values import LocalValue
from chasm_debugger.tui.app import ChasmApp

HERE = Path(__file__).resolve().parent
REFERENCE = HERE / "reference" / "tui_app.json"
ROOT = HERE.parents[1]

PANE_IDS = ("source", "disasm", "stack", "memory", "callstack", "variables", "storage", "log")

BANK_SOL = (ROOT / "tests/contracts/Bank.sol").read_text(encoding="utf-8")


# ==================================================================
# canonical styles
# ==================================================================


def color_key(color: Any) -> str | None:
    if color is None:
        return None
    color_type = getattr(color, "type", None)
    if color_type == ColorType.DEFAULT:
        return None
    if color_type == ColorType.STANDARD:
        return f"ansi:{color.number}"
    if color_type == ColorType.EIGHT_BIT:
        return f"ansi256:{color.number}"
    triplet = color.triplet
    return f"#{triplet.red:02x}{triplet.green:02x}{triplet.blue:02x}"


def style_key(style: Any) -> str:
    """A canonical string for a rich Style: the attributes the port compares."""
    parts: list[str] = []
    for name in ("bold", "dim", "italic", "underline", "reverse"):
        if getattr(style, name, None):
            parts.append(name)
    foreground = color_key(style.color)
    background = color_key(style.bgcolor)
    if foreground is not None:
        parts.append(f"fg={foreground}")
    if background is not None:
        parts.append(f"bg={background}")
    return ";".join(parts) or "default"


class StyleTable:
    def __init__(self) -> None:
        self.ids: dict[str, int] = {}
        self.styles: list[str] = []

    def intern(self, key: str) -> int:
        index = self.ids.get(key)
        if index is None:
            index = len(self.styles)
            self.ids[key] = index
            self.styles.append(key)
        return index


def record_screen(app) -> dict:
    """Rows as runs of (cells, style id), plus the style table they index."""
    table = StyleTable()
    rows: list[dict] = []
    for strip in app.screen._compositor.render_strips():
        text_parts: list[str] = []
        runs: list[list[int]] = []
        for segment in strip._segments:
            style_id = table.intern(style_key(segment.style))
            cell_count = len(segment.text)
            if cell_count == 0:
                continue
            text_parts.append(segment.text)
            if runs and runs[-1][1] == style_id:
                runs[-1][0] += cell_count
            else:
                runs.append([cell_count, style_id])
        rows.append({"text": "".join(text_parts), "runs": runs})
    return {"rows": rows, "styles": table.styles}


# ==================================================================
# synthetic VM
# ==================================================================


def function_deposit(line: int = 46) -> FunctionInfo:
    return FunctionInfo(
        name="deposit",
        kind="function",
        contract="Bank",
        file_id=0,
        start=120,
        length=90,
        parameters=(("uint256", "amount"), ("address", "who")),
    )


def locals_for(frame: int) -> tuple[LocalValue, ...]:
    base = [
        LocalValue(
            name="amount",
            type_label="uint256",
            display="2000000000000000000 (2 ether)",
            kind="param",
            position=5,
            words=(1,),
            abi_type="uint256",
        ),
        LocalValue(
            name="who",
            type_label="address",
            display="0x000000000000000000000000000000000000a11ce",
            kind="param",
            position=4,
            words=(1,),
            abi_type="address",
        ),
        LocalValue(
            name="fee",
            type_label="uint256",
            display="5000000000000000",
            kind="local",
            position=2,
            words=(1,),
            abi_type="uint256",
        ),
        LocalValue(
            name="label",
            type_label="string",
            display="hello",
            kind="local",
            position=1,
            words=(1, 2),
            abi_type="string",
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
    ]
    if frame == 2:
        base.append(
            LocalValue(
                name="pending",
                type_label="uint256",
                display="17",
                kind="local",
                position=3,
                words=(1,),
                abi_type="uint256",
            )
        )
    return tuple(base)


def backtrace_for(frame: int) -> tuple[BacktraceRow, ...]:
    rows = [
        BacktraceRow(
            index=0,
            name="Bank.deposit(uint256,address)",
            line=46 if frame != 1 else 47,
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
            source_key="Bank.sol",
        ),
    ]
    if frame == 2:
        rows.append(
            BacktraceRow(
                index=2,
                name="<compiler-generated>",
                line=0,
                pc=0x101,
                kind="evm",
                detail="delegatecall",
            )
        )
        rows.append(
            BacktraceRow(
                index=3,
                name="Vault.withdraw(uint256,address,bytes)",
                line=0,
                pc=0x1234,
                kind="solidity",
                detail="a very long detail that will not fit",
                source_key="Vault.sol",
            )
        )
    return tuple(rows)


def stack_for(frame: int) -> tuple[StackEntry, ...]:
    values = [0xDEADBEEF, 0x40, 0x1234, (1 << 255) + 123456789, 0, 2000000000000000000]
    if frame == 1:
        values = [0x40, 0x1234, 0x77, 0, 2000000000000000000]
    elif frame == 2:
        values = [0x40, 0x60, 0xA0, 0, 0, 2000000000000000000, 0xCAFE]
    return tuple(
        StackEntry(index=index, value=value, raw=b"")
        for index, value in enumerate(values)
    )


FRAME_INFO = {
    0: dict(line=46, pc=0x42, mnemonic="SSTORE", stop_reason="breakpoint", annotation="breakpoint 1", depth=1),
    1: dict(line=47, pc=0x51, mnemonic="ADD", stop_reason="step", annotation="", depth=1),
    2: dict(line=48, pc=0x62, mnemonic="CALL", stop_reason="step", annotation="", depth=2),
    3: dict(line=12, pc=0x10, mnemonic="JUMPDEST", stop_reason="finish", annotation="", depth=1),
    4: dict(line=46, pc=0x43, mnemonic="SLOAD", stop_reason="stepi", annotation="", depth=1),
    5: dict(line=47, pc=0x52, mnemonic="MLOAD", stop_reason="nexti", annotation="", depth=1),
    6: dict(line=49, pc=0x70, mnemonic="RETURN", stop_reason="breakpoint", annotation="breakpoint 2", depth=1),
}


def snapshot_for(frame: int) -> FrameSnapshot:
    info = FRAME_INFO[frame]
    return FrameSnapshot(
        step=12 + frame,
        pc=info["pc"],
        opcode=0x55,
        mnemonic=info["mnemonic"],
        depth=info["depth"],
        gas_remaining=123456 - frame * 111,
        gas_used=2345 + frame,
        gas_limit=1_000_000,
        gas_refund=0,
        address=bytes.fromhex("00" * 19 + "01"),
        code_address=bytes.fromhex("00" * 19 + "01"),
        sender=bytes.fromhex("00" * 19 + "02"),
        origin=bytes.fromhex("00" * 19 + "02"),
        value=2 * 10**18,
        calldata=b"\x6e\x55\x3f\x65",
        is_static=frame == 2,
        stack=stack_for(frame),
        memory_size=0x200,
        memory=bytes(range(0xA0)),
        contract_name="Bank",
        source_key="Bank.sol",
        file_id=0,
        line=info["line"],
        col=8,
        end_line=info["line"],
        jump="-",
        function=function_deposit(),
        backtrace=backtrace_for(frame),
        locals=locals_for(frame),
        stop_reason=info["stop_reason"],
        hit_breakpoints=(),
        static_gas=42,
        annotation=info["annotation"],
    )


def disassembly_for(frame: int) -> list[dict]:
    pc = FRAME_INFO[frame]["pc"]
    names = [
        ("PUSH1 0x80", False),
        ("PUSH1 0x40", False),
        ("MSTORE", False),
        ("CALLVALUE", False),
        ("DUP1", False),
        ("ISZERO", False),
        ("PUSH1 0x0e", False),
        ("JUMPI", False),
        ("PUSH0", False),
        ("DUP1", False),
        ("REVERT", False),
        ("JUMPDEST", True),
        ("POP", False),
        ("PUSH1 0x04", False),
        ("CALLDATASIZE", False),
        ("LT", False),
        ("PUSH1 0x3f", False),
        ("JUMPI", False),
        ("PUSH0", False),
        ("CALLDATALOAD", False),
        ("PUSH1 0xe0", False),
        ("SHR", False),
        ("DUP1", False),
        ("PUSH4 0x6e553f65", False),
        ("EQ", False),
        ("PUSH1 0x49", False),
        ("JUMPI", False),
        ("PUSH0", False),
        ("DUP1", False),
        ("REVERT", False),
        ("JUMPDEST", True),
        ("PUSH1 0x00", False),
    ]
    rows = []
    for index, (text, jumpdest) in enumerate(names):
        row_pc = 0x38 + index
        rows.append(
            {
                "pc": row_pc,
                "text": text,
                "current": row_pc == pc,
                "jumpdest": jumpdest,
                "line": 0,
            }
        )
    if not any(row["current"] for row in rows):
        rows[3]["pc"] = pc
        rows[3]["current"] = True
    return rows


class FakeVar:
    def __init__(self, slot: int, offset: int, name: str, type_label: str) -> None:
        self.slot = slot
        self.offset = offset
        self.name = name
        self.type_label = type_label


class FakeValue:
    def __init__(self, display: str) -> None:
        self.display = display


STORAGE_VARS = [
    (FakeVar(0, 0, "owner", "address"), FakeValue("0x000000000000000000000000000000000000a11ce")),
    (FakeVar(0, 12, "feeBps", "uint96"), FakeValue("25")),
    (FakeVar(2, 0, "balances", "mapping(address => uint256)"), FakeValue("<mapping: query a key>")),
    (FakeVar(5, 0, "name", "string"), FakeValue("token name")),
    (FakeVar(4294967296, 0, "farAway", "uint256"), FakeValue("0")),
]


class FakeDecoder:
    def read_all(self, reader) -> list[tuple[FakeVar, FakeValue]]:
        return STORAGE_VARS


class FakeBreakpoints:
    def __init__(self) -> None:
        self.breakpoints: dict[int, SimpleNamespace] = {}


class FakeProject:
    def __init__(self) -> None:
        self.sources = {"Bank.sol": SimpleNamespace(text=BANK_SOL)}

    def artifact(self, name: str) -> None:
        return None


class FakeSession:
    def __init__(self) -> None:
        self.project = FakeProject()
        self.last_snapshot: FrameSnapshot | None = None
        self.finished = False
        self.breakpoints = FakeBreakpoints()
        self.gas_by_line = {(0, 46): 1234, (0, 47): 88, (0, 48): 15}
        self.detached = False

    def inspect(self, kind: str, *args: Any) -> list[dict]:
        assert kind == "disassembly", kind
        assert self.last_snapshot is not None
        frame = FRAME_INDEX[id(self.last_snapshot)]
        return disassembly_for(frame)

    def detach(self, timeout: float | None = None) -> None:
        self.detached = True


FRAME_INDEX: dict[int, int] = {}


_FRAMES: dict[int, FrameSnapshot] = {}


def frame_snapshot(frame: int) -> FrameSnapshot:
    """One cached snapshot per scripted stop, so identity stays stable."""
    if frame not in _FRAMES:
        _FRAMES[frame] = snapshot_for(frame)
    return _FRAMES[frame]


class FakeCommands:
    """Scripted `CommandProcessor`: results, breakpoints and frame transitions."""

    def __init__(self, session: FakeSession) -> None:
        self.session = session
        self.selected_row = 0
        self.displays: list[tuple[int, str]] = [(1, "totalDeposits")]
        self.calls: list[str] = []
        self._breakpoint_number = 0

    def describe_stop(self, snapshot: FrameSnapshot) -> list[str]:
        frame = FRAME_INDEX[id(snapshot)]
        info = FRAME_INFO[frame]
        return [
            f"stopped at Bank.sol:{info['line']}",
            f"  pc 0x{info['pc']:x}  {info['mnemonic']}",
        ]

    def decoder(self, contract_name: str | None) -> FakeDecoder:
        return FakeDecoder()

    def evaluate(self, expr: str) -> SimpleNamespace:
        return SimpleNamespace(display="5" if expr == "totalDeposits" else "<error>")

    def _set_frame(self, frame: int) -> list[str]:
        self.session.last_snapshot = frame_snapshot(frame)
        self.selected_row = 1 if frame == 2 else 0
        return self.describe_stop(self.session.last_snapshot)

    def _add_breakpoint(self, line: int) -> int:
        self._breakpoint_number += 1
        number = self._breakpoint_number
        self.session.breakpoints.breakpoints[number] = SimpleNamespace(
            number=number, file_id=0, line=line
        )
        return number

    def execute(self, line: str) -> CommandResult:
        line = line.strip()
        self.calls.append(line)
        result = CommandResult()
        if line in ("continue", "c"):
            result.lines.extend(self._set_frame(6))
        elif line == "step" or line == "s":
            result.lines.extend(self._set_frame(1))
        elif line == "next" or line == "n":
            result.lines.extend(self._set_frame(2))
        elif line == "finish":
            result.lines.extend(self._set_frame(3))
        elif line == "stepi":
            result.lines.extend(self._set_frame(4))
        elif line == "nexti":
            result.lines.extend(self._set_frame(5))
        elif line == "tbreak deposit":
            number = self._add_breakpoint(46)
            result.lines.append(f"Temporary breakpoint {number} at Bank.deposit")
        elif line.startswith("break Bank.sol:"):
            line_number = int(line.split(":")[1])
            number = self._add_breakpoint(line_number)
            result.lines.append(f"Breakpoint {number} at Bank.sol:{line_number}")
        elif line.startswith("delete "):
            number = int(line.split()[1])
            self.session.breakpoints.breakpoints.pop(number, None)
            result.lines.append(f"Deleted breakpoint {number}")
        elif line == "help":
            result.lines.extend(
                [
                    "[bold]Chasm keys[/bold]",
                    "  [cyan]f5[/cyan]  continue   [cyan]f7[/cyan]  step",
                    "  [cyan]f8[/cyan]  next       [cyan]f6[/cyan]  finish",
                    "  [cyan]f9[/cyan]  breakpoint [cyan]f2[/cyan]  low level",
                    "  [dim]Ctrl+Q quits; Esc returns to the prompt.[/dim]",
                ]
            )
        elif line == "p totalDeposits":
            result.lines.append("$1 = 5")
        elif line == "info storage":
            result.lines.extend(
                [
                    "[dim]0[/dim] owner = 0x000000000000000000000000000000000000a11ce",
                    "[dim]0[/dim] feeBps = 25",
                ]
            )
        elif line == "p balances[who]":
            result.lines.append("2000000000000000000")
        else:
            result.error = f"Undefined command: {line!r}. Try 'help'."
        return result


# ==================================================================
# driving the app
# ==================================================================


async def settle(app, pilot) -> None:
    """Wait for the VM worker and any pane gather to finish and the screen to repaint."""
    for _ in range(200):
        await pilot.pause()
        await app.workers.wait_for_complete()
        await pilot.pause()
        if not app.busy and not app._pending_startup:
            break
    await app.workers.wait_for_complete()
    await pilot.pause()


def wheel(app: Any, x: int, y: int, down: bool, count: int) -> None:
    from textual import events
    from textual.geometry import Offset

    widget_at, _ = app.get_widget_at(x, y)
    app.mouse_position = Offset(x, y)
    for _ in range(count):
        event = (events.MouseScrollDown if down else events.MouseScrollUp)(
            widget=widget_at,
            x=x,
            y=y,
            delta_x=0,
            delta_y=1,
            button=0,
            shift=False,
            meta=False,
            ctrl=False,
            screen_x=x,
            screen_y=y,
        )
        app.screen._forward_event(event)


def panes_state(app) -> dict:
    from chasm_debugger.tui.pane import Pane

    out = {}
    for pane in app.query(Pane):
        pane_id = pane.id
        if pane_id is None:
            continue
        out[pane_id] = {
            "scroll": [round(pane.scroll_offset.x, 3), round(pane.scroll_offset.y, 3)],
            "virtual": [pane.virtual_size.width, pane.virtual_size.height],
            "size": [pane.size.width, pane.size.height],
            "region": [pane.region.x, pane.region.y, pane.region.width, pane.region.height],
            "at_anchor": pane.at_anchor,
            "title": pane.border_title or "",
            "subtitle": pane.border_subtitle or "",
            "follows_pc": pane.FOLLOWS_PC,
            "user_scrolled": pane._user_scrolled,
        }
    return out


def unsupported_regions(app) -> list[list[int]]:
    """Regions of the active screen the Rust port deliberately does not paint yet."""
    if app.screen.__class__.__name__ == "Screen":
        return []
    x1 = y1 = 10**9
    x2 = y2 = -1
    for widget in app.screen.walk_children():
        region = widget.region
        if region.width and region.height:
            x1 = min(x1, region.x)
            y1 = min(y1, region.y)
            x2 = max(x2, region.right)
            y2 = max(y2, region.bottom)
    if x2 < 0:
        return []
    return [[x1, y1, x2 - x1, y2 - y1]]


def state(app) -> dict:
    base = app.screen_stack[0]
    prompt = base.query_one("#prompt")
    log = base.query_one("#log")
    focused = app.focused
    palette = {
        "open": app.screen.__class__.__name__ != "Screen",
        "screen": app.screen.__class__.__name__,
        "query": "",
    }
    if palette["open"]:
        for widget in app.screen.walk_children():
            if widget.__class__.__name__ == "CommandInput":
                palette["query"] = widget.value
                break
    return {
        "screen": app.screen.__class__.__name__,
        "unsupported_regions": unsupported_regions(app),
        "palette": palette,
        "focused": (
            focused.id
            if focused is not None and focused.id is not None
            else (focused.__class__.__name__ if focused is not None else None)
        ),
        "cursor": [app.cursor_position.x, app.cursor_position.y],
        "show_lowlevel": app.show_lowlevel,
        "busy": app.busy,
        "pending_startup": list(app._pending_startup),
        "prompt": {
            "value": prompt.value,
            "cursor": prompt.cursor_position,
            "screen_cursor": [prompt.cursor_screen_offset.x, prompt.cursor_screen_offset.y],
            "focused": prompt.has_focus,
        },
        "history": list(app._input_history),
        "history_pos": app._history_pos,
        "last_command": app._last_command,
        "log": {
            "scroll": [round(log.scroll_offset.x, 3), round(log.scroll_offset.y, 3)],
            "max_scroll_y": round(log.max_scroll_y, 3),
            "lines": len(log._lines),
        },
        "panes": panes_state(base),
        "selection": app.screen.get_selected_text(),
    }


async def capture(app) -> dict:
    return {"screen": record_screen(app), "state": state(app)}


async def build_and_run_case(
    name: str,
    width: int,
    height: int,
    startup_commands: list[str] | None,
    actions: list[dict],
) -> dict:
    session = FakeSession()
    session.last_snapshot = frame_snapshot(0)
    FRAME_INDEX.clear()
    FRAME_INDEX.clear()
    for frame in FRAME_INFO:
        FRAME_INDEX[id(frame_snapshot(frame))] = frame
    commands = FakeCommands(session)

    from chasm_debugger.session import Paused

    app = ChasmApp(
        session,
        evaluator=None,
        first_event=Paused(session.last_snapshot),
        startup_commands=startup_commands or [],
    )
    app.commands = commands

    steps: list[dict] = []
    command_log: list[dict] = []

    original_execute = commands.execute

    def recording_execute(line: str) -> CommandResult:
        before = session.last_snapshot
        result = original_execute(line)
        command_log.append(
            {
                "line": line,
                "frame_before": frame_json(before),
                "frame_after": frame_json(session.last_snapshot),
                "finished": session.finished,
                "selected": commands.selected_row,
                "displays": [list(row) for row in commands.displays],
                "result": {
                    "lines": list(result.lines),
                    "notice": result.notice,
                    "error": result.error,
                    "quit": result.quit,
                },
            }
        )
        return result

    commands.execute = recording_execute  # type: ignore[method-assign]

    # The mount inputs are the *first* stop, not whatever the startup commands have
    # stepped to by the time the event loop is idle.
    initial_payload = {
        "frame": frame_json(session.last_snapshot),
        "describe_stop": commands.describe_stop(session.last_snapshot),
        "source_text": BANK_SOL,
        "breakpoints": breakpoints_json(session),
        "gas_by_line": {f"{key[0]}:{key[1]}": value for key, value in session.gas_by_line.items()},
        "gathered": gathered_json(app, commands),
    }

    async with app.run_test(size=(width, height), notifications=False) as pilot:
        prompt = app.query_one("#prompt")
        prompt.cursor_blink = False
        await settle(app, pilot)
        for action in actions:
            kind = action["kind"]
            label = action.get("label", "")
            if kind == "keys":
                await pilot.press(*action["keys"])
            elif kind == "text":
                await pilot.press(*action["text"])
            elif kind == "resize":
                await pilot.resize_terminal(action["width"], action["height"])
            elif kind == "wheel":
                wheel(app, action["x"], action["y"], action.get("down", True), action.get("count", 1))
            elif kind == "click":
                await pilot.click(None, (action["x"], action["y"]))
            elif kind == "drag":
                await pilot.mouse_down(None, (action["x1"], action["y1"]))
                await pilot.mouse_up(None, (action["x2"], action["y2"]))
            elif kind == "settle":
                pass
            else:
                raise SystemExit(f"unknown action kind {kind!r}")
            await settle(app, pilot)
            for record in command_log:
                if "gathered" not in record:
                    record["breakpoints"] = breakpoints_json(session)
                    record["gathered"] = gathered_json(app, commands)
                    record["source_text"] = BANK_SOL
            steps.append(
                {
                    "action": action,
                    "label": label,
                    "width": app.screen.size.width,
                    "height": app.screen.size.height,
                    **await capture(app),
                }
            )
        final_payload = {
            "frame": frame_json(session.last_snapshot),
            "source_text": BANK_SOL,
            "breakpoints": breakpoints_json(session),
            "gas_by_line": {f"{key[0]}:{key[1]}": value for key, value in session.gas_by_line.items()},
            "gathered": gathered_json(app, commands),
        }
    return {
        "name": name,
        "width": width,
        "height": height,
        "startup_commands": startup_commands or [],
        "initial": initial_payload,
        "commands": command_log,
        "steps": steps,
        "final": final_payload,
    }


# ==================================================================
# JSON shapes
# ==================================================================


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
        "file_id": snapshot.file_id,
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


def breakpoints_json(session: FakeSession) -> list[dict]:
    return [
        {"number": bp.number, "file_id": bp.file_id, "line": bp.line}
        for bp in session.breakpoints.breakpoints.values()
    ]


def gathered_json(app, commands: FakeCommands) -> dict:
    """Run the app's own `_gather` pieces and record what the panes are handed."""
    from chasm_debugger.tui.layout import storage_rows

    snap = app.session.last_snapshot
    payload: dict[str, Any] = {"disassembly": [], "storage": [], "state_vars": [], "args": [], "locals": [], "displays": []}
    if snap is None:
        return payload
    try:
        payload["disassembly"] = app.session.inspect("disassembly", 40, 160)
    except Exception:
        payload["disassembly"] = []
    try:
        decoder = commands.decoder(snap.contract_name)
        reader = lambda slot: app.session.inspect("read_storage", slot)  # noqa: E731
        payload["storage"] = [list(row) for row in storage_rows(decoder, reader)]
    except Exception:
        payload["storage"] = []
    payload["state_vars"] = [
        [name, type_name, value]
        for _slot, _offset, name, type_name, value in payload["storage"]
    ]
    payload["args"] = [
        [name or "_", type_name, shown]
        for type_name, name, shown in app._decode_args(snap)
    ]
    payload["locals"] = [
        [v.name, v.type_label, v.display if v.available else "<unavailable>"]
        for v in snap.locals
        if v.kind != "param"
    ]
    if snap.locals:
        params = [
            [v.name, v.type_label, v.display if v.available else "<unavailable>"]
            for v in snap.locals
            if v.kind == "param"
        ]
        if params:
            payload["args"] = params
    payload["displays"] = [list(row) for row in app._eval_displays()]
    payload["selected"] = commands.selected_row
    return payload


# ==================================================================
# scripts
# ==================================================================

MAIN_ACTIONS: list[dict] = [
    {"kind": "settle", "label": "first stop"},
    {"kind": "keys", "keys": ["f2"], "label": "hide low level"},
    {"kind": "keys", "keys": ["f2"], "label": "show low level"},
    {"kind": "keys", "keys": ["f7"], "label": "step"},
    {"kind": "keys", "keys": ["f8"], "label": "next"},
    {"kind": "keys", "keys": ["f9"], "label": "breakpoint on"},
    {"kind": "keys", "keys": ["f9"], "label": "breakpoint off"},
    {"kind": "keys", "keys": ["f6"], "label": "finish"},
    {"kind": "keys", "keys": ["f10"], "label": "stepi"},
    {"kind": "keys", "keys": ["f11"], "label": "nexti"},
    {"kind": "keys", "keys": ["f5"], "label": "continue"},
    {"kind": "keys", "keys": ["f1"], "label": "help"},
    {"kind": "keys", "keys": ["a", "b", "c"], "label": "type scratch"},
    {"kind": "keys", "keys": ["left", "left"], "label": "cursor left twice"},
    {"kind": "keys", "keys": ["backspace"], "label": "backspace"},
    {"kind": "keys", "keys": ["end"], "label": "end of line"},
    {"kind": "keys", "keys": ["ctrl+u"], "label": "clear line left"},
    {"kind": "keys", "keys": ["p", " ", "b", "a", "l", "a", "n", "c", "e", "s", "[", "w", "h", "o", "]"], "label": "type command"},
    {"kind": "keys", "keys": ["enter"], "label": "run typed command"},
    {"kind": "keys", "keys": ["enter"], "label": "blank enter repeats"},
    {"kind": "keys", "keys": ["up"], "label": "history previous"},
    {"kind": "keys", "keys": ["up"], "label": "history previous again"},
    {"kind": "keys", "keys": ["down"], "label": "history next"},
    {"kind": "keys", "keys": ["down"], "label": "history next to empty"},
    {"kind": "keys", "keys": ["ctrl+l"], "label": "clear log"},
    {"kind": "keys", "keys": ["f1"], "label": "help after clear"},
    {"kind": "keys", "keys": ["ctrl+l"], "label": "clear log again"},
    {"kind": "keys", "keys": ["escape"], "label": "escape focuses prompt"},
    {"kind": "keys", "keys": ["ctrl+q"], "label": "quit"},
]

WHEEL_ACTIONS: list[dict] = [
    {"kind": "settle", "label": "first stop"},
    {"kind": "wheel", "x": 6, "y": 8, "down": True, "count": 10, "label": "wheel source away from pc"},
    {"kind": "keys", "keys": ["f7"], "label": "step re-centres source"},
    {"kind": "wheel", "x": 70, "y": 20, "down": True, "count": 3, "label": "wheel memory down"},
    {"kind": "keys", "keys": ["f8"], "label": "next keeps scrolled pane"},
    {"kind": "wheel", "x": 70, "y": 20, "down": False, "count": 4, "label": "wheel memory back to top"},
    {"kind": "click", "x": 6, "y": 8, "label": "click pane"},
    {"kind": "drag", "x1": 3, "y1": 2, "x2": 20, "y2": 4, "label": "select source text"},
    {"kind": "keys", "keys": ["ctrl+c"], "label": "copy keeps app open"},
    {"kind": "keys", "keys": ["escape"], "label": "focus prompt"},
    {"kind": "drag", "x1": 3, "y1": 2, "x2": 8, "y2": 2, "label": "select one line"},
    {"kind": "keys", "keys": ["ctrl+c"], "label": "copy stays"},
    {"kind": "keys", "keys": ["ctrl+c"], "label": "copy again stays"},
]

RESIZE_ACTIONS: list[dict] = [
    {"kind": "settle", "label": "first stop"},
    {"kind": "keys", "keys": ["f7"], "label": "step"},
    {"kind": "resize", "width": 100, "height": 30, "label": "shrink"},
    {"kind": "keys", "keys": ["f8"], "label": "next small"},
    {"kind": "resize", "width": 230, "height": 46, "label": "grow wide"},
    {"kind": "keys", "keys": ["f7"], "label": "step wide"},
    {"kind": "resize", "width": 60, "height": 16, "label": "minimum size"},
    {"kind": "resize", "width": 150, "height": 46, "label": "back to standard"},
]

STARTUP_ACTIONS: list[dict] = [
    {"kind": "settle", "label": "after startup queue"},
]


def main() -> None:
    cases = [
        asyncio.run(build_and_run_case("main_150x46", 150, 46, [], MAIN_ACTIONS)),
        asyncio.run(build_and_run_case("main_230x46", 230, 46, [], MAIN_ACTIONS)),
        asyncio.run(build_and_run_case("mouse_150x46", 150, 46, [], WHEEL_ACTIONS)),
        asyncio.run(build_and_run_case("resize", 150, 46, [], RESIZE_ACTIONS)),
        asyncio.run(
            build_and_run_case(
                "startup_150x46",
                150,
                46,
                ["tbreak deposit", "continue", "step"],
                STARTUP_ACTIONS,
            )
        ),
        asyncio.run(
            build_and_run_case(
                "palette_150x46",
                150,
                46,
                [],
                [
                    {"kind": "settle", "label": "first stop"},
                    {"kind": "keys", "keys": ["super+p"], "label": "open palette"},
                    {"kind": "keys", "keys": ["escape"], "label": "close palette"},
                ],
            )
        ),
    ]
    document = {
        "version": 1,
        "textual": __import__("textual").__version__,
        "theme": "ansi-dark",
        "cursor_blink": False,
        "cursor_comparison": "prompt.cursor_screen_offset",
        "notes": [
            "screens are captured after the VM worker and pane gather drain",
            "palette steps list their overlay in state.unsupported_regions",
        ],
        "cases": cases,
    }
    REFERENCE.parent.mkdir(parents=True, exist_ok=True)
    REFERENCE.write_text(
        json.dumps(document, indent=1, sort_keys=False) + "\n", encoding="utf-8"
    )
    print(f"wrote {REFERENCE} ({REFERENCE.stat().st_size} bytes)")


if __name__ == "__main__":
    sys.exit(main())
