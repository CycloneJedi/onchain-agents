"""TEST-ONLY harness. Sends prepared transactions with anvil's UNLOCKED dev accounts (eth_sendTransaction).
No private key is read, stored or printed. This file is not part of the server package."""
import json
import os
import urllib.request

PORT = int(os.environ.get("ONCHAIN_MCP_TEST_PORT", "8641"))
RPC = f"http://127.0.0.1:{PORT}"
HERE = os.path.dirname(os.path.abspath(__file__))
DEPLOYMENTS = os.path.join(os.path.dirname(os.path.dirname(HERE)), "local-chain", f"local-deployments-{PORT}.json")


def rpc(method, params=None):
    req = urllib.request.Request(RPC, data=json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params or []}).encode(),
                                 headers={"Content-Type": "application/json"})
    out = json.load(urllib.request.urlopen(req, timeout=30))
    if "error" in out:
        raise RuntimeError(out["error"])
    return out["result"]


def send_unsigned(tx):
    """Broadcast an unsigned tx dict from its `from` using the unlocked dev account. Returns the receipt."""
    h = rpc("eth_sendTransaction", [{"from": tx["from"], "to": tx["to"], "data": tx["data"], "value": tx.get("value", "0x0")}])
    for _ in range(100):
        r = rpc("eth_getTransactionReceipt", [h])
        if r:
            return r
    raise RuntimeError("no receipt")


def mine_blocks(n=1):
    rpc("anvil_mine", [hex(n)])


def increase_time(seconds):
    rpc("evm_increaseTime", [seconds])
    rpc("anvil_mine", ["0x1"])


def load_deployments():
    with open(DEPLOYMENTS) as f:
        return json.load(f)


def mint(token, to, amount):
    """TEST FIXTURE: mint local MockUSDC (open mint, local only) using the unlocked dev account."""
    data = "0x40c10f19" + to[2:].lower().rjust(64, "0") + hex(amount)[2:].rjust(64, "0")
    return send_unsigned({"from": to, "to": token, "data": data})
