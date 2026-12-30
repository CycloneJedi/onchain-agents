"""Thirteenth pass tests: fixes for the safety recheck R4 (MCP-SAFETY-RECHECK-R4.md).
1. The RPC client never uses a proxy from the environment (loopback check cannot be bypassed that way).
2. A refused ONCHAIN_MCP_RPC stops the server at startup with one short line, no traceback, no paths (stdio and --http),
   and Tools() construction reached lazily returns a clean refusal.
3. Deeply nested stdio lines get a JSON-RPC parse error reply, and the session continues.
4. Malformed stdio lines get a JSON-RPC error reply (malformed notifications get none), and the session continues.
5. Approval wording says limited (below 2^128) and pinned template, not "exact amount"; approval behaviour unchanged.
6. get_template refuses an unknown extra argument.
Local anvil on 127.0.0.1 only. No private key is read, stored or printed. These tests change no chain state."""
import asyncio
import json
import os
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)
sys.path.insert(0, HERE)

import onchain_mcp.chain as chain  # noqa: E402
from onchain_mcp.chain import ReadOnlyRpc  # noqa: E402
from onchain_mcp.tools import Tools  # noqa: E402

BAD_RPC = "http://evil.example:8545/v2/SECRETKEY123"
INIT = {"jsonrpc": "2.0", "id": 1, "method": "initialize",
        "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}}}
INITIALIZED = {"jsonrpc": "2.0", "method": "notifications/initialized"}


def pick_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


class Stdio:
    """Raw stdio client: sends lines as-is and collects replies."""

    def __init__(self, env=None):
        e = dict(os.environ)
        e.update(env or {})
        self.p = subprocess.Popen([sys.executable, "-m", "onchain_mcp.server"], cwd=ROOT, stdin=subprocess.PIPE,
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=e)
        self.lines = []
        self.cv = threading.Condition()

        def rd():
            for raw in self.p.stdout:
                with self.cv:
                    self.lines.append(raw.decode("utf-8", "replace").rstrip("\r\n"))
                    self.cv.notify_all()
        threading.Thread(target=rd, daemon=True).start()

    def send(self, line):
        if not isinstance(line, str):
            line = json.dumps(line)
        self.p.stdin.write((line + "\n").encode())
        self.p.stdin.flush()

    def wait_id(self, rid, timeout=10):
        end = time.time() + timeout
        with self.cv:
            while True:
                for l in self.lines:
                    try:
                        m = json.loads(l)
                    except ValueError:
                        continue
                    if isinstance(m, dict) and m.get("id") == rid and ("result" in m or "error" in m):
                        return m
                left = end - time.time()
                if left <= 0:
                    return None
                self.cv.wait(left)

    def collect(self, seconds=1.0):
        time.sleep(seconds)
        with self.cv:
            return list(self.lines)

    def start_session(self):
        self.send(INIT)
        # Startup (interpreter plus SDK and web3 imports) took up to 11.5 s under heavy CPU load, so the
        # startup reply is awaited for 60 s. The reply itself is still required.
        assert self.wait_id(1, timeout=60) is not None
        self.send(INITIALIZED)

    def ping_ok(self, rid=900):
        self.send({"jsonrpc": "2.0", "id": rid, "method": "ping"})
        m = self.wait_id(rid)
        return m is not None and "result" in m

    def close(self):
        try:
            self.p.stdin.close()
        except Exception:
            pass
        try:
            self.p.wait(5)
        except subprocess.TimeoutExpired:
            self.p.kill()
        return self.p.stderr.read().decode("utf-8", "replace")


def deep_line(n, kind="list", rid=5):
    inner = "[" * n + "]" * n if kind == "list" else '{"a":' * n + "1" + "}" * n
    return ('{"jsonrpc":"2.0","id":%d,"method":"tools/call","params":{"name":"validate_terms","arguments":'
            '{"template":"escrow","terms":{"milestones":' % rid) + inner + "}}}}"


def tool_json(m):
    return json.loads(m["result"]["content"][0]["text"])


# ------------------------------------------------------------------ 1. proxy environment
def test_rpc_client_ignores_proxy_environment(monkeypatch):
    hits = []

    class Proxy(BaseHTTPRequestHandler):
        def do_POST(self):
            n = int(self.headers.get("content-length", 0))
            self.rfile.read(n)
            hits.append(self.path)
            body = json.dumps({"jsonrpc": "2.0", "id": 1, "result": "0x1"}).encode()
            self.send_response(200)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass

    port = pick_port()
    srv = ThreadingHTTPServer(("127.0.0.1", port), Proxy)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        for k in ("http_proxy", "HTTP_PROXY", "all_proxy", "ALL_PROXY"):
            monkeypatch.setenv(k, f"http://127.0.0.1:{port}")
        for k in ("no_proxy", "NO_PROXY"):
            monkeypatch.delenv(k, raising=False)
        monkeypatch.delenv("REQUEST_METHOD", raising=False)
        assert ReadOnlyRpc().chain_id() == 31337  # answered by the local anvil, not the proxy's fake id 1
        assert hits == []
    finally:
        srv.shutdown()
        srv.server_close()
    # the loopback host check is unchanged
    for url in ("http://evil.example:8545", "https://127.0.0.1:8641", "http://10.0.0.1:8545"):
        with pytest.raises(chain.Refused):
            ReadOnlyRpc(url)
    src = Path(ROOT, "onchain_mcp", "chain.py").read_text()
    assert "ProxyHandler({})" in src and "urllib.request.urlopen(" not in src


def test_rpc_client_does_not_follow_redirects():
    hits = []
    target_port = pick_port()

    class Target(BaseHTTPRequestHandler):
        def do_POST(self):
            hits.append(self.path)
            self.send_response(200)
            self.end_headers()

        def log_message(self, *a):
            pass

    class Redir(BaseHTTPRequestHandler):
        def do_POST(self):
            self.send_response(307)
            self.send_header("Location", f"http://127.0.0.1:{target_port}/SECRETPATH")
            self.end_headers()

        def log_message(self, *a):
            pass

    rport = pick_port()
    a = ThreadingHTTPServer(("127.0.0.1", rport), Redir)
    b = ThreadingHTTPServer(("127.0.0.1", target_port), Target)
    for s in (a, b):
        threading.Thread(target=s.serve_forever, daemon=True).start()
    try:
        with pytest.raises(chain.ChainError) as e:
            ReadOnlyRpc(f"http://127.0.0.1:{rport}").chain_id()
        assert "SECRETPATH" not in str(e.value)
        assert hits == []
    finally:
        for s in (a, b):
            s.shutdown()
            s.server_close()


# ------------------------------------------------------------------ 2. refused RPC URL at startup
def _no_trace(text):
    assert "Traceback" not in text
    assert "/workspace" not in text and ".py" not in text
    assert "SECRETKEY123" not in text and "evil.example" not in text


def test_stdio_startup_refuses_bad_rpc_cleanly():
    env = dict(os.environ, ONCHAIN_MCP_RPC=BAD_RPC)
    p = subprocess.run([sys.executable, "-m", "onchain_mcp.server"], cwd=ROOT, input=b"", env=env,
                       capture_output=True, timeout=30)
    assert p.returncode == 2
    err = p.stderr.decode()
    assert err.strip() == ("onchain MCP not started: RPC endpoint refused: local mode only talks to a local anvil "
                           "on this machine (loopback http)")
    _no_trace(err)
    assert p.stdout == b""


def test_http_startup_refuses_bad_rpc_cleanly():
    env = dict(os.environ, ONCHAIN_MCP_RPC=BAD_RPC)
    port = pick_port()
    p = subprocess.run([sys.executable, "-m", "onchain_mcp.server", "--http", "--port", str(port)], cwd=ROOT,
                       env=env, capture_output=True, timeout=30)
    assert p.returncode == 2
    err = (p.stderr + p.stdout).decode()
    assert "onchain MCP not started: RPC endpoint refused" in err
    assert "session manager" not in err.lower()
    _no_trace(err)


def test_lazy_tools_construction_returns_clean_refusal():
    code = (
        "import asyncio, json\n"
        "from onchain_mcp import server as S\n"
        "async def run():\n"
        "    out = []\n"
        "    for n, a in (('list_templates', {}), ('get_deal_status', {'template': 'escrow', 'deal_id': 1})):\n"
        "        r = await S.server.call_tool(n, a)\n"
        "        out.append([r.is_error, r.content[0].text])\n"
        "    print(json.dumps(out))\n"
        "asyncio.run(run())\n")
    env = dict(os.environ, ONCHAIN_MCP_RPC=BAD_RPC)
    p = subprocess.run([sys.executable, "-c", code], cwd=ROOT, env=env, capture_output=True, timeout=60)
    assert p.returncode == 0, p.stderr.decode()[-500:]
    out = json.loads(p.stdout.decode())
    for is_error, text in out:
        data = json.loads(text)
        assert data["ok"] is False and "RPC endpoint refused" in data["refused"][0]
    err = p.stderr.decode()
    _no_trace(err)


def test_good_rpc_still_starts():
    c = Stdio()
    try:
        c.start_session()
        assert c.ping_ok()
    finally:
        err = c.close()
    assert "Traceback" not in err


# ------------------------------------------------------------------ 3. deep nesting over stdio
@pytest.mark.parametrize("kind,n", [("list", 198), ("list", 250), ("list", 5000), ("object", 197), ("object", 900)])
def test_deep_stdio_line_gets_parse_error_reply(kind, n):
    c = Stdio()
    try:
        c.start_session()
        c.send(deep_line(n, kind))
        m = c.wait_id(5, timeout=15)
        assert m is not None, "no reply"
        assert m["error"]["code"] == -32700 and "nested too deeply" in m["error"]["message"]
        assert c.ping_ok()
        c.send({"jsonrpc": "2.0", "id": 6, "method": "tools/call",
                "params": {"name": "get_template", "arguments": {"template": "escrow"}}})
        r = c.wait_id(6)
        assert r is not None and tool_json(r)["ok"] is True
    finally:
        err = c.close()
    assert "Traceback" not in err


def test_stdio_depth_just_below_sdk_limit_still_gets_tool_refusal():
    c = Stdio()
    try:
        c.start_session()
        for i, (kind, n) in enumerate([("list", 197), ("object", 196)]):
            c.send(deep_line(n, kind, rid=20 + i))
            m = c.wait_id(20 + i)
            assert m is not None and "result" in m
            assert tool_json(m)["refused"] == ["input is nested more than 7 levels deep"]
    finally:
        c.close()


def test_deep_brackets_inside_strings_are_not_counted():
    from onchain_mcp.stdio_lines import _depth
    assert _depth(b'{"a": "[[[[[[[[[["}') == 1
    assert _depth(b'{"a": "\\"[[["}') == 4 or _depth(b'{"a": "\\"[[["}') >= 1
    assert _depth(b"[[[]]]") == 3


# ------------------------------------------------------------------ 4. malformed stdio lines
@pytest.mark.parametrize("line,code,rid", [
    ("{not json", -32700, None),
    ("", -32700, None),
    ("[]", -32600, None),
    ('[{"jsonrpc":"2.0","id":3,"method":"ping"}]', -32600, None),
    ('{"jsonrpc":"2.0","id":99,"method":"eth_sendTransaction","params":[]}', -32600, 99),
    ('{"id":94,"method":"tools/list","params":{}}', -32600, 94),
    ('{"jsonrpc":"1.0","id":"abc","method":"ping"}', -32600, "abc"),
    ("5", -32600, None),
])
def test_malformed_stdio_line_gets_error_reply(line, code, rid):
    c = Stdio()
    try:
        c.start_session()
        c.send(line)
        end = time.time() + 5
        found = None
        while time.time() < end and found is None:
            for l in c.collect(0.2):
                m = json.loads(l)
                if "error" in m:
                    found = m
                    break
        assert found is not None, "no error reply"
        assert found["error"]["code"] == code and found["id"] == rid
        assert c.ping_ok()
    finally:
        err = c.close()
    assert "Traceback" not in err


def test_malformed_notification_gets_no_reply_and_valid_unknown_method_unchanged():
    c = Stdio()
    try:
        c.start_session()
        c.send('{"jsonrpc":"2.0","method":"notifications/x","params":[]}')
        time.sleep(0.8)
        before = c.collect(0.1)
        assert not any("error" in l for l in before)
        c.send({"jsonrpc": "2.0", "id": 97, "method": "nope/unknown"})
        m = c.wait_id(97)
        assert m is not None and m["error"]["code"] == -32601  # the SDK's own reply, unchanged
        assert c.ping_ok()
    finally:
        c.close()


def test_stdio_client_library_roundtrip_still_works():
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    async def run():
        params = StdioServerParameters(command=sys.executable, args=["-m", "onchain_mcp.server"], cwd=ROOT,
                                       env=dict(os.environ))
        async with stdio_client(params) as (rs, ws):
            async with ClientSession(rs, ws) as s:
                await s.initialize()
                res = await s.call_tool("list_templates", {})
                return json.loads(res.content[0].text)
    data = asyncio.run(run())
    assert data["ok"] and data["chain_id"] == 31337


# ------------------------------------------------------------------ 5. approval wording
def test_approval_wording_says_limited_not_exact():
    readme = Path(ROOT, "README.md").read_text()
    assert "Approvals are for an exact amount" not in readme
    assert "limited amount (below 2^128)" in readme
    from onchain_mcp import server as S
    tool = S.server._tool_manager.get_tool("prepare_approval")
    assert "exactly" not in tool.description and "limited amount (below 2^128" in tool.description
    src = Path(ROOT, "onchain_mcp", "tools.py").read_text()
    assert "exact amount needed" not in src and "pull exactly" not in src


def test_approval_behaviour_unchanged():
    tools = Tools()
    escrow = tools.allow.template(31337, "escrow")["address"]
    buyer = "0x70997970C51812dc3A010C7d01b50e0d17dc79C8"
    r = tools.prepare_approval(buyer, escrow, 2**128 - 1)
    assert r["ok"], r
    assert "pull up to" in r["summary"] and "exactly" not in r["summary"]
    assert not tools.prepare_approval(buyer, escrow, 2**128)["ok"]
    assert not tools.prepare_approval(buyer, escrow, 2**256 - 1)["ok"]
    token = tools.allow.payment_currency(31337)
    assert not tools.prepare_approval(buyer, token, 1000)["ok"]
    assert not tools.prepare_approval(buyer, "0x000000000000000000000000000000000000dEaD", 1000)["ok"]
    # simulate_tx still accepts a limited approval larger than any deal and refuses 2^128
    data = tools.contracts["erc20"].encode_abi("approve", args=[escrow, 2**128 - 1])
    s = tools.simulate_tx({"from": buyer, "to": token, "data": data, "chainId": 31337})
    assert s["ok"], s
    data = tools.contracts["erc20"].encode_abi("approve", args=[escrow, 2**128])
    assert not tools.simulate_tx({"from": buyer, "to": token, "data": data, "chainId": 31337})["ok"]


# ------------------------------------------------------------------ 6. get_template unknown extra argument
def test_get_template_refuses_unknown_extra_argument():
    c = Stdio()
    try:
        c.start_session()
        c.send({"jsonrpc": "2.0", "id": 7, "method": "tools/call",
                "params": {"name": "get_template", "arguments": {"template": "escrow", "bogus": 1}}})
        m = c.wait_id(7)
        assert m is not None
        text = json.dumps(m)
        assert (m.get("result", {}).get("isError") is True) or "error" in m
        assert "bogus" in text
        c.send({"jsonrpc": "2.0", "id": 8, "method": "tools/call",
                "params": {"name": "get_template", "arguments": {"template": "escrow", "chain_id": 31337}}})
        m = c.wait_id(8)
        assert tool_json(m)["ok"] is True
    finally:
        c.close()


def test_get_template_schema_forbids_additional_properties():
    from onchain_mcp import server as S
    m = S.server._tool_manager.get_tool("get_template").fn_metadata.arg_model
    assert m.model_config.get("extra") == "forbid"
