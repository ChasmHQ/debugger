"""Record `chasm replay` / `chasm fork` for the Rust parity test.

Run with the debugger virtualenv:
    .venv/Scripts/python.exe tests/parity/gen_mainnet_reference.py

Offline cases replay the committed synthetic captures. Online cases talk to the
synthetic RPC in `fork_fixture.py`, which the Rust test starts the same way: it binds
127.0.0.1 port 0, so the URL differs per run and only reaches the process through the
`CHASM_TEST_RPC` environment variable (the commands name the variable, never the URL).
A `--capture` case writes under target/mainnet-gate and records the file's bytes.
Writes reference/mainnet.json.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
REFERENCE = Path(__file__).resolve().parent / "reference" / "mainnet.json"
RAW = "examples/mainnet/synthetic-replay.json"
SOURCE = "examples/web-debugger/source-replay.json"
BUILD_INFO = "examples/web-debugger/build-info.json"
TARGET = "0x" + "02" * 32
STOP = "0x" + "23" * 20
CALLER = "0x" + "11" * 20
BEACON = "0x000f3df6d732807ef1319fb7b8bb8522d0beac02"

CASES: list[dict] = [
    {"name": "raw offline replay", "args": ["replay", "--console", "--offline", RAW], "stdin": "bt\nstepi\ninfo frame\ncontinue\nquit\n"},
    {
        "name": "source-mapped offline replay",
        "args": ["replay", "--console", "--offline", SOURCE, "-c", BUILD_INFO],
        "stdin": "bt\nnext\nnext\ninfo locals\np amount\nstep\nbt\nfinish\ninfo frame\nx/4x 0x40\ninfo storage\ncontinue\nreset\nbt\nrun 1\nquit\n",
    },
    {
        "name": "mutation and divergence",
        "args": ["replay", "--console", "--offline", SOURCE, "-c", BUILD_INFO],
        "stdin": "break WorkshopVault.sol:13\ncontinue\ninfo locals\nset var amount = 5\ninfo locals\nset $gas = 100000\nvm.warp(1)\ninfo frame\np total\nrwatch total\ncontinue\nreset\ncontinue\nquit\n",
    },
    {"name": "offline with a hash", "args": ["replay", "--console", "--offline", RAW, TARGET], "stdin": ""},
    {"name": "missing capture", "args": ["replay", "--console", "--offline", "does/not/exist.json"], "stdin": ""},
    {"name": "not a capture", "args": ["replay", "--console", "--offline", "tests/foundry_project/foundry.toml"], "stdin": ""},
    {"name": "replay without a hash", "args": ["replay", "--console"], "stdin": ""},
    {"name": "replay without rpc env", "args": ["replay", "--console", TARGET], "stdin": ""},
    {"name": "replay with an unset env", "args": ["replay", "--console", "--rpc-env", "CHASM_TEST_UNSET", TARGET], "stdin": ""},
    {"name": "fork without a driver", "args": ["fork", "--console", "--block", "199"], "stdin": ""},
    {"name": "fork with a bad address", "args": ["fork", "--console", "--block", "199", "--to", "0x1", "--from", "0x2"], "stdin": ""},
    {"name": "fork without a price", "args": ["fork", "--console", "--block", "199", "--to", STOP, "--from", CALLER], "stdin": ""},
    {"name": "fork with bad data", "args": ["fork", "--console", "--block", "199", "--to", STOP, "--from", CALLER, "--nonce", "0", "--gas-price", "1", "--data", "0xabc"], "stdin": ""},
    {"name": "online replay", "args": ["replay", "--console", "--rpc-env", "CHASM_TEST_RPC", TARGET], "stdin": "stepi\ninfo frame\ncontinue\nquit\n", "rpc": True},
    {"name": "online replay with capture", "args": ["replay", "--console", "--rpc-env", "CHASM_TEST_RPC", TARGET, "--capture", "{tmp}/capture.json"], "stdin": "quit\n", "rpc": True, "capture": "capture.json"},
    {"name": "capture already exists", "args": ["replay", "--console", "--rpc-env", "CHASM_TEST_RPC", TARGET, "--capture", "{tmp}/exists.json"], "stdin": "quit\n", "rpc": True, "existing": "exists.json"},
    {
        "name": "online fork",
        "args": ["fork", "--console", "--rpc-env", "CHASM_TEST_RPC", "--block", "0xc7", "--to", BEACON, "--from", CALLER, "--nonce", "0", "--gas-price", "2", "--gas", "50000", "--data", "0x" + "ab" * 32],
        "stdin": "bt\nasm timestamp()\nasm number()\nasm basefee()\nasm coinbase()\nasm chainid()\nstepi\nstepi\ninfo frame\nx/1x 0\ncontinue\nquit\n",
        "rpc": True,
    },
    {
        "name": "fork with a nested call",
        "args": ["fork", "--console", "--rpc-env", "CHASM_TEST_RPC", "--block", "0xc7", "--to", "0x" + "45" * 20, "--from", CALLER, "--nonce", "0", "--gas-price", "2", "--gas", "60000"],
        "stdin": "break *0x1c\ncontinue\ninfo gas\nbt\nfinish\nreset\nstepi 7\nbt\nnext\ninfo gas\ncontinue\nquit\n",
        "rpc": True,
    },
    {
        "name": "entry stop with breakpoints set",
        "args": ["replay", "--console", "--offline", SOURCE, "-c", BUILD_INFO, "-x", "break WorkshopVault.sol:13", "-x", "break *0x2b3"],
        "stdin": "bt\ncontinue\ncontinue\ninfo breakpoints\nquit\n",
    },
    {"name": "fork on a missing block", "args": ["fork", "--console", "--rpc-env", "CHASM_TEST_RPC", "--block", "5", "--to", STOP, "--from", CALLER, "--nonce", "0", "--gas-price", "2"], "stdin": "", "rpc": True},
    {"name": "replay of an unknown hash", "args": ["replay", "--console", "--rpc-env", "CHASM_TEST_RPC", "0x" + "09" * 32], "stdin": "", "rpc": True},
]


SCRATCH = "target/mainnet-gate"


def run_case(case: dict, url: str | None) -> dict:
    """Run one case. Files a case writes live under a fixed relative scratch directory,
    so paths in the output (which Rich may wrap) are the same on every host."""
    scratch = ROOT / SCRATCH
    if scratch.exists():
        for item in scratch.iterdir():
            item.unlink()
    scratch.mkdir(parents=True, exist_ok=True)
    if case.get("existing"):
        (scratch / case["existing"]).write_text("{}", encoding="utf-8")
    args = [arg.replace("{tmp}", SCRATCH) for arg in case["args"]]
    env = {key: value for key, value in os.environ.items() if not key.startswith("CHASM_TEST")}
    env.update(PYTHONIOENCODING="utf-8", COLUMNS="100")
    if url:
        env["CHASM_TEST_RPC"] = url
    result = subprocess.run([sys.executable, "-m", "chasm_debugger", *args], input=case["stdin"].encode(), capture_output=True, env=env, cwd=ROOT, timeout=300, check=False)
    record = {**case, "code": result.returncode, "stdout": result.stdout.decode("utf-8"), "stderr": result.stderr.decode("utf-8")}
    if case.get("capture"):
        record["capture_bytes"] = (scratch / case["capture"]).read_text(encoding="utf-8")
    if url:
        record["stdout"] = record["stdout"].replace(url, "<URL>")
    return record


def main() -> None:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from fork_fixture import serve

    server, _ = serve()
    url = f"http://127.0.0.1:{server.server_port}"
    try:
        records = []
        for case in CASES:
            record = run_case(case, url if case.get("rpc") else None)
            records.append(record)
            print(f"{case['name']:34} exit {record['code']}  {len(record['stdout'])} bytes")
    finally:
        server.shutdown()
    REFERENCE.write_text(json.dumps({"cases": records}, indent=1, sort_keys=True, ensure_ascii=False) + "\n", encoding="utf-8", newline="\n")
    print(f"wrote {REFERENCE}")


if __name__ == "__main__":
    main()
