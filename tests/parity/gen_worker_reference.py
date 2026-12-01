"""Record `chasm-web-debugger/1` worker sessions for the Rust parity test.

Run with the debugger virtualenv:
    .venv/Scripts/python.exe tests/parity/gen_worker_reference.py

Each case starts `python -m chasm_debugger.web_service`, writes its request lines, and
records every stdout byte the worker answers with, plus the exit code. Only Foundry mode
is recorded: it runs on tests/foundry_project with the pinned, installed solc, writes
nothing into the project and needs no network. Target paths are relative, so no host
path reaches a response. Writes reference/worker.json.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
REFERENCE = Path(__file__).resolve().parent / "reference" / "worker.json"
TEST = "tests/foundry_project/test/Token.t.sol"


def req(method: str, **params) -> dict:
    return {"method": method, "params": params}


def start(**extra) -> dict:
    return req("start", mode="foundry", target_path=TEST, **extra)


CASES: list[tuple[str, list]] = [
    (
        "validation before a session",
        [
            req("hello"),
            req("snapshot"),
            req("nope"),
            req("start"),
            req("start", mode="local"),
            req("start", mode="moon"),
            req("start", mode="foundry", target_path="tests/foundry_project/src/Token.sol.txt"),
            req("start", mode="foundry", target_path=TEST, extra=1),
            req("start", mode="foundry", target_path=TEST, pause_at_entry="yes"),
            req("start", mode="foundry", target_path=TEST, breakpoints=["a"] * 33),
            req("start", mode="foundry", target_path=TEST, breakpoints=["  "]),
            req("start", mode="foundry", target_path="tests/foundry_project/test/Missing.t.sol"),
            req("start", mode="foundry", target_path=TEST, match="nothing"),
            req("start", mode="offline"),
            req("start", mode="offline", capture_path="x.json", tx_hash="0x" + "00" * 32),
            req("start", mode="replay", rpc_env="http://example"),
            req("start", mode="fork", rpc_env="RPC"),
            "not json",
            '{"id": "dup", "id": "x", "method": "hello", "params": {}}',
            '{"id": "n", "method": "hello", "params": {"a": NaN}}',
            '{"id": "k", "method": "hello"}',
            '{"id": 5, "method": "hello", "params": {}}',
            '{"id": "m", "method": 5, "params": {}}',
            "[]",
            req("shutdown"),
            req("hello"),
        ],
    ),
    (
        "stepping through one test",
        [
            start(match="testMintAsOwner"),
            req("navigate", action="step_line", count=3),
            req("navigate", action="next_line"),
            req("navigate", action="step_opcode", count=5),
            req("navigate", action="finish"),
            req("navigate", action="continue", count=2),
            req("navigate", action="finish", location="x"),
            req("navigate", action="restart"),
            req("navigate", action="fly"),
            req("navigate", action="step_opcode", count=1001),
            req("snapshot", memoryOffset="64", storageSlots=["1", "5"], sourceStart=3, aroundPc="100"),
            req("snapshot", storageSlots=[1]),
            req("snapshot", bogus=1),
            req("navigate", action="continue"),
            req("snapshot"),
            req("navigate", action="continue"),
            req("navigate", action="step_line"),
            req("shutdown"),
        ],
    ),
    (
        "run_to, breakpoints and both tests",
        [
            start(),
            req("navigate", action="run_to", location="src/Token.sol:14"),
            req("navigate", action="run_to", location="Nope.sol:3"),
            req("navigate", action="run_to", location="*0x10"),
            req("breakpoint", action="add", location="src/Token.sol:13", condition="amount > 0"),
            req("breakpoint", action="add", location="*0x43"),
            req("breakpoint", action="add", location="Token.mint"),
            req("breakpoint", action="add", location="what ever"),
            req("breakpoint", action="add", location="Nope.sol:1"),
            req("breakpoint", action="opcode", opcode="sstore"),
            req("breakpoint", action="opcode", opcode="SS-TORE"),
            req("breakpoint", action="watch", expression="owner"),
            req("breakpoint", action="watch", expression="nothing_here"),
            req("breakpoint", action="list"),
            req("breakpoint", action="delete", id="3"),
            req("breakpoint", action="delete", id=99),
            req("breakpoint", action="list", extra=1),
            req("navigate", action="continue"),
            req("navigate", action="continue"),
            req("navigate", action="continue"),
            req("navigate", action="continue"),
            req("navigate", action="continue"),
            req("navigate", action="continue"),
            req("shutdown"),
        ],
    ),
    (
        "evaluate, mutate and command",
        [
            start(match="testMintAsOwner"),
            req("navigate", action="step_line", count=3),
            req("evaluate", expression="amount"),
            req("evaluate", expression="to"),
            req("evaluate", expression="amount * 2 + 1", keep=True),
            req("evaluate", expression="msg.sender == owner"),
            req("evaluate", expression="nope("),
            req("evaluate", expression="amount", keep="yes"),
            req("mutate", target="stack", index="0", value="0x2a"),
            req("mutate", target="memory", offset="128", value="0xdeadbeef"),
            req("mutate", target="memory", offset="0", value="0xabc"),
            req("mutate", target="storage", key="0x5", value="7"),
            req("mutate", target="gas", value="1000000"),
            req("mutate", target="variable", name="amount", value="55"),
            req("mutate", target="variable", name="a b", value="1"),
            req("mutate", target="pc", value="0x1"),
            req("mutate", target="pc", value="zz"),
            req("command", text="asm mstore(0x100, 1)"),
            req("command", text="add(1, 2)"),
            req("command", text="vm.warp(77)"),
            req("command", text="vm.ffi(1)"),
            req("command", text="info locals"),
            req("command", text="   "),
            req("export_capture"),
            req("navigate", action="continue"),
            req("shutdown"),
        ],
    ),
    (
        "launch breakpoints without the entry pause",
        [
            start(match="testMintAsOwner", pause_at_entry=False, breakpoints=["src/Token.sol:14", "Nope.sol:2", "*zz"]),
            req("navigate", action="continue"),
            req("shutdown"),
        ],
    ),
    (
        "runs to the end without stopping",
        [
            start(match="testMintPrankRevertsForNonOwner", pause_at_entry=False),
            req("snapshot"),
            req("navigate", action="continue"),
            req("shutdown"),
        ],
    ),
    (
        "offline capture, raw bytecode",
        [
            req("start", mode="offline", capture_path="examples/mainnet/synthetic-replay.json"),
            req("mutate", target="storage", key="0", value=str((1 << 255) + 7)),
            req("snapshot", memoryOffset="32", storageSlots=["0", "1"]),
            req("evaluate", expression="1"),
            req("navigate", action="step_line"),
            req("navigate", action="step_opcode"),
            req("export_capture"),
            req("navigate", action="restart"),
            req("navigate", action="continue"),
            req("navigate", action="restart"),
            req("command", text="vm.warp(5)"),
            req("command", text="add(2, 3)"),
            req("shutdown"),
        ],
    ),
    (
        "offline capture with build-info",
        [
            req("start", mode="offline", capture_path="examples/web-debugger/source-replay.json", build_info_path="examples/web-debugger/build-info.json"),
            req("breakpoint", action="add", location="WorkshopVault.sol:13"),
            req("navigate", action="continue"),
            req("evaluate", expression="amount * 2"),
            req("mutate", target="variable", name="amount", value="7"),
            req("navigate", action="next_line"),
            req("navigate", action="finish"),
            req("export_capture"),
            req("navigate", action="continue"),
            req("navigate", action="restart"),
            req("shutdown"),
        ],
    ),
    (
        "offline refusals",
        [
            req("start", mode="offline", capture_path="does/not/exist.json"),
            req("start", mode="offline", capture_path="tests/foundry_project/foundry.toml"),
            req("start", mode="replay", tx_hash="0x" + "02" * 32, rpc_env="CHASM_TEST_UNSET_ENV"),
            req("start", mode="fork", block_number=199, rpc_env="CHASM_TEST_UNSET_ENV", to="0x" + "23" * 20, caller="0x" + "11" * 20, nonce=0, gas_price="2"),
            req("shutdown"),
        ],
    ),
    (
        "eof ends the worker",
        [
            start(match="testMintAsOwner"),
            req("navigate", action="next_line"),
        ],
    ),
]


def encode(index: int, request) -> str:
    if isinstance(request, str):
        return request
    return json.dumps({"id": str(index + 1), **request})


def main() -> None:
    records = []
    for name, requests in CASES:
        lines = [encode(index, request) for index, request in enumerate(requests)]
        stdin = "".join(line + "\n" for line in lines)
        result = subprocess.run(
            [sys.executable, "-m", "chasm_debugger.web_service"],
            input=stdin.encode(),
            capture_output=True,
            cwd=ROOT,
            timeout=600,
            check=False,
        )
        records.append({"name": name, "stdin": stdin, "code": result.returncode, "stdout": result.stdout.decode("utf-8")})
        print(f"{name:45} exit {result.returncode}  {result.stdout.count(b'\n')} responses")
    dirty = subprocess.run(["git", "status", "--short", "--", "tests/foundry_project"], capture_output=True, text=True, cwd=ROOT).stdout
    if dirty.strip():
        raise SystemExit(f"the worker left files behind:\n{dirty}")
    REFERENCE.write_text(json.dumps({"cases": records}, indent=1, sort_keys=True) + "\n", encoding="utf-8", newline="\n")
    print(f"wrote {REFERENCE}")


if __name__ == "__main__":
    main()
