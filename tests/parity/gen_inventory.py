"""Freeze the Python CLI, command table and TUI geometry the Rust port must match.

Run with the debugger virtualenv:
    .venv/Scripts/python.exe tests/parity/gen_inventory.py

Writes tests/parity/reference/inventory.json plus the raw `--help` screens under
tests/parity/reference/help/. The Rust TUI/CLI tests read these, so later changes to
the Python frontend are visible as a reference change, not as a silent drift.
"""

from __future__ import annotations

import inspect
import json
import os
import re
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
REFERENCE = HERE / "reference"
HELP = REFERENCE / "help"

SUBMODULES = ["run", "compile", "doctor", "replay", "fork", "mcp"]

COMMAND_GROUPS = ["execution", "breaking", "inspecting", "info", "symbols", "mutation", "misc"]


def help_text(args: list[str]) -> str:
    result = subprocess.run(
        [sys.executable, "-m", "chasm_debugger", *args, "--help"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env={**os.environ, "PYTHONIOENCODING": "utf-8", "COLUMNS": "100"},
        check=False,
    )
    if result.returncode != 0:
        raise SystemExit(f"help failed for {args}: {result.stderr[:500]}")
    return result.stdout


def bindings() -> list[dict]:
    from chasm_debugger.tui.app import ChasmApp

    rows = []
    for binding in ChasmApp.BINDINGS:
        rows.append(
            {
                "key": binding.key,
                "action": binding.action,
                "description": binding.description,
                "show": bool(binding.show),
                "priority": bool(binding.priority),
            }
        )
    return rows


def commands() -> dict[str, list[str]]:
    from chasm_debugger import commands as package

    modules = {name: __import__(f"chasm_debugger.commands.{name}", fromlist=["VERBS"]) for name in COMMAND_GROUPS}
    return {name: sorted(modules[name].VERBS) for name in COMMAND_GROUPS}


def help_topics() -> list[str]:
    from chasm_debugger.commands.help import HELP_TOPICS

    return sorted(HELP_TOPICS)


def layout_constants() -> dict[str, object]:
    """The geometry assertions from chasm.tcss, read as text and verified by regex."""
    path = Path(inspect.getfile(sys.modules["chasm_debugger.tui.app"])).parent / "chasm.tcss"
    text = path.read_text(encoding="utf-8")

    def block(selector: str) -> str:
        match = re.search(rf"(?m)^\s*{re.escape(selector)}\s*\{{(.*?)\}}", text, re.S)
        if not match:
            raise SystemExit(f"selector {selector} not found in {path}")
        return match.group(1)

    def rule(selector: str, prop: str) -> str:
        match = re.search(rf"(?m)^\s*{re.escape(prop)}\s*:\s*([^;]+);", block(selector))
        if not match:
            raise SystemExit(f"{selector} has no {prop}")
        return match.group(1).strip()

    return {
        "status": {"height": rule("#status", "height")},
        "left": {"width": rule("#left", "width")},
        "right": {"width": rule("#right", "width")},
        "source": {"height": rule("#source", "height"), "min-height": rule("#source", "min-height")},
        "lowlevel": {"height": rule("#lowlevel", "height"), "min-height": rule("#lowlevel", "min-height")},
        "disasm": {"width": rule("#disasm", "width")},
        "stack": {"width": rule("#stack", "width")},
        "memory": {"width": rule("#memory", "width")},
        "callstack": {"height": rule("#callstack", "height"), "min-height": rule("#callstack", "min-height")},
        "variables": {"height": rule("#variables", "height"), "min-height": rule("#variables", "min-height")},
        "storage": {"height": rule("#storage", "height"), "min-height": rule("#storage", "min-height")},
        "log": {"height": rule("#log", "height"), "min-height": rule("#log", "min-height")},
        "prompt": {"height": rule("#prompt", "height")},
    }


def main() -> None:
    import argparse

    from chasm_debugger import cli

    parser = cli.build_parser()
    actions = {action.dest: action for action in parser._actions}
    subparsers = next(action for action in parser._actions if isinstance(action, argparse._SubParsersAction))
    subcommands = sorted(subparsers.choices)

    HELP.mkdir(parents=True, exist_ok=True)
    screens = {"main": help_text([])}
    for name in subcommands:
        screens[name] = help_text([name])
        (HELP / f"{name}.txt").write_text(screens[name], encoding="utf-8", newline="\n")
    (HELP / "main.txt").write_text(screens["main"], encoding="utf-8", newline="\n")

    payload = {
        "cli": {
            "subcommands": subcommands,
            "top_level_defaults": {dest: getattr(action, "default", None) for dest, action in actions.items() if dest != "help"},
            "top_level_options": sorted(action.option_strings[0] for action in parser._actions if action.option_strings),
        },
        "commands": commands(),
        "help_topics": help_topics(),
        "bindings": bindings(),
        "tui_layout": layout_constants(),
        "protocols": {"web_worker": "chasm-web-debugger/1", "headless": "chasm-debugger/1"},
    }
    REFERENCE.mkdir(parents=True, exist_ok=True)
    (REFERENCE / "inventory.json").write_text(
        json.dumps(payload, indent=1, sort_keys=True) + "\n", encoding="utf-8", newline="\n"
    )
    print(f"wrote {REFERENCE / 'inventory.json'} ({len(payload['bindings'])} bindings, {len(payload['commands'])} command groups)")


if __name__ == "__main__":
    main()
