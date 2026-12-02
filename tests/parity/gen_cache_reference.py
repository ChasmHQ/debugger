"""Record the build cache and out/ artifacts for the Rust parity test.

Run with the debugger virtualenv:
    .venv/Scripts/python.exe tests/parity/gen_cache_reference.py

Copies tests/foundry_project to target/cache-gate/<name> (the fixture itself stays
clean) and runs a sequence of `compile --no-install` steps there: a cold build, a hit,
an edit that rebuilds one source partially, `--force`, `--no-cache`, a removed out/
directory, `CHASM_NO_CACHE`, and a corrupt unit. After every step it records exit code,
stdout and stderr, every file under cache/ and out/ (artifacts as bytes, units as their
decoded JSON, index.json with each `created` timestamp replaced by its rank). Writes
reference/cache.json.
"""

from __future__ import annotations

import gzip
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
REFERENCE = Path(__file__).resolve().parent / "reference" / "cache.json"
SCRATCH = ROOT / "target" / "cache-gate" / "python"

# (label, extra args, environment additions, action before the run)
STEPS = [
    ("cold build", [], {}, None),
    ("cache hit", [], {}, None),
    ("edit the test", [], {}, ("append", "test/Token.t.sol", "\n// edited\n")),
    ("force", ["--force"], {}, None),
    ("no cache", ["--no-cache"], {}, ("append", "src/Token.sol", "\n// edited\n")),
    ("out removed", [], {}, ("rmtree", "out", None)),
    ("env off", [], {"CHASM_NO_CACHE": "1"}, ("append", "src/Token.sol", "\n// again\n")),
    ("corrupt unit", [], {}, ("corrupt", None, None)),
    ("hit after repair", [], {}, None),
    # Vm.sol is imported by Test.sol, which the test imports: 3 of 5 sources, a partial.
    ("edit a library", [], {}, ("append", "lib/forge-std/src/Vm.sol", "\n// edited\n")),
    # console.sol and Vm.sol together dirty 4 of 5: past the limit, a full build.
    ("edit two libraries", [], {}, ("append2", "lib/forge-std/src/console.sol", "lib/forge-std/src/Vm.sol")),
    # A new file shifts solc's source ids, so no unit can be merged; it also shares a
    # basename and a contract name with src/Token.sol, so its artifact gets a suffix.
    ("new source", [], {}, ("write", "src/extra/Token.sol", "// SPDX-License-Identifier: MIT\npragma solidity ^0.8.20;\n\ncontract Token {\n    uint256 public x;\n}\n")),
    ("edit after new source", [], {}, ("append", "src/extra/Token.sol", "\n// edited\n")),
]


def snapshot(project: Path) -> dict:
    files = {}
    for base in ("cache", "out"):
        for path in sorted((project / base).rglob("*")) if (project / base).exists() else []:
            if not path.is_file():
                continue
            key = path.relative_to(project).as_posix()
            raw = path.read_bytes()
            if key.endswith(".json.gz"):
                try:
                    files[key] = {"unit": json.loads(gzip.decompress(raw))}
                except Exception:
                    files[key] = {"corrupt": raw.hex()}
            elif key.endswith("index.json"):
                index = json.loads(raw)
                stamps = sorted(meta["created"] for meta in index.get("units", {}).values())
                text = re.sub(rb'"created": [0-9.e+-]+', lambda m: b'"created": T%d' % stamps.index(float(m.group(0).split(b": ")[1])), raw)
                files[key] = {"index": text.decode("utf-8")}
            else:
                files[key] = {"text": raw.decode("utf-8")}
    return files


def corrupt_newest(project: Path) -> None:
    index = json.loads((project / "cache/chasm/index.json").read_text())
    newest = max(index["units"], key=lambda name: index["units"][name]["created"])
    (project / f"cache/chasm/{newest}.json.gz").write_bytes(b"not gzip")


def main() -> None:
    shutil.rmtree(SCRATCH, ignore_errors=True)
    shutil.copytree(ROOT / "tests" / "foundry_project", SCRATCH)
    steps = []
    for label, args, env, action in STEPS:
        if action is not None:
            kind, path, text = action
            if kind == "append":
                with open(SCRATCH / path, "a", encoding="utf-8", newline="\n") as fh:
                    fh.write(text)
            elif kind == "append2":
                for name in (path, text):
                    with open(SCRATCH / name, "a", encoding="utf-8", newline="\n") as fh:
                        fh.write("\n// both\n")
            elif kind == "write":
                (SCRATCH / path).parent.mkdir(parents=True, exist_ok=True)
                (SCRATCH / path).write_bytes(text.encode("utf-8"))
            elif kind == "rmtree":
                shutil.rmtree(SCRATCH / path)
            elif kind == "corrupt":
                corrupt_newest(SCRATCH)
        argv = ["compile", "--no-install", *args, str(SCRATCH.relative_to(ROOT))]
        environment = {k: v for k, v in os.environ.items() if k not in ("CHASM_NO_CACHE", "CHASM_SOLC")}
        result = subprocess.run(
            [sys.executable, "-m", "chasm_debugger", *argv],
            capture_output=True,
            env={**environment, "PYTHONIOENCODING": "utf-8", "COLUMNS": "100", **env},
            cwd=ROOT,
            check=False,
        )
        steps.append(
            {
                "label": label,
                "args": args,
                "env": env,
                "action": list(action) if action else None,
                "code": result.returncode,
                "stdout": result.stdout.decode("utf-8").replace(str(SCRATCH.relative_to(ROOT)), "<project>"),
                "stderr": result.stderr.decode("utf-8"),
                "files": snapshot(SCRATCH),
            }
        )
        print(f"{label:18} exit {result.returncode}  {result.stdout.decode().splitlines()[0] if result.stdout else ''}")
    REFERENCE.write_text(json.dumps({"steps": steps}, indent=1, sort_keys=True) + "\n", encoding="utf-8", newline="\n")
    print(f"wrote {REFERENCE}")


if __name__ == "__main__":
    main()
