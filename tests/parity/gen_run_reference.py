"""Record `run --console <test>.sol` transcripts for the Rust parity test.

Run with the debugger virtualenv:
    .venv/Scripts/python.exe tests/parity/gen_run_reference.py

Each case runs `python -m chasm_debugger run --console --no-install --no-cache ...` on
tests/foundry_project (forge-std is vendored there, so nothing is installed) with a fixed
stdin command script, and records exit code, stdout and stderr as raw bytes. The only
host-specific value is the project's absolute path in the opening line, replaced by
`<ROOT>` on both sides. Writes reference/run.json.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
REFERENCE = Path(__file__).resolve().parent / "reference" / "run.json"
TEST = "tests/foundry_project/test/Token.t.sol"
PROJECT = str(ROOT / "tests" / "foundry_project")

COMMON = ["run", "--console", "--no-install", "--no-cache"]

CASES = [
    {
        "name": "continue across two tests",
        "args": [TEST],
        "stdin": "bt\ninfo locals\nnext\np bob\ncontinue\nbt\ncontinue\nquit\n",
    },
    {
        "name": "step, finish and info",
        "args": [TEST],
        "stdin": "step\nstep\nbt\nfinish\ninfo frame\ninfo breakpoints\nx/4x $sp\nlist\nquit\n",
    },
    {
        "name": "exec commands run before the banner",
        "args": ["-x", "info breakpoints", "-x", "p 1 + 2", TEST],
        "stdin": "next\nquit\n",
    },
    {
        "name": "match one test",
        "args": ["-m", "Prank", TEST],
        "stdin": "next\nnext\nnext\ncontinue\nquit\n",
    },
    {
        "name": "match contract",
        "args": ["--match-contract", "Token", "-m", "Owner", TEST],
        "stdin": "continue\n",
    },
    {
        "name": "no test matched",
        "args": ["-m", "nope", TEST],
        "stdin": "",
    },
    {
        "name": "blank line repeats and eof quits",
        "args": [TEST],
        "stdin": "next\n\n\n",
    },
    {
        "name": "stray option after the script",
        "args": [TEST, "--console"],
        "stdin": "quit\n",
    },
    {
        "name": "missing script",
        "args": ["tests/foundry_project/test/Nope.t.sol"],
        "stdin": "",
    },
]


def normalise(text: str) -> str:
    return text.replace(PROJECT, "<ROOT>")


def main() -> None:
    records = []
    for case in CASES:
        args = COMMON + case["args"]
        result = subprocess.run(
            [sys.executable, "-m", "chasm_debugger", *args],
            input=case["stdin"].encode(),
            capture_output=True,
            env={**os.environ, "PYTHONIOENCODING": "utf-8", "COLUMNS": "100"},
            cwd=ROOT,
            timeout=300,
            check=False,
        )
        records.append(
            {
                "name": case["name"],
                "args": args,
                "stdin": case["stdin"],
                "code": result.returncode,
                "stdout": normalise(result.stdout.decode("utf-8")),
                "stderr": normalise(result.stderr.decode("utf-8")),
            }
        )
        print(f"{case['name']:42} exit {result.returncode}  {len(result.stdout)} bytes")
    fixtures = ["tests/foundry_project"]
    dirty = subprocess.run(["git", "status", "--short", "--", *fixtures], capture_output=True, text=True, cwd=ROOT).stdout
    if dirty.strip():
        raise SystemExit(f"run left files behind:\n{dirty}")
    REFERENCE.write_text(json.dumps({"cases": records, "project": "<ROOT>"}, indent=1, sort_keys=True) + "\n", encoding="utf-8", newline="\n")
    print(f"wrote {REFERENCE}")


if __name__ == "__main__":
    main()
