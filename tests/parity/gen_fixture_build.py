"""Write a build-info for tests/contracts with the suite's pinned solc.

Run with the debugger virtualenv:
    .venv/Scripts/python.exe tests/parity/gen_fixture_build.py

The Rust parity tests load tests/parity/reference/bank-build-info.json, so both
frontends debug byte-identical code without the Rust tests needing a compiler.
"""

from __future__ import annotations

import json
from pathlib import Path

from chasm_debugger.compile import DEFAULT_SOLC_VERSION
from chasm_debugger.compile import solc
from chasm_debugger.compile.solc import _read_sources, ensure_solc

ROOT = Path(__file__).resolve().parents[2]
CONTRACTS = ROOT / "tests" / "contracts"
REFERENCE = Path(__file__).resolve().parent / "reference" / "bank-build-info.json"


def main() -> None:
    sources = _read_sources([str(CONTRACTS)])
    ensure_solc(DEFAULT_SOLC_VERSION)
    texts = {key: source.text for key, source in sources.items()}
    output = solc.compile_standard(texts, solc_version=DEFAULT_SOLC_VERSION)
    document = {
        "solcVersion": DEFAULT_SOLC_VERSION,
        "input": {
            "language": "Solidity",
            "sources": {key: {"content": text} for key, text in sorted(texts.items())},
            "settings": {"optimizer": {"enabled": False}},
        },
        "output": output,
    }
    REFERENCE.write_text(json.dumps(document, sort_keys=True, separators=(",", ":")) + "\n", encoding="utf-8", newline="\n")
    print(f"wrote {REFERENCE} ({len(output.get('contracts', {}))} sources)")


if __name__ == "__main__":
    main()
