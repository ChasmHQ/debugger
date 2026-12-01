"""Record `chasm mcp` (MCP over stdio) sessions for the Rust parity test.

Run with the debugger virtualenv:
    .venv/Scripts/python.exe tests/parity/gen_mcp_reference.py

Each case starts `python -m chasm_debugger mcp`, sends one JSON-RPC message at a time and
waits for its response before the next (the SDK answers tool calls concurrently, so a
pipelined client would race EOF). Notifications get no response. Every stdout line is
recorded verbatim. The Foundry target is tests/foundry_project, which needs no network
and is left untouched: CHASM_NO_CACHE turns off the build cache and the out/
artifacts, which the native build never writes. Writes reference/mcp.json.
"""

from __future__ import annotations

import json
import os
import queue
import subprocess
import sys
import threading
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
REFERENCE = Path(__file__).resolve().parent / "reference" / "mcp.json"
TEST = "tests/foundry_project/test/Token.t.sol"

INIT = {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "parity", "version": "0"}}


def call(name: str, **arguments) -> dict:
    return {"method": "tools/call", "params": {"name": name, "arguments": arguments}}


def handshake() -> list:
    return [{"method": "initialize", "params": INIT}, {"method": "notifications/initialized", "notify": True}]


CASES: list[tuple[str, list]] = [
    (
        "handshake and listing",
        [
            {"method": "initialize", "params": INIT},
            {"method": "notifications/initialized", "notify": True},
            {"method": "ping"},
            {"method": "tools/list"},
            {"method": "nope"},
            call("chasm_get_status"),
            call("chasm_read_stack"),
            call("chasm_no_such_tool"),
            call("chasm_step_opcodes", count="x"),
            call("chasm_delete_breakpoint"),
            call("chasm_set_provenance", enabled="maybe"),
        ],
    ),
    (
        "a foundry session",
        [
            *handshake(),
            call("chasm_start_session", target="tests/foundry_project/test/Missing.t.sol"),
            call("chasm_start_session", target=TEST, match="nothing"),
            call("chasm_start_session", target=TEST, match="testMintAsOwner"),
            call("chasm_step_lines", count=3),
            call("chasm_diff_since_last_stop"),
            call("chasm_read_memory", offset=64, words=4),
            call("chasm_read_stack", limit=2),
            call("chasm_read_storage"),
            call("chasm_read_storage", slots=[1, 7], decode=False),
            call("chasm_read_calldata", size=8),
            call("chasm_get_backtrace"),
            call("chasm_get_locals"),
            call("chasm_get_arguments"),
            call("chasm_disassemble", before=2, after=3),
            call("chasm_read_source", context=2),
            call("chasm_read_source", file="src/Nope.sol"),
            call("chasm_get_gas_profile", limit=3),
            call("chasm_get_logs"),
            call("chasm_evaluate", expression="amount * 3"),
            call("chasm_evaluate", expression="to"),
            call("chasm_evaluate", expression="bad("),
            call("chasm_set_breakpoint", location="src/Token.sol:14", condition="amount > 1"),
            call("chasm_set_breakpoint", location="*0x43", temporary=True),
            call("chasm_set_breakpoint", location="a b"),
            call("chasm_set_opcode_breakpoint", mnemonic="sload"),
            call("chasm_set_watchpoint", expression="owner", mode="read"),
            call("chasm_set_watchpoint", expression="owner", mode="sideways"),
            call("chasm_list_breakpoints"),
            call("chasm_delete_breakpoint", id=2),
            call("chasm_delete_breakpoint", id=42),
            call("chasm_set_stack_slot", index=0, value=7),
            call("chasm_write_memory", offset=256, hex_data="0xbeef"),
            call("chasm_write_memory", offset=0, hex_data="xyz"),
            call("chasm_write_storage", slot=9, value=3),
            call("chasm_set_gas", value=500000),
            call("chasm_set_pc", pc=1),
            call("chasm_command", line="info breakpoints"),
            call("chasm_command", line="p amount"),
            call("chasm_next_lines"),
            call("chasm_step_opcodes", count=4),
            call("chasm_finish_frame"),
            call("chasm_run_to", location="test/Token.t.sol:19"),
            call("chasm_run_to"),
            call("chasm_continue"),
            call("chasm_get_status"),
            call("chasm_continue"),
            call("chasm_read_stack"),
            call("chasm_find_bytes", pattern="0x5b"),
            call("chasm_find_bytes", pattern="5b", scope="calldata"),
            call("chasm_find_bytes", pattern="00", scope="memory", limit=3),
            call("chasm_find_bytes", pattern="zz"),
            call("chasm_find_bytes", pattern="00", scope="stack"),
            call("chasm_list_contracts"),
            call("chasm_list_functions"),
            call("chasm_list_functions", contract="Nope"),
            call("chasm_check_parity", reference_hex="0x6000"),
            call("chasm_check_parity", reference_hex="xyz"),
            call("chasm_set_provenance", enabled=True),
            call("chasm_step_opcodes", count=3),
            call("chasm_why_stack", index=0),
            call("chasm_why_stack", index=99),
            call("chasm_export_trace", limit=2),
            call("chasm_set_provenance", enabled=False),
            call("chasm_fork_info"),
            call("chasm_restart_session"),
            call("chasm_evaluate", expression='"[1]"'),
            call("chasm_evaluate", expression="true"),
            call("chasm_stop_session"),
            call("chasm_stop_session"),
        ],
    ),
    (
        "protocol and argument edges",
        [
            {"method": "tools/list"},
            {"method": "ping"},
            {"raw": "not json"},
            {"method": "initialize", "params": {"protocolVersion": "1999-01-01", "capabilities": {}, "clientInfo": {"name": "p", "version": "0"}}},
            {"method": "initialize", "params": {}},
            {"method": "tools/call", "params": {}},
            {"method": "tools/call", "params": {"name": 5}},
            {"method": "tools/call", "params": {"name": "chasm_get_status"}},
            {"method": "tools/call", "params": {"name": "chasm_get_status", "arguments": None}},
            {"method": "tools/call", "params": {"name": "chasm_get_status", "arguments": []}},
            {"method": "tools/call", "params": {"name": "chasm_get_status", "arguments": {"stack_top": "x", "extra": 1}}},
            {"method": "nope/notify", "notify": True},
            {"raw": '[{"jsonrpc":"2.0","id":99,"method":"ping"}]'},
            {"raw": '{"jsonrpc":"2.0","id":"s","method":"ping"}', "wait": True},
            {"raw": '{"jsonrpc":"1.0","id":98,"method":"ping"}'},
            {"raw": '{"jsonrpc":"2.0","id":null,"method":"ping"}'},
            {"method": "resources/list"},
            {"method": "resources/templates/list"},
            {"method": "resources/read", "params": {"uri": "x://y"}},
            {"method": "prompts/list"},
            {"method": "prompts/get", "params": {"name": "x"}},
            {"method": "completion/complete", "params": {"ref": {"type": "ref/prompt", "name": "x"}, "argument": {"name": "a", "value": "b"}}},
            {"method": "logging/setLevel", "params": {"level": "info"}},
            {"method": "notifications/cancelled", "params": {"requestId": 1}},
            call("chasm_read_storage", slots="[1, \"a\"]"),
            call("chasm_read_storage", slots="1"),
            call("chasm_read_storage", slots=5),
            call("chasm_run_to", pc="null", location=5),
            call("chasm_read_memory", offset="-5", words="[]"),
            call("chasm_step_opcodes", count=5.5),
            call("chasm_step_opcodes", count=1e19),
            call("chasm_step_opcodes", count="a" * 80),
            call("chasm_step_opcodes", count=list(range(1, 24))),
            call("chasm_step_opcodes", count={"k": 1}),
            call("chasm_step_opcodes", count="5__0"),
            call("chasm_evaluate", expression=5, keep="maybe"),
            call("chasm_evaluate", keep=0.5),
            call("chasm_set_provenance", enabled=2),
            call("chasm_set_provenance", enabled="OFF"),
            call("chasm_start_session", target="x", timeout="soon", args=["a", 1]),
            call("chasm_start_session", target="x", args='["a"]'),
            call("chasm_write_memory", offset=True, hex_data="'q\"\u00e9\n"),
            call("chasm_set_stack_slot", index="1", value="2"),
            call("chasm_step_opcodes", count="b" * 51),
            call("chasm_step_opcodes", count="c" * 55),
            call("chasm_step_opcodes", count="d" * 48),
            call("chasm_command", line="[1]"),
            call("chasm_command", line="{}"),
        ],
    ),
    (
        "replay and fork",
        [
            *handshake(),
            call("chasm_fork_info"),
            call("chasm_start_replay", offline="examples/mainnet/synthetic-replay.json"),
            call("chasm_fork_info"),
            call("chasm_step_opcodes"),
            call("chasm_write_storage", slot=0, value=9),
            call("chasm_restart_session", args=["x"]),
            call("chasm_restart_session"),
            call("chasm_continue"),
            call("chasm_get_status"),
            call("chasm_start_replay", offline="examples/web-debugger/source-replay.json", contracts="examples/web-debugger/build-info.json"),
            call("chasm_set_breakpoint", location="WorkshopVault.sol:13"),
            call("chasm_continue"),
            call("chasm_get_locals"),
            call("chasm_evaluate", expression="amount + 1"),
            call("chasm_fork_info"),
            call("chasm_continue"),
            call("chasm_start_replay"),
            call("chasm_start_replay", offline="does/not/exist.json"),
            call("chasm_start_replay", tx_hash="0x" + "02" * 32, rpc_env="CHASM_TEST_UNSET_ENV"),
            call("chasm_start_fork", block_number=199, rpc_env="CHASM_TEST_UNSET_ENV", to="0x" + "23" * 20, caller="0x" + "11" * 20),
            call("chasm_start_fork", block_number=199, rpc_env="CHASM_TEST_UNSET_ENV", to="0x" + "23" * 20, caller="0x" + "11" * 20, nonce=0, gas_price=2),
            call("chasm_start_fork", block_number=199, rpc_env="X", to="0x1", caller="0x2", nonce=0, gas_price=2),
            call("chasm_start_fork", block_number=199, rpc_env="X", to="0x" + "23" * 20, caller="0x" + "11" * 20, nonce=0, gas_price=2, gas=0),
            call("chasm_start_fork", block_number=199, rpc_env="X", to="0x" + "23" * 20, caller="0x" + "11" * 20, nonce=0, gas_price=2, value=-1),
            call("chasm_start_fork", block_number=199, rpc_env="X", to="0x" + "23" * 20, caller="0x" + "11" * 20, nonce=0, gas_price=2, data="0xz"),
            call("chasm_stop_session"),
        ],
    ),
    (
        "launch into the second test",
        [
            *handshake(),
            call("chasm_start_session", target=TEST, match="Prank"),
            call("chasm_continue"),
            call("chasm_continue"),
        ],
    ),
]


class Server:
    def __init__(self) -> None:
        self.process = subprocess.Popen(
            [sys.executable, "-m", "chasm_debugger", "mcp"],
            cwd=ROOT,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            # The native build never writes the build cache or forge-shaped artifacts;
            # CHASM_NO_CACHE gives Python the same behaviour (and keeps the fixture clean).
            env={**os.environ, "CHASM_NO_CACHE": "1"},
        )
        self.lines: queue.Queue[bytes] = queue.Queue()
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self) -> None:
        for line in self.process.stdout:
            self.lines.put(line)
        self.lines.put(b"")

    def send(self, line: str, wait: bool) -> bytes | None:
        self.process.stdin.write(line.encode() + b"\n")
        self.process.stdin.flush()
        return self.lines.get(timeout=300) if wait else None

    def close(self) -> int:
        self.process.stdin.close()
        rest = self.lines.get(timeout=60)
        assert rest == b"", rest
        return self.process.wait(timeout=60)


def main() -> None:
    records = []
    for name, messages in CASES:
        server = Server()
        exchanges = []
        next_id = 1
        for message in messages:
            if "raw" in message:
                # Lines the SDK drops without an answer, unless marked otherwise.
                answer = server.send(message["raw"], wait=message.get("wait", False))
                exchanges.append({"request": message["raw"], "response": None if answer is None else answer.decode("utf-8")})
                continue
            notify = message.get("notify", False)
            envelope = {"jsonrpc": "2.0"}
            if not notify:
                envelope["id"] = next_id
                next_id += 1
            envelope["method"] = message["method"]
            if "params" in message:
                envelope["params"] = message["params"]
            line = json.dumps(envelope)
            answer = server.send(line, wait=not notify)
            exchanges.append({"request": line, "response": None if answer is None else answer.decode("utf-8")})
        code = server.close()
        records.append({"name": name, "exchanges": exchanges, "code": code})
        print(f"{name:32} exit {code}  {len(exchanges)} messages")
    dirty = subprocess.run(["git", "status", "--short", "--", "tests/foundry_project"], capture_output=True, text=True, cwd=ROOT).stdout
    if dirty.strip():
        raise SystemExit(f"the server left files behind:\n{dirty}")
    REFERENCE.write_text(json.dumps({"cases": records}, indent=1, sort_keys=True, ensure_ascii=False) + "\n", encoding="utf-8", newline="\n")
    print(f"wrote {REFERENCE}")


if __name__ == "__main__":
    main()
