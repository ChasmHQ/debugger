"""Generate rust/debugger/src/ui/theme_table.rs from Textual's rendered theme colours.

Run with the debugger virtualenv:
    .venv/Scripts/python.exe tests/parity/gen_theme_table.py

For every built-in true-colour theme the Chasm app is mounted headless on the synthetic
VM the TUI gate uses, the theme is applied, and each chrome role is read back from a
rendered screen cell, so Textual's blends, `auto` contrast, alpha and tints are already
applied. The ANSI palette Textual maps content colours through (Monokai for dark themes,
Alabaster for light) is recorded too. Nothing is fetched.
"""

from __future__ import annotations

import asyncio
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import gen_tui_app_reference as g  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
OUT = ROOT / "rust" / "debugger" / "src" / "ui" / "theme_table.rs"
W, H = 100, 30


def grid(app) -> list[list[str]]:
    """Every cell's style key, indexed by screen column (wide glyphs take two)."""
    from rich.cells import cell_len

    rec = g.record_screen(app)
    rows = []
    for row in rec["rows"]:
        cells: list[str] = []
        text = row["text"]
        at = 0
        for count, style in row["runs"]:
            for ch in text[at:at + count]:
                cells += [rec["styles"][style]] * max(1, cell_len(ch))
            at += count
        rows.append(cells)
    return rows


def part(style: str, key: str) -> str | None:
    match = re.search(rf"(?:^|;){key}=(#[0-9a-f]{{6}})", style)
    return match.group(1) if match else None


def rgb(hex_text: str | None) -> str:
    if hex_text is None:
        raise ValueError("missing colour")
    value = int(hex_text[1:], 16)
    return f"Color::Rgb({value >> 16}, {(value >> 8) & 255}, {value & 255})"


async def collect(names: list[str]) -> list[tuple[str, dict]]:
    rows = []
    for name in names:
        session = g.FakeSession()
        session.last_snapshot = g.frame_snapshot(0)
        g.FRAME_INDEX.clear()
        for frame in g.FRAME_INFO:
            g.FRAME_INDEX[id(g.frame_snapshot(frame))] = frame
        from chasm_debugger.session import Paused

        app = g.ChasmApp(session, evaluator=None, first_event=Paused(session.last_snapshot), startup_commands=[])
        app.commands = g.FakeCommands(session)
        g.CLOCK.now = 1_000_000.0
        async with app.run_test(size=(W, H), notifications=True) as pilot:
            app.query_one("#prompt").cursor_blink = False
            await g.settle(app, pilot)
            app.theme = name
            await g.settle(app, pilot)
            f: dict[str, str] = {"dark": "true" if app.current_theme.dark else "false"}
            cells = grid(app)

            def at(x: int, y: int) -> str:
                return cells[y][x]

            def node(wid: str):
                return app.query_one("#" + wid)

            source = node("source").region
            f["surface"] = part(at(source.x + 1, source.y + 1), "bg")
            f["status_bg"] = part(at(0, 0), "bg")
            f["status_fg"] = part(g.style_key(node("status").rich_style), "fg")
            f["text_fg"] = part(g.style_key(node("source").rich_style), "fg")
            for wid, key in (("source", "success"), ("disasm", "warning"), ("stack", "accent"),
                             ("memory", "primary"), ("callstack", "secondary")):
                r = node(wid).region
                f[key] = part(at(r.x, r.y), "fg")
            log = node("log").region
            f["log_rule"] = part(at(log.x, log.y), "fg")
            prompt = node("prompt").region
            f["prompt_bg"] = part(at(prompt.x + 2, prompt.y + 1), "bg")
            f["placeholder_fg"] = part(at(prompt.x + 5, prompt.y + 1), "fg")
            f["cursor_fg"] = part(at(prompt.x + 3, prompt.y + 1), "fg")
            f["cursor_bg"] = part(at(prompt.x + 3, prompt.y + 1), "bg")
            # The source pane's scrollbar column is the one holding the reversed thumb.
            col = next(x for x in range(source.right - 1, source.x, -1)
                       if any(at(x, y).startswith("reverse") for y in range(source.y + 1, source.bottom - 1)))
            bar = [at(col, y) for y in range(source.y + 1, source.bottom - 1)]
            f["scrollbar_background"] = part(next(s for s in bar if "reverse" not in s and "▁" not in s), "bg")
            f["scrollbar"] = part(next(s for s in bar if s.startswith("reverse")), "fg")
            # hover and grab the source scrollbar thumb
            thumb_y = source.y + 1 + next(i for i, s in enumerate(bar) if s.startswith("reverse"))
            await pilot.hover(None, (col, thumb_y))
            await g.settle(app, pilot)
            f["scrollbar_hover"] = part(grid(app)[thumb_y][col], "fg")
            await pilot.mouse_down(None, (col, thumb_y))
            await g.settle(app, pilot)
            f["scrollbar_active"] = part(grid(app)[thumb_y][col], "fg")
            await pilot.mouse_up(None, (col, thumb_y))
            await pilot.hover(None, (10, 2))
            await g.settle(app, pilot)
            # typed text, input selection
            for key in ("a", "b", "c", "shift+left", "shift+left"):
                await pilot.press(key)
            await g.settle(app, pilot)
            cells = grid(app)
            f["prompt_fg"] = part(at(prompt.x + 3, prompt.y + 1), "fg")
            f["input_selection_fg"] = part(at(prompt.x + 5, prompt.y + 1), "fg")
            f["input_selection_bg"] = part(at(prompt.x + 5, prompt.y + 1), "bg")
            f["focus_border"] = part(at(prompt.x + 2, prompt.y), "fg")
            # the block cursor over typed text, with no selection
            await pilot.press("end", "left")
            await g.settle(app, pilot)
            cursor = grid(app)[prompt.y + 1][prompt.x + 5]
            if "reverse" in cursor or "dim" in cursor:
                raise ValueError(f"{name}: unexpected cursor style {cursor}")
            f["text_cursor_fg"] = part(cursor, "fg")
            f["text_cursor_bg"] = part(cursor, "bg")
            await pilot.press("ctrl+u", "end", "ctrl+u")
            # a screen selection
            await pilot.mouse_down(None, (3, 2))
            await pilot.mouse_up(None, (20, 4))
            await g.settle(app, pilot)
            cells = grid(app)
            f["screen_selection_bg"] = part(at(10, 3), "bg")
            f["screen_selection_fg"] = part(at(10, 3), "fg")
            await pilot.click(None, (10, 2))
            # toasts
            app.notify("i", timeout=60, title="t")
            app.notify("w", severity="warning", timeout=60, title="t")
            app.notify("e", severity="error", timeout=60, title="t")
            await g.settle(app, pilot)
            cells = grid(app)
            for toast in app.screen.query("Toast"):
                r = toast.region
                sev = toast._notification.severity
                f["toast_bg"] = part(at(r.x + 1, r.y), "bg")
                f[f"toast_{sev}"] = part(at(r.x, r.y), "fg")
                f[f"toast_{sev}_title"] = part(at(r.x + 2, r.y + 1), "fg")
                f["toast_fg"] = part(at(r.x + 2, r.y + 2), "fg")
            app.clear_notifications()
            await g.settle(app, pilot)
            # the palette
            await pilot.press("super+p")
            await g.pin_palette_blink(app, pilot)
            await g.settle(app, pilot)
            cells = grid(app)
            f["palette_back"] = part(at(0, 0), "bg")
            f["palette_back_fg"] = part(at(0, 0), "fg")
            f["palette_rule_top"] = part(at(0, 3), "fg")
            f["palette_rule_top_bg"] = part(at(0, 3), "bg")
            f["palette_input_bg"] = part(at(1, 5), "bg")
            f["palette_frame"] = part(at(0, 5), "fg")
            f["palette_icon"] = part(at(2, 5), "fg")
            f["palette_input_blank"] = part(at(4, 4), "fg")
            f["palette_placeholder"] = part(at(6, 5), "fg")
            f["palette_selected_bg"] = part(at(0, 8), "bg")
            f["palette_selected_fg"] = part(at(0, 8), "fg")
            f["palette_selected_help"] = part(at(3, 9), "fg")
            f["palette_option_fg"] = part(at(0, 10), "fg")
            f["palette_option_bg"] = part(at(0, 10), "bg")
            f["palette_help"] = part(at(3, 11), "fg")
            last = max(y for y in range(H) if "▁" in "".join(c for c in [g.record_screen(app)["rows"][y]["text"][:1]]))
            f["palette_rule_bottom"] = part(at(0, last), "fg")
            f["palette_rule_bottom_bg"] = part(at(0, last), "bg")
            await pilot.press("escape")
            await g.settle(app, pilot)
            # the keys panel
            app.action_show_help_panel()
            await g.settle(app, pilot)
            await g.settle(app, pilot)
            cells = grid(app)
            panel = app.screen.query_one("HelpPanel").region
            f["keys_rule"] = part(at(panel.x, 1), "fg")
            f["keys_bg"] = part(at(panel.x + 1, 1), "bg")
            f["keys_header"] = part(next(c for c in cells[1][panel.x:] if "underline" in c), "fg")
            f["keys_key"] = part(next(c for c in cells[2][panel.x:] if c.startswith("bold")), "fg")
            f["keys_text"] = part(cells[2][panel.x + 16], "fg")
            f["keys_dim"] = part(cells[2][panel.x + 2], "fg")
            f["palette"] = "[" + ", ".join(
                f"Color::Rgb({c.red}, {c.green}, {c.blue})" for c in app.ansi_theme.ansi_colors
            ) + "]"
            f["ansi_fg"] = "Color::Rgb({0.red}, {0.green}, {0.blue})".format(app.ansi_theme.foreground_color)
            # `$background`: the command palette's 60% backdrop blends every cell towards it.
            from textual.color import Color as TColor

            variables = app.get_css_variables()
            f["background"] = TColor.parse(variables["background"]).hex.lower()[:7]
            # `$screen-selection-background` is translucent; Textual blends it over each
            # selected cell's own background and keeps the cell's foreground.
            selection = TColor.parse(variables["screen-selection-background"])
            if TColor.parse(variables["screen-selection-foreground"]).a != 0:
                raise ValueError(f"{name}: opaque screen selection foreground")
            f["selection_rgb"] = selection.hex.lower()[:7]
            f["selection_alpha"] = repr(float(selection.a))
        for key, value in list(f.items()):
            if key not in ("dark", "palette", "ansi_fg", "selection_alpha"):
                f[key] = rgb(value)
        rows.append((name, f))
        print(f"{name}: {len(f)} roles", file=sys.stderr)
    return rows


def main() -> None:
    from textual.theme import BUILTIN_THEMES

    names = sorted(name for name, theme in BUILTIN_THEMES.items() if not theme.ansi)
    rows = asyncio.run(collect(names))
    keys = list(rows[0][1])
    out = [
        "//! Generated by `tests/parity/gen_theme_table.py` from the cells Textual renders",
        "//! for each true-colour theme. Do not edit by hand.",
        "",
        "use super::theme::Color;",
        "",
        "/// One true-colour theme's rendered chrome colours.",
        "#[derive(Clone, Copy, Debug, PartialEq)]",
        "pub struct RgbTheme {",
        "    pub name: &'static str,",
        "    pub dark: bool,",
    ]
    for key in keys:
        if key == "dark":
            continue
        kind = {"palette": "[Color; 16]", "selection_alpha": "f64"}.get(key, "Color")
        out.append(f"    pub {key}: {kind},")
    out += ["}", "", f"pub static RGB_THEMES: [RgbTheme; {len(rows)}] = ["]
    for name, fields in rows:
        out.append("    RgbTheme {")
        out.append(f'        name: "{name}",')
        for key in keys:
            out.append(f"        {key}: {fields[key]},")
        out.append("    },")
    out.append("];")
    OUT.write_text("\n".join(out) + "\n", encoding="utf-8", newline="\n")
    print(f"wrote {OUT} ({len(rows)} themes)")


if __name__ == "__main__":
    main()
