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
* The command palette (`super+p`) is Textual's own modal screen with the default
  `SystemCommandsProvider`; its overlay, list, fuzzy highlights and Enter-to-run are
  recorded like every other cell. The palette Input's blink is pinned off too.

Time is pinned as well. Notifications are enabled, so `CommandResult.notice` and the
clipboard path raise real Textual Toasts, but `Notification.raised_at`/`time_left` read
a fake clock (`CLOCK`) and a Toast's expiry timer is replaced by a deadline on that
clock. An `advance` action moves the clock and fires `Toast._expire` (Textual's own
removal path) for every toast whose deadline has passed, in mount order. The clipboard
tool is a scripted fake (`FakeClipboard`), so a copy never touches the real clipboard.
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
from chasm_debugger import clipboard as chasm_clipboard
import textual.app as textual_app
import textual.notifications as textual_notifications
from textual.notifications import Notification
from rich.align import Align
from rich.text import Text
from textual.command import CommandList, CommandPalette
from textual.widgets._toast import Toast
from textual.widgets.option_list import Option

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
# deterministic time and clipboard
# ==================================================================


class FakeClock:
    """The only clock notifications see; it moves only on an `advance` action."""

    def __init__(self) -> None:
        self.now = 1_000_000.0

    def __call__(self) -> float:
        return self.now


CLOCK = FakeClock()


def _clocked_notification(*args: Any, **kwargs: Any) -> Notification:
    kwargs.setdefault("raised_at", CLOCK.now)
    return Notification(*args, **kwargs)


textual_app.Notification = _clocked_notification  # type: ignore[assignment]
textual_notifications.time = CLOCK  # type: ignore[assignment]


def _toast_on_mount(self: Toast, _event: Any) -> None:
    # Replaces `self.set_timer(self._timeout, self._expire)` with a fake-clock deadline.
    self._deadline = CLOCK.now + self._timeout


Toast._on_mount = _toast_on_mount  # type: ignore[method-assign]


def _no_matches_countdown(self: CommandPalette, search_value: str) -> None:
    # `_start_no_matches_countdown` arms a 0.5 s wall-clock timer; arm it on CLOCK.
    self._stop_no_matches_countdown()
    self._fake_no_matches = (CLOCK.now + self._NO_MATCHES_COUNTDOWN, search_value)


def _stop_no_matches(self: CommandPalette) -> None:
    self._fake_no_matches = None


def _fire_no_matches(palette: CommandPalette) -> None:
    """The body of `_start_no_matches_countdown._show_no_matches`, verbatim."""
    _deadline, search_value = palette._fake_no_matches
    palette._fake_no_matches = None
    if search_value:
        command_list = palette.query_one(CommandList)
        command_list.add_option(
            Option(
                Align.center(Text("No matches found", style="not bold")),
                disabled=True,
                id=palette._NO_MATCHES,
            )
        )
        palette._list_visible = True
    else:
        palette._list_visible = False


CommandPalette._start_no_matches_countdown = _no_matches_countdown  # type: ignore[method-assign]
CommandPalette._stop_no_matches_countdown = _stop_no_matches  # type: ignore[method-assign]
# The busy indicator is a 0.5 s wall-clock timer that the fake providers always beat;
# it never fires in a recording, so it is not armed at all.
CommandPalette._start_busy_countdown = lambda self: None  # type: ignore[method-assign]


# Selection auto-scroll runs on a 60 FPS interval; the gate drives its ticks by hand.
AUTO_SCROLL_TIMERS: list[Any] = []


class ManualTimer:
    def __init__(self, callback: Any) -> None:
        self.callback = callback
        self.stopped = False

    def stop(self) -> None:
        self.stopped = True


def _install_manual_auto_scroll() -> None:
    from textual.screen import Screen

    original = Screen.set_interval

    def set_interval(self, interval, callback, *args, **kwargs):  # noqa: ANN001
        if getattr(getattr(callback, "func", None), "__name__", "") == "_auto_scroll_y":
            timer = ManualTimer(callback)
            AUTO_SCROLL_TIMERS.append(timer)
            return timer
        return original(self, interval, callback, *args, **kwargs)

    Screen.set_interval = set_interval  # type: ignore[method-assign]


_install_manual_auto_scroll()

# `Pilot.hover` posts every move with a zero delta; a real terminal reports the change
# since the previous move, which is what decides whether a drag may auto-scroll.
_LAST_POINTER: dict[str, Any] = {"y": None, "enabled": False}


def _install_pointer_delta() -> None:
    import textual.pilot as textual_pilot

    original = textual_pilot._get_mouse_message_arguments

    def with_delta(target, offset=(0, 0), **kwargs):  # noqa: ANN001
        arguments = original(target, offset, **kwargs)
        if _LAST_POINTER["enabled"]:
            previous = _LAST_POINTER["y"]
            arguments["delta_y"] = 0 if previous is None else arguments["screen_y"] - previous
            _LAST_POINTER["y"] = arguments["screen_y"]
        return arguments

    textual_pilot._get_mouse_message_arguments = with_delta


_install_pointer_delta()


def advance_clock(app: Any, seconds: float) -> None:
    CLOCK.now += seconds
    screen = app.screen
    if isinstance(screen, CommandPalette):
        pending = getattr(screen, "_fake_no_matches", None)
        if pending is not None and CLOCK.now >= pending[0]:
            _fire_no_matches(screen)
    for toast in list(screen.query(Toast)):
        if CLOCK.now >= getattr(toast, "_deadline", float("inf")):
            toast._expire()


class FakeClipboard:
    """`chasm_debugger.clipboard.copy` with a scripted tool and failure."""

    def __init__(self) -> None:
        self.tool = "pbcopy"
        self.fail: str | None = None

    def copy(self, text: str) -> str:
        if self.fail is not None:
            raise chasm_clipboard.ClipboardError(self.fail)
        return self.tool


CLIPBOARD = FakeClipboard()
chasm_clipboard.copy = CLIPBOARD.copy  # type: ignore[assignment]


# Screenshots: a fixed timestamp and a scratch directory, so the SVG path and the toast
# naming it are reproducible. The native gate supplies the same values to App.
import textual.app as _textual_app  # noqa: E402

SCREENSHOT_DIR = ROOT / "target" / "tui-screenshots"
SCREENSHOT_TIME = "2026-01-02T03:04:05.678901"


def _fixed_filename(prefix: str, suffix: str, datetime_format: str | None = None) -> str:
    stem = f"{prefix} {SCREENSHOT_TIME}"
    for reserved in ' <>:"/\\|?*.':
        stem = stem.replace(reserved, "_")
    return stem + suffix


_textual_app.generate_datetime_filename = _fixed_filename
_textual_app.user_downloads_path = lambda: SCREENSHOT_DIR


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
        elif line == "p label":
            # Wide (CJK, emoji) and zero-width (combining) cells in the log.
            result.lines.append("$2 = \"名前 🙂 cafe\u0301 ok\"")
            result.notice = "label 名前🙂 copied"
        elif line == "p glyphs":
            # Sequences Rich measures per grapheme: ZWJ, flags, keycaps, VS16/VS15, skin
            # tones, stacked marks, Hangul jamo and a tag sequence.
            result.lines.extend(
                [
                    "family 👨‍👩‍👧 end",
                    "flag 🇯🇵 keycap 1️⃣ heart ❤️ text ❤︎ end",
                    "tone 👍🏽 marks á̂̃ jamo 각 end",
                    "[red]styled e[/red]́[blue] split mark[/blue] 🙂[green]‍[/green]🙂 end",
                    "wide 名前 full ＡＢ tag 🏴󠁧󠁢󠁥󠁮󠁧󠁿 end",
                    "edge " + "🙂" * 40,
                ]
            )
            result.notice = "glyphs 👨‍👩‍👧 🇯🇵 1️⃣"
        elif line == "p balances[who]":
            result.lines.append("2000000000000000000")
        elif line == "copy p owner":
            result.notice = "copied 43 characters to the clipboard (pbcopy)"
        elif line == "copy info storage":
            result.notice = (
                "copied 2 lines to the clipboard (pbcopy); this notice is long enough"
                " that the toast wraps it onto a [bold]second[/bold] line"
            )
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
    # KeyPanel recomposes asynchronously after focus changes, outside the VM workers.
    # Do not capture its transient empty body while its BindingsTable is being mounted.
    panels = [panel for screen in app.screen_stack for panel in screen.query("KeyPanel")]
    if panels:
        previous = None
        stable = 0
        for _ in range(1000):
            await pilot.pause()
            # A panel under a modal screen keeps a zero-sized table until it is uncovered.
            ready = all(
                len(tables := list(panel.query("BindingsTable"))) == 1 and tables[0].region.width > 0
                for panel in panels if panel.is_attached and panel.region and panel.screen is app.screen
            )
            current = record_screen(app)
            stable = stable + 1 if ready and current == previous else 0
            if stable >= 2:
                break
            previous = current
        else:
            raise AssertionError("KeyPanel did not finish recomposing")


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


def palette_state(app) -> dict:
    out: dict[str, Any] = {
        "open": app.screen.__class__.__name__ != "Screen",
        "screen": app.screen.__class__.__name__,
        "query": "",
        "cursor": 0,
        "list_visible": False,
        "highlighted": None,
        "options": [],
    }
    if not out["open"]:
        return out
    from textual.command import CommandInput, CommandList

    command_input = app.screen.query_one(CommandInput)
    command_list = app.screen.query_one(CommandList)
    out["query"] = command_input.value
    out["cursor"] = command_input.cursor_position
    out["list_visible"] = bool(app.screen._list_visible)
    out["highlighted"] = command_list.highlighted
    out["options"] = [
        (
            {"text": option.hit.text, "score": round(option.hit.score, 6)}
            if hasattr(option, "hit")
            else {"text": None, "id": option.id, "disabled": option.disabled}
        )
        for option in command_list.options
    ]
    return out


def toasts_state(app) -> list[dict]:
    out = []
    for toast in app.screen.query(Toast):
        notification = toast._notification
        out.append(
            {
                "message": notification.message,
                "title": notification.title,
                "severity": notification.severity,
                "timeout": notification.timeout,
                "region": list(toast.region),
            }
        )
    return out


def state(app) -> dict:
    base = app.screen_stack[0]
    prompt = base.query_one("#prompt")
    log = base.query_one("#log")
    focused = app.focused
    return {
        "screen": app.screen.__class__.__name__,
        "palette": palette_state(app),
        "toasts": toasts_state(app),
        "clock": CLOCK.now,
        "exit_requested": app._exit,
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
            "selection": list(prompt.selection),
            "scroll_x": round(prompt.scroll_offset.x, 3),
        },
        "local_clipboard": app.clipboard,
        "screenshots": [
            {"name": path.name, "svg": path.read_text(encoding="utf-8")}
            for path in sorted(SCREENSHOT_DIR.glob("*.svg"))
        ],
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


async def pin_palette_blink(app, pilot) -> None:
    """The palette's CommandInput blinks on a wall-clock timer; pin it on like the prompt's."""
    from textual.command import CommandInput

    if app.screen.__class__.__name__ == "Screen":
        return
    for command_input in app.screen.query(CommandInput):
        if command_input.cursor_blink:
            command_input.cursor_blink = False
            await pilot.pause()


async def capture(app) -> dict:
    return {"screen": record_screen(app), "state": state(app)}


async def build_and_run_case(
    name: str,
    width: int,
    height: int,
    startup_commands: list[str] | None,
    actions: list[dict],
) -> dict:
    import shutil

    shutil.rmtree(SCREENSHOT_DIR, ignore_errors=True)
    SCREENSHOT_DIR.mkdir(parents=True)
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

    CLOCK.now = 1_000_000.0
    # Only the auto-scroll case reports pointer deltas; the others keep Pilot's zero.
    _LAST_POINTER["enabled"] = any(action["kind"] == "auto_scroll_tick" for action in actions)
    _LAST_POINTER["y"] = None
    AUTO_SCROLL_TIMERS.clear()
    CLIPBOARD.fail = None
    CLIPBOARD.tool = "pbcopy"
    _textual_app.user_downloads_path = lambda: SCREENSHOT_DIR
    async with app.run_test(size=(width, height), notifications=True) as pilot:
        prompt = app.query_one("#prompt")
        prompt.cursor_blink = False
        await settle(app, pilot)
        for action in actions:
            kind = action["kind"]
            label = action.get("label", "")
            if kind == "keys":
                for key in action["keys"]:
                    await pilot.press(key)
                    await pin_palette_blink(app, pilot)
            elif kind == "screenshot":
                before = sum(toast.title == "Screenshot" for toast in app._notifications)
                destination = SCREENSHOT_DIR / "missing" if action.get("fail") else SCREENSHOT_DIR
                _textual_app.user_downloads_path = lambda: destination
                for key in action["keys"]:
                    await pilot.press(key)
                # Await delivery's notification, not a fixed delay after the 0.1 s timer.
                for _ in range(3000):
                    if sum(toast.title == "Screenshot" for toast in app._notifications) > before:
                        break
                    await pilot.pause(0.01)
                else:
                    raise AssertionError("screenshot delivery did not complete")
                _textual_app.user_downloads_path = lambda: SCREENSHOT_DIR
            elif kind == "text":
                await pilot.press(*action["text"])
            elif kind == "resize":
                await pilot.resize_terminal(action["width"], action["height"])
            elif kind == "wheel":
                wheel(app, action["x"], action["y"], action.get("down", True), action.get("count", 1))
            elif kind == "click":
                await pilot.click(None, (action["x"], action["y"]))
            elif kind in ("scrollbar_down", "scrollbar_move", "scrollbar_up"):
                method = {"scrollbar_down": pilot.mouse_down, "scrollbar_move": pilot.hover, "scrollbar_up": pilot.mouse_up}[kind]
                await method(None, (action["x"], action["y"]))
                await pilot.wait_for_scheduled_animations()
            elif kind == "mouse_down":
                await pilot.mouse_down(None, (action["x"], action["y"]))
            elif kind == "mouse_move":
                previous = _LAST_POINTER["y"]
                await pilot.hover(None, (action["x"], action["y"]))
                if _LAST_POINTER["enabled"]:
                    # Recorded so the native gate replays the same terminal delta.
                    action["delta_y"] = 0 if previous is None else action["y"] - previous
            elif kind == "auto_scroll_tick":
                for _ in range(action.get("count", 1)):
                    for timer in AUTO_SCROLL_TIMERS:
                        if not timer.stopped:
                            timer.callback()
                    await pilot.pause()
            elif kind == "mouse_up":
                await pilot.mouse_up(None, (action["x"], action["y"]))
            elif kind == "drag":
                await pilot.mouse_down(None, (action["x1"], action["y1"]))
                await pilot.mouse_up(None, (action["x2"], action["y2"]))
            elif kind == "paste":
                from textual import events

                app.screen.focused.post_message(events.Paste(action["text"]))
            elif kind == "settle":
                pass
            elif kind == "advance":
                advance_clock(app, action["seconds"])
            elif kind == "clipboard":
                CLIPBOARD.fail = action.get("fail")
                CLIPBOARD.tool = action.get("tool", "pbcopy")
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

PALETTE_ACTIONS: list[dict] = [
    {"kind": "settle", "label": "first stop"},
    {"kind": "keys", "keys": ["super+p"], "label": "open palette"},
    {"kind": "keys", "keys": ["down"], "label": "palette down"},
    {"kind": "keys", "keys": ["down"], "label": "palette down again"},
    {"kind": "keys", "keys": ["up"], "label": "palette up"},
    {"kind": "keys", "keys": ["e"], "label": "query e"},
    {"kind": "keys", "keys": ["e"], "label": "query ee"},
    {"kind": "keys", "keys": ["down"], "label": "ee down"},
    {"kind": "keys", "keys": ["backspace"], "label": "back to e"},
    {"kind": "keys", "keys": ["left"], "label": "palette cursor left"},
    {"kind": "keys", "keys": ["m"], "label": "query me"},
    {"kind": "keys", "keys": ["end"], "label": "palette cursor end"},
    {"kind": "keys", "keys": ["z"], "label": "query mez"},
    {"kind": "advance", "seconds": 0.5, "label": "no matches found"},
    {"kind": "keys", "keys": ["down"], "label": "down on no matches"},
    {"kind": "keys", "keys": ["ctrl+u"], "label": "palette clear query"},
    {"kind": "keys", "keys": ["escape"], "label": "close palette"},
    {"kind": "keys", "keys": ["s", "t"], "label": "type into prompt"},
    {"kind": "keys", "keys": ["super+p"], "label": "reopen palette"},
    {"kind": "keys", "keys": ["t"], "label": "query t"},
    {"kind": "keys", "keys": ["down"], "label": "t down"},
    {"kind": "keys", "keys": ["down"], "label": "t down again"},
    {"kind": "keys", "keys": ["up"], "label": "t up"},
    {"kind": "keys", "keys": ["enter"], "label": "enter runs highlighted"},
]

SMALL_PALETTE_ACTIONS: list[dict] = [
    {"kind": "settle", "label": "first stop"},
    {"kind": "keys", "keys": ["super+p"], "label": "open palette"},
    {"kind": "keys", "keys": ["q", "u"], "label": "query qu"},
    {"kind": "keys", "keys": ["escape"], "label": "close palette"},
]

MAXIMIZE_ACTIONS: list[dict] = [
    {"kind": "settle", "label": "first stop"},
    {"kind": "keys", "keys": ["super+p", "m", "a", "x"], "label": "query max"},
    {"kind": "keys", "keys": ["enter"], "label": "maximize the prompt"},
    {"kind": "keys", "keys": list("p totalDeposits") + ["enter"], "label": "run while maximized"},
    {"kind": "resize", "width": 80, "height": 24, "label": "resize while maximized"},
    {"kind": "keys", "keys": ["f7"], "label": "step while maximized"},
    {"kind": "keys", "keys": list("copy p owner") + ["enter"], "label": "toast while maximized"},
    {"kind": "keys", "keys": ["super+p"], "label": "palette offers minimize"},
    {"kind": "keys", "keys": ["m", "i", "n"], "label": "query min"},
    {"kind": "keys", "keys": ["enter"], "label": "minimize"},
    {"kind": "keys", "keys": ["super+p", "m", "a", "x", "enter"], "label": "maximize again"},
    {"kind": "keys", "keys": ["escape"], "label": "escape minimizes"},
    {"kind": "keys", "keys": ["escape"], "label": "escape again"},
]

KEYS_ACTIONS: list[dict] = [
    {"kind": "settle", "label": "first stop"},
    {"kind": "keys", "keys": ["super+p", "k", "e", "y", "s"], "label": "query keys"},
    {"kind": "keys", "keys": ["enter"], "label": "show the keys panel"},
    {"kind": "keys", "keys": ["f7"], "label": "step with the panel open"},
    {"kind": "keys", "keys": list("copy p owner") + ["enter"], "label": "toast with the panel open"},
    {"kind": "keys", "keys": ["super+p"], "label": "palette over the panel"},
    {"kind": "keys", "keys": ["escape"], "label": "close the palette"},
    {"kind": "wheel", "x": 120, "y": 10, "count": 2, "label": "scroll the keys panel"},
    {"kind": "wheel", "x": 120, "y": 10, "count": 5, "label": "keys panel at its end"},
    {"kind": "wheel", "x": 120, "y": 10, "down": False, "count": 1, "label": "keys panel up"},
    {"kind": "resize", "width": 100, "height": 30, "label": "narrow with the panel"},
    {"kind": "resize", "width": 70, "height": 20, "label": "panel at its minimum"},
    {"kind": "wheel", "x": 60, "y": 10, "count": 20, "label": "keys panel scrolled to its end"},
    {"kind": "resize", "width": 230, "height": 70, "label": "panel at its maximum, no scrollbar"},
    {"kind": "resize", "width": 190, "height": 46, "label": "scroll clamped after growing"},
    {"kind": "keys", "keys": ["super+p"], "label": "palette offers hide"},
    {"kind": "keys", "keys": ["k", "e", "y", "s", "enter"], "label": "hide the keys panel"},
]

OVERLAY_SCROLLBAR_ACTIONS: list[dict] = [
    {"kind": "settle", "label": "first stop"},
    {"kind": "keys", "keys": ["super+p", "k", "e", "y", "s", "enter"], "label": "show the keys panel"},
    {"kind": "mouse_move", "x": 147, "y": 3, "label": "hover the keys thumb"},
    {"kind": "scrollbar_down", "x": 147, "y": 40, "label": "page down the keys panel"},
    {"kind": "scrollbar_up", "x": 147, "y": 40, "label": "release the keys track"},
    {"kind": "scrollbar_down", "x": 148, "y": 1, "label": "page up from the second column"},
    {"kind": "scrollbar_up", "x": 148, "y": 1, "label": "release the upper track"},
    {"kind": "scrollbar_down", "x": 147, "y": 3, "label": "grab the keys thumb"},
    {"kind": "scrollbar_move", "x": 147, "y": 5, "label": "drag the keys thumb"},
    {"kind": "scrollbar_move", "x": 147, "y": 6, "label": "a fractional keys scroll rounds"},
    {"kind": "scrollbar_move", "x": 147, "y": 45, "label": "drag past the end"},
    {"kind": "scrollbar_up", "x": 147, "y": 45, "label": "release the keys thumb"},
    {"kind": "wheel", "x": 120, "y": 10, "down": False, "count": 1, "label": "wheel after the drag"},
    {"kind": "mouse_move", "x": 10, "y": 3, "label": "leave the keys scrollbar"},
    {"kind": "resize", "width": 60, "height": 16, "label": "small"},
    {"kind": "keys", "keys": ["super+p", "k", "e", "y", "s", "enter"], "label": "hide the keys panel"},
    {"kind": "drag", "x1": 3, "y1": 2, "x2": 20, "y2": 4, "label": "a selection under the palette"},
    {"kind": "advance", "seconds": 4, "label": "copy toast expires"},
    {"kind": "keys", "keys": ["super+p"], "label": "palette with a scrollbar"},
    {"kind": "mouse_move", "x": 58, "y": 8, "label": "hover the palette thumb"},
    {"kind": "scrollbar_down", "x": 58, "y": 15, "label": "page down the palette"},
    {"kind": "scrollbar_up", "x": 58, "y": 15, "label": "release the palette track"},
    {"kind": "scrollbar_down", "x": 59, "y": 8, "label": "page up the palette"},
    {"kind": "scrollbar_up", "x": 59, "y": 8, "label": "release the upper palette track"},
    {"kind": "scrollbar_down", "x": 58, "y": 9, "label": "grab the palette thumb"},
    {"kind": "scrollbar_move", "x": 58, "y": 11, "label": "drag the palette thumb"},
    {"kind": "scrollbar_up", "x": 58, "y": 11, "label": "release the palette thumb"},
    {"kind": "keys", "keys": ["down"], "label": "highlight keeps the dragged scroll"},
    {"kind": "keys", "keys": ["down", "down", "down"], "label": "highlight scrolls the list"},
    {"kind": "keys", "keys": ["up", "up", "up", "up", "up"], "label": "highlight wraps upwards"},
    {"kind": "click", "x": 10, "y": 3, "label": "click beside the palette list"},
    {"kind": "mouse_down", "x": 5, "y": 3, "label": "press beside the palette list"},
    {"kind": "keys", "keys": ["escape"], "label": "close the palette"},
    {"kind": "mouse_move", "x": 20, "y": 4, "label": "no drag from the palette press"},
    {"kind": "mouse_up", "x": 20, "y": 4, "label": "release after the palette closed"},
    # The theme picker's 21 lines leave a track below the thumb at this height.
    {"kind": "keys", "keys": ["super+p", *"theme", "enter"], "label": "theme picker with a long list"},
    {"kind": "scrollbar_down", "x": 58, "y": 15, "label": "page down the theme list"},
    {"kind": "scrollbar_up", "x": 58, "y": 15, "label": "release the theme track"},
    {"kind": "scrollbar_down", "x": 59, "y": 15, "label": "page down again"},
    {"kind": "scrollbar_up", "x": 59, "y": 15, "label": "release at the end"},
    {"kind": "scrollbar_down", "x": 58, "y": 8, "label": "page up the theme list"},
    {"kind": "scrollbar_up", "x": 58, "y": 8, "label": "release the upper theme track"},
    {"kind": "keys", "keys": ["up"], "label": "wrap to the last theme"},
    {"kind": "keys", "keys": ["down"], "label": "wrap to the first theme"},
    {"kind": "keys", "keys": ["down"] * 9, "label": "highlight walks off the bottom"},
    {"kind": "keys", "keys": ["down"] * 3, "label": "highlight keeps scrolling"},
    {"kind": "keys", "keys": ["up"] * 6, "label": "highlight walks off the top"},
    {"kind": "scrollbar_down", "x": 58, "y": 15, "label": "page down before a query"},
    {"kind": "scrollbar_up", "x": 58, "y": 15, "label": "release before the query"},
    {"kind": "keys", "keys": ["o"], "label": "a query resets the scroll"},
    {"kind": "keys", "keys": ["escape"], "label": "close the theme picker"},
]

THEME_ACTIONS: list[dict] = [
    {"kind": "settle", "label": "first stop"},
    {"kind": "keys", "keys": ["super+p", "t", "h", "e", "m", "e"], "label": "query theme"},
    {"kind": "keys", "keys": ["enter"], "label": "open the theme picker"},
    {"kind": "keys", "keys": ["down", "down", "down"], "label": "theme down"},
    {"kind": "keys", "keys": ["n", "o"], "label": "query no"},
    {"kind": "keys", "keys": ["escape"], "label": "close the theme picker"},
    {"kind": "keys", "keys": ["super+p", "t", "h", "e", "m", "e", "enter"], "label": "reopen the theme picker"},
    {"kind": "keys", "keys": ["a", "n", "s", "i", "-", "l"], "label": "query ansi-l"},
    {"kind": "keys", "keys": ["enter"], "label": "pick ansi-light"},
    {"kind": "keys", "keys": ["f7"], "label": "light: step"},
    {"kind": "keys", "keys": list("copy p owner") + ["enter"], "label": "light: notice toast"},
    {"kind": "clipboard", "fail": "no clipboard tool", "label": "light: break the clipboard"},
    {"kind": "drag", "x1": 3, "y1": 2, "x2": 20, "y2": 4, "label": "light: selection and warning toast"},
    {"kind": "keys", "keys": ["a", "b", "c", "shift+left", "shift+left"], "label": "light: input selection"},
    {"kind": "keys", "keys": ["ctrl+u"], "label": "light: clear the prompt"},
    {"kind": "wheel", "x": 10, "y": 3, "count": 2, "label": "light: scroll the source"},
    {"kind": "keys", "keys": ["super+p"], "label": "light: palette"},
    {"kind": "keys", "keys": ["k", "e", "y", "s", "enter"], "label": "light: keys panel"},
    # Picking Theme swaps one palette for another; whether a KeyPanel beneath recomposes
    # before the second one covers it is a race in Textual, so hide it first.
    {"kind": "keys", "keys": ["super+p", "k", "e", "y", "s", "enter"], "label": "light: hide keys panel"},
    {"kind": "keys", "keys": ["super+p", "t", "h", "e", "m", "e", "enter"], "label": "light: theme picker"},
    {"kind": "keys", "keys": ["a", "n", "s", "i", "-", "d", "enter"], "label": "back to ansi-dark"},
]

def pick_theme(name: str) -> dict:
    return {"kind": "keys", "keys": ["super+p", *"theme", "enter", *name, "enter"], "label": f"pick {name}"}


def rgb_theme_actions(name: str, light: bool) -> list[dict]:
    """Every chrome role of one true-colour theme: panes, toasts, selections, the
    prompt, the palette and the keys panel."""
    return [
        {"kind": "settle", "label": "first stop"},
        pick_theme(name),
        {"kind": "keys", "keys": ["f7"], "label": f"{name}: step"},
        {"kind": "keys", "keys": list("copy p owner") + ["enter"], "label": f"{name}: notice toast"},
        {"kind": "clipboard", "fail": "no clipboard tool", "label": f"{name}: break the clipboard"},
        {"kind": "drag", "x1": 3, "y1": 2, "x2": 20, "y2": 4, "label": f"{name}: selection and warning toast"},
        {"kind": "keys", "keys": ["a", "b", "c", "shift+left", "shift+left"], "label": f"{name}: input selection"},
        {"kind": "keys", "keys": ["left"], "label": f"{name}: cursor on text"},
        {"kind": "keys", "keys": ["ctrl+u", "end", "ctrl+u"], "label": f"{name}: clear the prompt"},
        {"kind": "keys", "keys": list("nope") + ["enter"], "label": f"{name}: error line"},
        {"kind": "scrollbar_down", "x": 64, "y": 4, "label": f"{name}: grab a scrollbar"},
        {"kind": "scrollbar_up", "x": 64, "y": 4, "label": f"{name}: release the scrollbar"},
        {"kind": "mouse_move", "x": 64, "y": 4, "label": f"{name}: hover a scrollbar"},
        {"kind": "mouse_move", "x": 10, "y": 3, "label": f"{name}: leave the scrollbar"},
        {"kind": "keys", "keys": ["super+p"], "label": f"{name}: palette"},
        {"kind": "keys", "keys": ["s", "c"], "label": f"{name}: palette query"},
        {"kind": "keys", "keys": ["escape", "super+p", "k", "e", "y", "s", "enter"], "label": f"{name}: keys panel"},
        {"kind": "screenshot", "keys": ["super+p", *"screen", "enter"], "fail": True, "label": f"{name}: error toast"},
        {"kind": "keys", "keys": ["super+p", "m", "a", "x", "enter"], "label": f"{name}: maximize"},
        {"kind": "keys", "keys": ["super+p"], "label": f"{name}: palette over the maximized view"},
        {"kind": "keys", "keys": ["escape", "super+p", "m", "i", "n", "enter"], "label": f"{name}: minimize"},
    ] + ([] if light else [
        {"kind": "resize", "width": 60, "height": 16, "label": f"{name}: small"},
    ])


# Each remaining true-colour theme, picked by name, captured after one step.
RGB_SWEEP_ACTIONS: list[dict] = [{"kind": "settle", "label": "first stop"}] + [
    step
    for name in (
        "atom-one-dark", "atom-one-light", "catppuccin-frappe", "catppuccin-latte", "catppuccin-macchiato",
        "catppuccin-mocha", "dracula", "flexoki", "gruvbox", "monokai", "rose-pine", "rose-pine-dawn",
        "rose-pine-moon", "solarized-dark", "solarized-light", "textual-dark", "tokyo-night",
    )
    for step in (pick_theme(name), {"kind": "keys", "keys": ["super+p"], "label": f"{name}: palette"},
                 {"kind": "keys", "keys": ["escape"], "label": f"{name}: close palette"})
]

AUTO_SCROLL_ACTIONS: list[dict] = [
    {"kind": "settle", "label": "first stop"},
    {"kind": "mouse_down", "x": 5, "y": 3, "label": "start a selection"},
    {"kind": "mouse_move", "x": 10, "y": 8, "label": "move inside the pane"},
    {"kind": "mouse_move", "x": 10, "y": 14, "label": "enter the lower band"},
    {"kind": "auto_scroll_tick", "count": 3, "label": "three frames"},
    {"kind": "mouse_move", "x": 12, "y": 14, "label": "horizontal move keeps scrolling"},
    {"kind": "auto_scroll_tick", "count": 2, "label": "two more frames"},
    {"kind": "mouse_move", "x": 12, "y": 15, "label": "the bottom edge scrolls faster"},
    {"kind": "auto_scroll_tick", "count": 2, "label": "fast frames"},
    {"kind": "mouse_move", "x": 12, "y": 12, "label": "leave the band"},
    {"kind": "auto_scroll_tick", "count": 2, "label": "no more scrolling"},
    {"kind": "mouse_move", "x": 10, "y": 2, "label": "enter the upper band"},
    {"kind": "auto_scroll_tick", "count": 4, "label": "scroll up"},
    {"kind": "mouse_move", "x": 10, "y": 3, "label": "second row of the upper band"},
    {"kind": "auto_scroll_tick", "count": 2, "label": "slower upward"},
    {"kind": "mouse_up", "x": 10, "y": 3, "label": "release and copy"},
    {"kind": "auto_scroll_tick", "count": 2, "label": "the timer stopped with the release"},
    {"kind": "advance", "seconds": 4, "label": "copy toast expires"},
    {"kind": "wheel", "x": 10, "y": 5, "count": 40, "label": "scroll the source to its end"},
    {"kind": "mouse_down", "x": 5, "y": 12, "label": "start near the end"},
    {"kind": "mouse_move", "x": 10, "y": 15, "label": "lower band without room to scroll"},
    {"kind": "auto_scroll_tick", "count": 2, "label": "nothing to scroll"},
    {"kind": "mouse_up", "x": 10, "y": 15, "label": "release without scrolling"},
    {"kind": "wheel", "x": 10, "y": 5, "down": False, "count": 40, "label": "scroll the source to its top"},
    {"kind": "mouse_down", "x": 5, "y": 6, "label": "start at the top"},
    {"kind": "mouse_move", "x": 10, "y": 2, "label": "upper band without room to scroll"},
    {"kind": "auto_scroll_tick", "count": 2, "label": "nothing above"},
    {"kind": "mouse_move", "x": 10, "y": 8, "label": "back inside"},
    {"kind": "mouse_move", "x": 10, "y": 15, "label": "lower band scrolls from the top"},
    {"kind": "mouse_up", "x": 10, "y": 15, "label": "release while auto-scrolling"},
    {"kind": "mouse_down", "x": 5, "y": 6, "label": "start for the edge cases"},
    {"kind": "mouse_move", "x": 10, "y": 3, "label": "second row of the upper band"},
    {"kind": "auto_scroll_tick", "count": 60, "label": "scroll to the very top"},
    {"kind": "mouse_move", "x": 10, "y": 2, "label": "upper band with the pane at its top"},
    {"kind": "auto_scroll_tick", "count": 2, "label": "the timer stopped at the top"},
    {"kind": "mouse_move", "x": 10, "y": 15, "label": "lower band scrolls again"},
    {"kind": "auto_scroll_tick", "count": 300, "label": "scroll to the very bottom"},
    {"kind": "mouse_move", "x": 10, "y": 14, "label": "lower band with the pane at its end"},
    {"kind": "auto_scroll_tick", "count": 2, "label": "the timer stopped at the end"},
    {"kind": "mouse_up", "x": 10, "y": 14, "label": "release at the end"},
    {"kind": "auto_scroll_tick", "count": 3, "label": "the release stopped the timer"},
    {"kind": "mouse_move", "x": 10, "y": 16, "label": "a move after release changes nothing"},
    {"kind": "auto_scroll_tick", "count": 1, "label": "still stopped"},
    {"kind": "mouse_down", "x": 105, "y": 3, "label": "start in the call stack"},
    {"kind": "mouse_move", "x": 110, "y": 7, "label": "a pane that does not scroll"},
    {"kind": "auto_scroll_tick", "count": 2, "label": "no scroll there either"},
    {"kind": "mouse_up", "x": 110, "y": 7, "label": "release in the call stack"},
]

SCREENSHOT_ACTIONS: list[dict] = [
    {"kind": "settle", "label": "first stop"},
    {"kind": "keys", "keys": ["f7", "a", "b"], "label": "step and type"},
    {"kind": "keys", "keys": ["super+p", "s", "c", "r", "e", "e", "n"], "label": "query screen"},
    {"kind": "screenshot", "keys": ["enter"], "label": "take a screenshot"},
    {"kind": "advance", "seconds": 0.2, "label": "screenshot saved"},
    {"kind": "keys", "keys": ["super+p", "t", "h", "e", "m", "e", "enter", "a", "n", "s", "i", "-", "l", "enter"], "label": "switch to ansi-light"},
    {"kind": "screenshot", "keys": ["super+p", "s", "c", "r", "e", "e", "n", "enter"], "label": "a second screenshot"},
    {"kind": "advance", "seconds": 0.2, "label": "second screenshot saved"},
    {"kind": "screenshot", "keys": ["super+p", "s", "c", "r", "e", "e", "n", "enter"], "fail": True, "label": "screenshot delivery fails"},
    {"kind": "advance", "seconds": 6, "label": "screenshot toasts expire"},
    {"kind": "paste", "text": "名前🙂é <&", "label": "Unicode and XML characters"},
    {"kind": "screenshot", "keys": ["super+p", "s", "c", "r", "e", "e", "n", "enter"], "label": "Unicode screenshot"},
]

DRAG_ACTIONS: list[dict] = [
    {"kind": "settle", "label": "first stop"},
    {"kind": "mouse_down", "x": 3, "y": 2, "label": "start a source selection"},
    {"kind": "mouse_move", "x": 12, "y": 2, "label": "highlight before release"},
    {"kind": "mouse_move", "x": 20, "y": 4, "label": "extend the highlight"},
    {"kind": "mouse_move", "x": 5, "y": 2, "label": "shrink the highlight"},
    {"kind": "mouse_up", "x": 20, "y": 4, "label": "release and copy"},
    {"kind": "click", "x": 10, "y": 2, "label": "click clears selection"},
    {"kind": "mouse_down", "x": 5, "y": 3, "label": "start across widgets"},
    {"kind": "mouse_move", "x": 40, "y": 21, "label": "extend into the stack"},
    {"kind": "mouse_up", "x": 40, "y": 21, "label": "copy across widgets"},
    {"kind": "mouse_down", "x": 40, "y": 21, "label": "start backwards"},
    {"kind": "mouse_move", "x": 5, "y": 3, "label": "highlight backwards across widgets"},
    {"kind": "mouse_up", "x": 5, "y": 3, "label": "copy backwards"},
    {"kind": "advance", "seconds": 4, "label": "copy toasts expire"},
    {"kind": "mouse_down", "x": 20, "y": 4, "label": "start backwards in source"},
    {"kind": "mouse_move", "x": 5, "y": 2, "label": "backwards source highlight"},
    {"kind": "mouse_up", "x": 5, "y": 2, "label": "copy backwards source"},
    {"kind": "mouse_down", "x": 3, "y": 2, "label": "start another selection"},
    {"kind": "mouse_move", "x": 12, "y": 2, "label": "extend on one line"},
    {"kind": "mouse_move", "x": 3, "y": 2, "label": "move back to the anchor"},
    {"kind": "mouse_up", "x": 3, "y": 2, "label": "release at the anchor"},
    {"kind": "mouse_down", "x": 5, "y": 3, "label": "start across columns"},
    {"kind": "mouse_move", "x": 110, "y": 12, "label": "extend into variables"},
    {"kind": "mouse_up", "x": 110, "y": 12, "label": "copy across columns"},
    {"kind": "advance", "seconds": 4, "label": "column copy toasts expire"},
    {"kind": "mouse_down", "x": 5, "y": 3, "label": "start towards the log"},
    {"kind": "mouse_move", "x": 20, "y": 33, "label": "extend into the log"},
    {"kind": "mouse_up", "x": 20, "y": 33, "label": "copy into the log"},
]

SCROLLBAR_ACTIONS: list[dict] = [
    {"kind": "settle", "label": "first stop"},
    {"kind": "drag", "x1": 3, "y1": 2, "x2": 20, "y2": 4, "label": "make a selection"},
    {"kind": "scrollbar_down", "x": 97, "y": 3, "label": "page up on the track"},
    {"kind": "scrollbar_up", "x": 97, "y": 3, "label": "release track"},
    {"kind": "scrollbar_down", "x": 97, "y": 14, "label": "page down on the track"},
    {"kind": "scrollbar_up", "x": 97, "y": 14, "label": "release lower track"},
    {"kind": "scrollbar_down", "x": 97, "y": 9, "label": "grab the thumb"},
    {"kind": "scrollbar_move", "x": 97, "y": 12, "label": "drag the thumb down"},
    {"kind": "scrollbar_move", "x": 97, "y": 1, "label": "drag the thumb above the track"},
    {"kind": "scrollbar_up", "x": 97, "y": 1, "label": "release the thumb"},
    {"kind": "scrollbar_down", "x": 97, "y": 2, "label": "grab at the top"},
    {"kind": "scrollbar_move", "x": 97, "y": 40, "label": "drag past the bottom"},
    {"kind": "scrollbar_up", "x": 97, "y": 40, "label": "release past the bottom"},
    {"kind": "click", "x": 10, "y": 3, "label": "clear the retained selection"},
    {"kind": "keys", "keys": ["super+p", "t", "h", "e", "m", "e", "enter", "a", "n", "s", "i", "-", "l", "enter"], "label": "light scrollbar colors"},
    {"kind": "scrollbar_down", "x": 97, "y": 3, "label": "page up in ansi-light"},
    {"kind": "scrollbar_up", "x": 97, "y": 3, "label": "release light track"},
    {"kind": "scrollbar_down", "x": 97, "y": 13, "label": "grab light thumb"},
    {"kind": "scrollbar_move", "x": 97, "y": 9, "label": "fractional thumb position"},
    {"kind": "scrollbar_up", "x": 97, "y": 9, "label": "release light thumb"},
    {"kind": "mouse_move", "x": 10, "y": 3, "label": "leave the scrollbar"},
]

TOAST_ACTIONS: list[dict] = [
    {"kind": "settle", "label": "first stop"},
    {"kind": "keys", "keys": list("copy p owner") + ["enter"], "label": "notice toast"},
    {"kind": "advance", "seconds": 2, "label": "two seconds"},
    {"kind": "keys", "keys": list("copy info storage") + ["enter"], "label": "second notice stacks"},
    {"kind": "advance", "seconds": 3, "label": "first expires"},
    {"kind": "drag", "x1": 3, "y1": 2, "x2": 20, "y2": 4, "label": "copy selection toast"},
    {
        "kind": "clipboard",
        "fail": "xclip exited 1: Error: Can't open display: (null)",
        "label": "break the clipboard",
    },
    {"kind": "keys", "keys": ["ctrl+c"], "label": "clipboard warning toast"},
    {"kind": "resize", "width": 100, "height": 30, "label": "toasts at half width"},
    {"kind": "advance", "seconds": 2.5, "label": "copy toast expires"},
    {"kind": "advance", "seconds": 10, "label": "all expired"},
]

INPUT_ACTIONS: list[dict] = [
    {"kind": "settle", "label": "first stop"},
    {"kind": "text", "text": "p a.b_c-d  e", "label": "type words"},
    {"kind": "keys", "keys": ["ctrl+left"], "label": "word left"},
    {"kind": "keys", "keys": ["ctrl+left"], "label": "word left again"},
    {"kind": "keys", "keys": ["ctrl+left"], "label": "word left past punctuation"},
    {"kind": "keys", "keys": ["ctrl+right"], "label": "word right"},
    {"kind": "keys", "keys": ["shift+right", "shift+right"], "label": "select right"},
    {"kind": "keys", "keys": ["ctrl+shift+right"], "label": "select word right"},
    {"kind": "keys", "keys": ["ctrl+x"], "label": "cut selection"},
    {"kind": "advance", "seconds": 4, "label": "cut toast expires"},
    {"kind": "keys", "keys": ["home"], "label": "home"},
    {"kind": "keys", "keys": ["ctrl+v"], "label": "paste at start"},
    {"kind": "keys", "keys": ["shift+end"], "label": "select to end"},
    {"kind": "keys", "keys": ["left"], "label": "left collapses selection"},
    {"kind": "keys", "keys": ["shift+home"], "label": "select to start"},
    {"kind": "keys", "keys": ["x"], "label": "type replaces selection"},
    {"kind": "keys", "keys": ["ctrl+shift+a"], "label": "select all"},
    {"kind": "keys", "keys": ["backspace"], "label": "delete selection"},
    {"kind": "text", "text": "one two_three four", "label": "retype"},
    {"kind": "keys", "keys": ["ctrl+left", "ctrl+left"], "label": "two words left"},
    {"kind": "keys", "keys": ["ctrl+backspace"], "label": "delete right word"},
    {"kind": "keys", "keys": ["ctrl+w"], "label": "delete left word"},
    {"kind": "keys", "keys": ["ctrl+shift+left"], "label": "select word left"},
    {"kind": "keys", "keys": ["delete"], "label": "delete selected"},
    {"kind": "keys", "keys": ["ctrl+u"], "label": "clear left"},
    {"kind": "text", "text": "x" * 40 + "0123456789" * 12, "label": "type past the width"},
    {"kind": "keys", "keys": ["home"], "label": "scroll back home"},
    {"kind": "keys", "keys": ["ctrl+right"], "label": "jump to end word"},
    {"kind": "keys", "keys": ["left"] * 30, "label": "walk left"},
    {"kind": "resize", "width": 80, "height": 24, "label": "narrow while scrolled"},
    {"kind": "keys", "keys": ["ctrl+f"], "label": "unbound key keeps the scroll"},
    {"kind": "keys", "keys": ["end"], "label": "end at narrow width"},
    {"kind": "resize", "width": 150, "height": 46, "label": "widen clamps the scroll"},
    {"kind": "keys", "keys": ["enter"], "label": "submit long line"},
    {"kind": "text", "text": "abc", "label": "type before quit"},
    {"kind": "keys", "keys": ["shift+left"], "label": "select one"},
    {"kind": "clipboard", "fail": "no clipboard tool", "label": "break the clipboard"},
    {"kind": "keys", "keys": ["ctrl+x"], "label": "cut falls back to the local clipboard"},
    {"kind": "keys", "keys": ["ctrl+v", "ctrl+v"], "label": "paste the local clipboard twice"},
    {"kind": "keys", "keys": ["shift+home", "ctrl+v"], "label": "paste over a selection"},
    {"kind": "keys", "keys": ["ctrl+f", "alt+backspace"], "label": "unbound ctrl+f, alt+backspace"},
    {"kind": "paste", "text": "first line\nsecond line", "label": "bracketed paste keeps the first line"},
    {"kind": "keys", "keys": ["shift+home"], "label": "select the pasted line"},
    {"kind": "paste", "text": "名前", "label": "paste wide over a selection"},
    {"kind": "keys", "keys": ["home", "shift+left", "shift+right", "shift+right"], "label": "select from the start"},
    {"kind": "keys", "keys": ["right"], "label": "right collapses to the end"},
    {"kind": "keys", "keys": ["shift+left"], "label": "select in input"},
    # Chasm's priority ctrl+c only copies a screen selection; an input selection quits.
    {"kind": "keys", "keys": ["ctrl+c"], "label": "ctrl+c with an input selection"},
]

WIDE_ACTIONS: list[dict] = [
    {"kind": "settle", "label": "first stop"},
    {"kind": "keys", "keys": ["p", " ", "l", "a", "b", "e", "l"], "label": "type ascii"},
    {"kind": "keys", "keys": ["enter"], "label": "wide output and toast"},
    # `pilot.press` maps 🙂 to a named key that inserts nothing, so only CJK is typed.
    {"kind": "text", "text": "名前x", "label": "type wide"},
    {"kind": "keys", "keys": ["left", "left"], "label": "cursor over wide"},
    {"kind": "keys", "keys": ["backspace"], "label": "delete wide"},
    {"kind": "keys", "keys": ["enter"], "label": "wide error line"},
    {"kind": "resize", "width": 60, "height": 20, "label": "narrow with wide text"},
]

GRAPHEME_ACTIONS: list[dict] = [
    {"kind": "settle", "label": "first stop"},
    {"kind": "keys", "keys": list("p glyphs") + ["enter"], "label": "complex sequences in the log and toast"},
    {"kind": "resize", "width": 60, "height": 20, "label": "narrow, cutting through graphemes"},
    {"kind": "resize", "width": 33, "height": 16, "label": "very narrow"},
    {"kind": "resize", "width": 150, "height": 46, "label": "wide again"},
    {"kind": "paste", "text": "👨‍👩‍👧x🇯🇵y1️⃣z", "label": "paste sequences into the prompt"},
    # Textual moves the cursor by code point and styles that one character, which splits a
    # joined sequence into separate strip segments whose widths no longer add up; only
    # cursor positions outside joined sequences are compared.
    {"kind": "keys", "keys": ["ctrl+u"], "label": "clear the prompt"},
    {"kind": "paste", "text": "🇯🇵名前éx", "label": "paste a flag, CJK and a mark"},
    {"kind": "keys", "keys": ["home", "right"], "label": "cursor between the flag's halves"},
    {"kind": "keys", "keys": ["right", "right"], "label": "cursor after the flag"},
    {"kind": "keys", "keys": ["shift+right", "shift+right"], "label": "select across wide characters"},
    {"kind": "keys", "keys": ["right", "right"], "label": "cursor inside a base and mark"},
    {"kind": "keys", "keys": ["end", "left"], "label": "cursor before the last character"},
    {"kind": "drag", "x1": 3, "y1": 33, "x2": 40, "y2": 36, "label": "select across the sequences"},
    {"kind": "advance", "seconds": 4, "label": "copy toast expires"},
    {"kind": "keys", "keys": ["ctrl+u"], "label": "clear the prompt again"},
    {"kind": "screenshot", "keys": ["super+p", *"screen", "enter"], "label": "screenshot of the sequences"},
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
        asyncio.run(build_and_run_case("palette_150x46", 150, 46, [], PALETTE_ACTIONS)),
        asyncio.run(build_and_run_case("palette_60x16", 60, 16, [], SMALL_PALETTE_ACTIONS)),
        asyncio.run(build_and_run_case("toast_150x46", 150, 46, [], TOAST_ACTIONS)),
        asyncio.run(build_and_run_case("wide_150x46", 150, 46, [], WIDE_ACTIONS)),
        asyncio.run(build_and_run_case("graphemes_150x46", 150, 46, [], GRAPHEME_ACTIONS)),
        asyncio.run(build_and_run_case("input_150x46", 150, 46, [], INPUT_ACTIONS)),
        asyncio.run(build_and_run_case("maximize_100x30", 100, 30, [], MAXIMIZE_ACTIONS)),
        asyncio.run(build_and_run_case("keys_150x46", 150, 46, [], KEYS_ACTIONS)),
        asyncio.run(build_and_run_case("theme_100x30", 100, 30, [], THEME_ACTIONS)),
        asyncio.run(build_and_run_case("screenshot_60x20", 60, 20, [], SCREENSHOT_ACTIONS)),
        asyncio.run(build_and_run_case("drag_150x46", 150, 46, [], DRAG_ACTIONS)),
        asyncio.run(build_and_run_case("scrollbar_150x46", 150, 46, [], SCROLLBAR_ACTIONS)),
        asyncio.run(build_and_run_case("theme_nord_100x30", 100, 30, [], rgb_theme_actions("nord", False))),
        asyncio.run(build_and_run_case("theme_light_100x30", 100, 30, [], rgb_theme_actions("textual-light", True))),
        asyncio.run(build_and_run_case("theme_sweep_100x30", 100, 30, [], RGB_SWEEP_ACTIONS)),
        asyncio.run(build_and_run_case("autoscroll_150x46", 150, 46, [], AUTO_SCROLL_ACTIONS)),
        asyncio.run(build_and_run_case("overlay_scrollbars_150x46", 150, 46, [], OVERLAY_SCROLLBAR_ACTIONS)),
    ]
    document = {
        "version": 1,
        "textual": __import__("textual").__version__,
        "theme": "ansi-dark",
        "cursor_blink": False,
        "cursor_comparison": "prompt.cursor_screen_offset",
        "notes": [
            "screens are captured after the VM worker and pane gather drain",
            "notifications are on; their clock is CLOCK, moved only by `advance` actions",
            "the clipboard tool is FakeClipboard; no step touches the real clipboard",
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
