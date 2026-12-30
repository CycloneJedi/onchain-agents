"""Seventeenth pass tests: a cancelled request must not hold the exit after stdin closes.

The SDK sends no reply for a request the client cancelled with notifications/cancelled. The sixteenth-pass
tracking kept such a request outstanding, so the server waited for the 120 s bound before exiting. A forwarded
cancellation now clears the request it names. Requests that are not cancelled are still waited for.

Slow requests use a local loopback proxy in front of the local chain in use (ONCHAIN_MCP_TEST_PORT).
Every wait has a timeout. No private key is read, stored or printed."""
import json
import os
import subprocess
import sys
import threading
import time

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)
sys.path.insert(0, HERE)

from test_fifteenth_pass import INIT, INITIALIZED, PING, enc, run, check_full, burst  # noqa: E402
from test_sixteenth_pass import slow_rpc, DEPLOYMENTS, slow_call_session  # noqa: E402,F401


def cancel(rid):
    return enc({"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": rid}})


def session(port, lines, limit=90):  # was 40: under heavy CPU load a healthy exit took up to 17.7 s
    """Send lines, close stdin after 0.5 s, wait for exit up to limit. Returns (ids, seconds from close, exited)."""
    env = dict(os.environ)
    if port is not None:
        env["ONCHAIN_MCP_RPC"] = "http://127.0.0.1:%d" % port
        env["ONCHAIN_MCP_LOCAL_DEPLOYMENTS"] = DEPLOYMENTS
    p = subprocess.Popen([sys.executable, "-m", "onchain_mcp.server"], cwd=ROOT, stdin=subprocess.PIPE,
                         stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env)
    out = bytearray()

    def rd():
        while True:
            b = p.stdout.read1(65536)
            if not b:
                break
            out.extend(b)
    threading.Thread(target=rd, daemon=True).start()
    p.stdin.write(b"".join(lines))
    p.stdin.flush()
    time.sleep(0.5)
    p.stdin.close()
    p.stdin = None
    t0 = time.time()
    exited = True
    try:
        p.wait(timeout=limit)
    except subprocess.TimeoutExpired:
        exited = False
        p.kill()
        p.wait(timeout=10)
    secs = time.time() - t0
    time.sleep(0.2)
    ids = [json.loads(l).get("id") for l in bytes(out).split(b"\n") if l.strip()]
    return ids, secs, exited


CALL = {"jsonrpc": "2.0", "id": 50, "method": "tools/call",
        "params": {"name": "list_templates", "arguments": {}}}


def test_cancelled_slow_request_does_not_hold_exit(slow_rpc):
    ids, secs, exited = session(slow_rpc, [enc(INIT), enc(INITIALIZED), enc(CALL), cancel(50)])
    assert exited, "server did not exit"
    assert secs < 60, "exit took %.1f s after stdin close" % secs


def test_cancelled_request_with_string_id_does_not_hold_exit(slow_rpc):
    ids, secs, exited = session(slow_rpc, [enc(INIT), enc(INITIALIZED), enc(dict(CALL, id="c-1")), cancel("c-1")])
    assert exited and secs < 60, "exit took %.1f s" % secs


def test_cancel_for_unknown_id_is_harmless_and_slow_reply_kept(slow_rpc):
    ids, secs, exited = session(slow_rpc, [enc(INIT), enc(INITIALIZED), enc(CALL), cancel(12345), enc(PING)])
    assert exited
    assert 50 in ids, ids
    assert 999 in ids


def test_cancel_after_reply_is_harmless(slow_rpc):
    lines = [enc(INIT), enc(INITIALIZED), enc(PING), cancel(999), enc(CALL)]
    ids, secs, exited = session(slow_rpc, lines)
    assert exited
    assert 999 in ids and 50 in ids, ids


def test_uncancelled_slow_request_reply_still_kept(slow_rpc):
    ids, rc, secs, err = slow_call_session(slow_rpc)
    assert 50 in ids and 999 in ids, (ids, err)
    assert rc == 0


def test_slow_reader_immediate_close_still_complete():
    check_full(run(burst(40), slow=True))
