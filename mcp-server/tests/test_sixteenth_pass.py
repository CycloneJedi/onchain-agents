"""Sixteenth pass tests: a slow request must still get its reply when the client closes stdin right away.

The fifteenth pass held the SDK's stdin EOF until output was quiet for 1 s. A request that took longer than
1 s to answer, with no other output in that time, could still lose its reply. The server now tracks forwarded
requests that have an id and holds the EOF until each has a reply on stdout, within the existing bounds.

The slow request is made with a local loopback proxy in front of the local anvil that delays each RPC answer.
Every wait has a timeout. Local anvil on 127.0.0.1 only. No private key is read, stored or printed."""
import json
import os
import socket
import subprocess
import sys
import time

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)
sys.path.insert(0, HERE)

from test_fifteenth_pass import INIT, INITIALIZED, PING, enc, run, check_full, burst  # noqa: E402

CHAIN_PORT = int(os.environ.get("ONCHAIN_MCP_TEST_PORT", "8641"))  # the local chain in use
DEPLOYMENTS = os.path.join(os.path.dirname(ROOT), "local-chain", "local-deployments-%d.json" % CHAIN_PORT)

PROXY = r'''
import http.server, urllib.request, os, sys, time
DELAY = float(os.environ.get("DELAY", "2.5"))
opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
class H(http.server.BaseHTTPRequestHandler):
    def do_POST(self):
        body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
        req = urllib.request.Request("http://127.0.0.1:" + os.environ.get("CHAIN_PORT", "8641"), data=body, headers={"Content-Type": "application/json"})
        try:
            resp = opener.open(req, timeout=30).read()
        except Exception:
            resp = b"{}"
        time.sleep(DELAY)
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(resp)))
        self.end_headers()
        self.wfile.write(resp)
    def log_message(self, *a):
        pass
http.server.ThreadingHTTPServer(("127.0.0.1", int(sys.argv[1])), H).serve_forever()
'''


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


class AnvilUp(Exception):
    pass


@pytest.fixture(scope="module")
def slow_rpc():
    try:
        c = socket.create_connection(("127.0.0.1", CHAIN_PORT), timeout=2)
        c.close()
    except OSError:
        pytest.skip("local anvil on 127.0.0.1:%d is not running" % CHAIN_PORT)
    port = free_port()
    p = subprocess.Popen([sys.executable, "-c", PROXY, str(port)], env=dict(os.environ, DELAY="2.5", CHAIN_PORT=str(CHAIN_PORT)))
    for _ in range(50):
        try:
            socket.create_connection(("127.0.0.1", port), timeout=0.2).close()
            break
        except OSError:
            time.sleep(0.1)
    yield port
    p.kill()
    p.wait(timeout=10)


def slow_call_session(port, rid=50, ping=True):
    call = {"jsonrpc": "2.0", "id": rid, "method": "tools/call",
            "params": {"name": "list_templates", "arguments": {}}}
    data = enc(INIT) + enc(INITIALIZED) + enc(call) + (enc(PING) if ping else b"")
    env = dict(os.environ, ONCHAIN_MCP_RPC="http://127.0.0.1:%d" % port,
               ONCHAIN_MCP_LOCAL_DEPLOYMENTS=DEPLOYMENTS)
    p = subprocess.Popen([sys.executable, "-m", "onchain_mcp.server"], cwd=ROOT, stdin=subprocess.PIPE,
                         stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env)
    t0 = time.time()
    try:
        out, err = p.communicate(data, timeout=60)
    except subprocess.TimeoutExpired:
        p.kill()
        out, err = p.communicate(timeout=10)
        raise AssertionError("server hung")
    ids = []
    for l in out.split(b"\n"):
        if l.strip():
            ids.append(json.loads(l).get("id"))
    return ids, p.returncode, time.time() - t0, err.decode("utf-8", "replace")


def test_slow_request_reply_kept_after_immediate_stdin_close(slow_rpc):
    for _ in range(3):
        ids, rc, secs, err = slow_call_session(slow_rpc)
        assert 50 in ids, (ids, err)
        assert 999 in ids and 1 in ids
        assert rc == 0


def test_slow_request_with_string_id_reply_kept(slow_rpc):
    ids, rc, secs, err = slow_call_session(slow_rpc, rid="slow-1")
    assert "slow-1" in ids, (ids, err)
    assert rc == 0


def test_slow_request_alone_reply_kept(slow_rpc):
    ids, rc, secs, err = slow_call_session(slow_rpc, ping=False)
    assert 50 in ids, (ids, err)
    assert rc == 0


def test_exit_is_prompt_when_nothing_is_outstanding():
    p = subprocess.Popen([sys.executable, "-m", "onchain_mcp.server"], cwd=ROOT, stdin=subprocess.PIPE,
                         stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    data = enc(INIT) + enc(INITIALIZED) + enc(PING)
    t0 = time.time()
    try:
        out, err = p.communicate(data, timeout=20)
    except subprocess.TimeoutExpired:
        p.kill()
        p.communicate(timeout=10)
        raise AssertionError("server did not exit")
    secs = time.time() - t0
    ids = [json.loads(l).get("id") for l in out.split(b"\n") if l.strip()]
    assert 999 in ids and 1 in ids
    assert p.returncode == 0
    assert secs < 2.2, "exit took %.2f s" % secs


def test_slow_reader_immediate_close_still_complete():
    for _ in range(3):
        check_full(run(burst(40), slow=True))


def test_batches_are_not_supported_and_get_an_error_reply():
    batch = json.dumps([{"jsonrpc": "2.0", "id": 70, "method": "ping"}]).encode() + b"\n"
    p = subprocess.Popen([sys.executable, "-m", "onchain_mcp.server"], cwd=ROOT, stdin=subprocess.PIPE,
                         stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        out, err = p.communicate(enc(INIT) + enc(INITIALIZED) + batch + enc(PING), timeout=20)
    except subprocess.TimeoutExpired:
        p.kill()
        p.communicate(timeout=10)
        raise AssertionError("server hung")
    msgs = [json.loads(l) for l in out.split(b"\n") if l.strip()]
    assert any(m.get("id") is None and m.get("error", {}).get("code") == -32600 for m in msgs), msgs
    assert any(m.get("id") == 999 for m in msgs)
