"""A synthetic Ethereum mainnet RPC for the fork gates (not historical evidence).

Serves the metadata and state reads the replay of `tests/test_fork.py`'s two-transaction
block needs: prefix PUSH0 PUSH0 REVERT (21004 gas), target STOP (21000 gas). It binds to
127.0.0.1 port 0, so the OS picks a free port, and it answers only these methods.

    python tests/parity/fork_fixture.py   # prints the URL, serves until stdin closes
"""

from __future__ import annotations

import copy
import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from test_fork import PARENT_HASH, TARGET_HASH, fake_rpc_result, metadata_fixture  # noqa: E402
from test_fork_native import STOP_ADDRESS, synthetic_reference  # noqa: E402

STATE_METHODS = {"eth_getBalance", "eth_getTransactionCount", "eth_getCode", "eth_getStorageAt"}
# A synthetic caller for the fork gate: PUSH0 x5, PUSH20 <STOP_ADDRESS>, GAS, CALL, STOP.
# Its nested CALL is what makes callee-entry pauses visible in the gas profile.
CALLER_CONTRACT = "0x" + "45" * 20
CALLER_CODE = "0x5f5f5f5f5f73" + STOP_ADDRESS[2:] + "5af100"


def state() -> dict:
    data = metadata_fixture()
    data["block"]["transactions"][1]["to"] = STOP_ADDRESS
    data["receipts"][TARGET_HASH]["to"] = STOP_ADDRESS
    # A fork anchors on a full block (its context and transaction count are retained),
    # so the parent carries the same header fields the target block does.
    parent = data["parent"]
    for key in ("miner", "gasLimit", "baseFeePerGas", "mixHash", "excessBlobGas", "blobGasUsed", "parentBeaconBlockRoot"):
        parent.setdefault(key, data["block"][key])
    parent.setdefault("gasUsed", "0x0")
    parent.setdefault("transactions", [])
    data["grandparent"] = {"number": "0xc6", "hash": parent["parentHash"], "parentHash": "0x" + "ee" * 32, "timestamp": hex(int(parent["timestamp"], 16) - 12)}
    return data


def serve() -> tuple[ThreadingHTTPServer, list]:
    chain = state()
    _, witness = synthetic_reference()
    witness["accounts"][CALLER_CONTRACT] = {"balance": "0x0", "nonce": 1, "code": CALLER_CODE}
    recorded: list = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_POST(self):
            payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            recorded.append(payload["method"])
            method, params = payload["method"], payload["params"]
            try:
                if method in STATE_METHODS:
                    if params[-1] != {"blockHash": PARENT_HASH, "requireCanonical": True}:
                        raise ValueError("state read not pinned to the parent block")
                    account = witness["accounts"].get(params[0], {"balance": "0x0", "nonce": 0, "code": "0x"})
                    result = {
                        "eth_getBalance": account["balance"],
                        "eth_getTransactionCount": hex(account["nonce"]),
                        "eth_getCode": account["code"],
                        "eth_getStorageAt": "0x" + "00" * 32,
                    }[method]
                elif method == "eth_getBlockByHash" and params[0] == chain["grandparent"]["hash"]:
                    result = copy.deepcopy(chain["grandparent"])
                elif method == "eth_getBlockByNumber" and params[0] == chain["grandparent"]["number"]:
                    result = copy.deepcopy(chain["grandparent"])
                else:
                    result = copy.deepcopy(fake_rpc_result(chain, method, params))
                reply = {"jsonrpc": "2.0", "id": payload["id"], "result": result}
            except Exception:
                reply = {"jsonrpc": "2.0", "id": payload.get("id"), "error": {"code": -32000, "message": "fixture error"}}
            raw = json.dumps(reply).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, recorded


if __name__ == "__main__":
    server, _ = serve()
    print(f"http://127.0.0.1:{server.server_port}", flush=True)
    sys.stdin.read()
    server.shutdown()
