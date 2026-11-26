"""Record the CLI's parse-level behaviour for the Rust parity test.

Run with the debugger virtualenv:
    .venv/Scripts/python.exe tests/parity/gen_cli_reference.py

Each case runs `python -m chasm_debugger <args>` and records exit code, stdout and
stderr. Only cases that finish in the parser are recorded: help screens, an unknown
command, missing required arguments, an unknown flag. The `--help` screens already live
under reference/help/; this pins the error lines and exit codes around them.
Writes reference/cli.json.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

REFERENCE = Path(__file__).resolve().parent / "reference" / "cli.json"

CASES = [
    [],
    ["--help"],
    ["-h"],
    ["bogus"],
    ["run"],
    ["compile"],
    ["doctor", "extra"],
    ["run", "--nope", "x"],
    ["mcp", "extra"],
    ["replay", "--offline"],
    ["fork"],
    ["run", "--help"],
    ["compile", "-h"],
    ["doctor", "--help"],
    ["mcp", "--help"],
    ["replay", "--help"],
    ["fork", "--help"],
]


def main() -> None:
    records = []
    for args in CASES:
        result = subprocess.run(
            [sys.executable, "-m", "chasm_debugger", *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            env={**os.environ, "PYTHONIOENCODING": "utf-8", "COLUMNS": "100"},
            check=False,
        )
        blocks = [block for block in result.stdout.split("\n\nusage: ") if block]
        records.append(
            {
                "args": args,
                "code": result.returncode,
                "stdout": result.stdout,
                "stderr": result.stderr,
                "stdout_blocks": blocks,
            }
        )
        print(f"{args!s:28} exit={result.returncode} stdout={len(result.stdout):5} stderr={result.stderr.splitlines()[:1]}")
    REFERENCE.write_text(json.dumps({"cases": records}, indent=1, sort_keys=True) + "\n", encoding="utf-8", newline="\n")
    print(f"wrote {REFERENCE}")


if __name__ == "__main__":
    main()
