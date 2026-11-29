"""Record `doctor` for the Rust parity test.

Run with the debugger virtualenv:
    .venv/Scripts/python.exe tests/parity/gen_doctor_reference.py

Runs `python -m chasm_debugger doctor` under several environments and records the exit
code and output. Two lines are host-specific by construction and are normalised: `python`
(the interpreter; the native build has none) and nothing else. Writes reference/doctor.json.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
REFERENCE = Path(__file__).resolve().parent / "reference" / "doctor.json"

# Environments to compare: the machine as it is, a CHASM_SOLC override that runs, one that
# does not, and the override listing. None of them touches the network.
SOLC = Path.home() / ".solcx" / "solc-v0.8.28" / ("solc.exe" if os.name == "nt" else "solc")
CASES = {
    "default": {},
    "override_runs": {"CHASM_SOLC": str(SOLC)},
    "override_broken": {"CHASM_SOLC": str(ROOT / "does-not-exist" / "solc")},
    "overrides_listed": {"CHASM_NO_CACHE": "1"},
}


def normalise(text: str) -> str:
    """Replace the interpreter line, keeping every line ending as written."""
    lines = []
    for line in text.split("\n"):
        if line[2:].startswith("python "):
            ending = "\r" if line.endswith("\r") else ""
            line = line[:2] + "python     <interpreter>" + ending
        lines.append(line)
    return "\n".join(lines)


def main() -> None:
    records = {}
    for name, extra in CASES.items():
        env = {key: value for key, value in os.environ.items() if key not in {"CHASM_SOLC", "CHASM_NODE", "SOLCX_BINARY_PATH", "CHASM_NO_CACHE"}}
        env.update(extra)
        env["PYTHONIOENCODING"] = "utf-8"
        result = subprocess.run(
            [sys.executable, "-m", "chasm_debugger", "doctor"],
            capture_output=True,
            env=env,
            cwd=ROOT,
            check=False,
        )
        # Raw bytes: the line endings are part of what a pipe receives.
        stdout = result.stdout.decode("utf-8")
        records[name] = {"env": extra, "code": result.returncode, "stdout": normalise(stdout), "stderr": result.stderr.decode("utf-8")}
        print(f"{name}: exit {result.returncode}")
    REFERENCE.write_text(json.dumps(records, indent=1, sort_keys=True) + "\n", encoding="utf-8", newline="\n")
    print(f"wrote {REFERENCE}")


if __name__ == "__main__":
    main()
