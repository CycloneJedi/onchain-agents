#!/usr/bin/env python3
"""Start the HTTP server in Base Sepolia mode and call list_templates plus a prepare_create_deal dry run."""
import json
import os
import subprocess
import sys
import time
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PORT = int(os.environ.get("ONCHAIN_MCP_SMOKE_PORT", "18080"))
FROM = "0x70997970C51812dc3A010C7d01b50e0d17dc79C8"
PROVIDER = "0x3C44CdDdB6a900fa2b585dd299e03d12FA4293BC"


def post(body):
    req = urllib.request.Request(
        f"http://127.0.0.1:{PORT}/mcp",
        data=json.dumps(body).encode(),
        headers={
            "content-type": "application/json",
            "accept": "application/json, text/event-stream",
            "x-client-id": "smoke",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=60) as r:
        return json.load(r)


def wait_health():
    for _ in range(80):
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{PORT}/health", timeout=2) as r:
                if r.status == 200:
                    return
        except Exception:
            time.sleep(0.25)
    raise SystemExit("HTTP server did not become ready")


def tool_result(payload):
    result = payload.get("result") or {}
    if "structuredContent" in result:
        sc = result["structuredContent"]
        return sc.get("result", sc)
    content = result.get("content") or []
    if content and content[0].get("text"):
        return json.loads(content[0]["text"])
    return result


def run_once():
    env = dict(os.environ)
    env["ONCHAIN_MCP_NETWORK"] = "base-sepolia"
    env.pop("ONCHAIN_MCP_RPC", None)
    env.setdefault("ONCHAIN_MCP_RPC_CROSSCHECK", "1")
    proc = subprocess.Popen(
        [sys.executable, "-m", "onchain_mcp.server", "--http", "--port", str(PORT)],
        cwd=ROOT, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
    )
    try:
        wait_health()
        init = post({
            "jsonrpc": "2.0", "id": 1, "method": "initialize",
            "params": {"protocolVersion": "2025-06-18", "capabilities": {},
                       "clientInfo": {"name": "smoke", "version": "1"}},
        })
        listed = post({
            "jsonrpc": "2.0", "id": 2, "method": "tools/call",
            "params": {"name": "list_templates", "arguments": {}},
        })
        templates = tool_result(listed)
        deadline = int(time.time()) + 3 * 86400
        prepared = post({
            "jsonrpc": "2.0", "id": 3, "method": "tools/call",
            "params": {"name": "prepare_create_deal", "arguments": {
                "template": "escrow",
                "from_address": FROM,
                "terms": {
                    "buyer": FROM,
                    "provider": PROVIDER,
                    "price": 100000000,
                    "terms_doc_hash": "0x" + "11" * 32,
                    "spec_hash": "0x" + "22" * 32,
                    "delivery_deadline": deadline,
                },
            }},
        })
        prep = tool_result(prepared)
        out = {
            "initialize_ok": "result" in init,
            "list_templates": templates,
            "prepare_create_deal": prep,
        }
        print(json.dumps(out, indent=2))
        if not templates.get("ok"):
            raise SystemExit("list_templates failed")
        if templates.get("chain_id") != 84532:
            raise SystemExit("list_templates did not use chain 84532")
        if not prep.get("ok"):
            raise SystemExit("prepare_create_deal dry run failed")
        tx = prep.get("unsigned_transaction") or {}
        if tx.get("signed") is True or prep.get("signed") is True:
            raise SystemExit("prepare_create_deal returned a signed transaction")
        chain = tx.get("chainId")
        chain_n = int(chain, 16) if isinstance(chain, str) and str(chain).startswith("0x") else int(chain)
        if chain_n != 84532:
            raise SystemExit("prepared tx is not on chain 84532")
    finally:
        proc.terminate()
        try:
            proc.wait(10)
        except subprocess.TimeoutExpired:
            proc.kill()


def main():
    try:
        run_once()
    except Exception as first:
        print("smoke attempt failed, retrying once:", first, file=sys.stderr)
        time.sleep(2)
        run_once()


if __name__ == "__main__":
    main()
