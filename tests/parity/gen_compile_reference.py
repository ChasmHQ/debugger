"""Record `compile` for the Rust parity test.

Run with the debugger virtualenv:
    .venv/Scripts/python.exe tests/parity/gen_compile_reference.py

Runs `python -m chasm_debugger compile --no-cache --no-install ...` over the fixtures and
records exit code, stdout and stderr as raw bytes (line endings are part of the output).
`--no-cache` keeps the fixtures clean: no build cache, no out/ artifacts. The native build
never caches or installs, so these flags are the behaviour both sides share.
Writes reference/compile.json.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
REFERENCE = Path(__file__).resolve().parent / "reference" / "compile.json"

CASES = [
    ["tests/contracts"],
    ["--solc", "0.8.28", "tests/contracts"],
    ["tests/foundry_project"],
    ["tests/foundry_project/src/Token.sol"],
    ["tests/foundry_project/test/Token.t.sol"],
    ["tests/foundry_solo"],
    ["tests/fixtures"],
    ["does/not/exist"],
]


def main() -> None:
    records = []
    for case in CASES:
        args = ["compile", "--no-cache", "--no-install", *case]
        result = subprocess.run(
            [sys.executable, "-m", "chasm_debugger", *args],
            capture_output=True,
            env={**os.environ, "PYTHONIOENCODING": "utf-8", "COLUMNS": "100"},
            cwd=ROOT,
            check=False,
        )
        records.append(
            {
                "args": args,
                "code": result.returncode,
                "stdout": result.stdout.decode("utf-8"),
                "stderr": result.stderr.decode("utf-8"),
            }
        )
        print(f"{' '.join(case):45} exit {result.returncode}")
    fixtures = ["tests/contracts", "tests/foundry_project", "tests/foundry_solo", "tests/fixtures"]
    dirty = subprocess.run(["git", "status", "--short", "--", *fixtures], capture_output=True, text=True, cwd=ROOT).stdout
    if dirty.strip():
        raise SystemExit(f"compile left files behind:\n{dirty}")
    REFERENCE.write_text(json.dumps({"cases": records}, indent=1, sort_keys=True) + "\n", encoding="utf-8", newline="\n")
    print(f"wrote {REFERENCE}")


if __name__ == "__main__":
    main()
