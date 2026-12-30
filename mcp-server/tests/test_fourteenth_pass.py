"""Fourteenth pass tests: fixes for the thirteenth-pass review (MCP-THIRTEENTH-REVIEW.md).
1. Medium: error replies for rejected stdio lines must never land inside an SDK response line, even when the
   client reads stdout slowly and the stdout pipe fills. All stdout output goes through one serialized writer.
2. Low: invalid lines longer than 4 MiB (MAX_LINE_BYTES) get a JSON-RPC error reply instead of silence.
3. Normal stdio traffic, trailing output at shutdown, and the MCP client library roundtrip still work.
4. Stray prints still miss the protocol wire (the SDK's diversion of fd 1 to stderr is kept).
Local anvil on 127.0.0.1 only. No private key is read, stored or printed. These tests change no chain state."""
import asyncio
import json
import os
import subprocess
import sys
import threading
import time

import pytest
import select

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)
sys.path.insert(0, HERE)

INIT = {"jsonrpc": "2.0", "id": 1, "method": "initialize",
        "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}}}
INITIALIZED = {"jsonrpc": "2.0", "method": "notifications/initialized"}
TOOLS_LIST = {"jsonrpc": "2.0", "id": 50, "method": "tools/list", "params": {}}


def enc(obj):
    return (json.dumps(obj) + "\n").encode()


def start():
    return subprocess.Popen([sys.executable, "-m", "onchain_mcp.server"], cwd=ROOT, stdin=subprocess.PIPE,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE)


def read_some(stream, n, timeout):
    """Read up to n bytes, waiting at most timeout seconds. Returns None on timeout, b'' on EOF."""
    r, _, _ = select.select([stream], [], [], max(0.0, timeout))
    if not r:
        return None
    return stream.read1(n)


def finish(p, timeout=15):
    """Close stdin, wait for exit with a timeout, kill if needed. Returns (stdout rest, stderr, rc, hung)."""
    try:
        p.stdin.close()
    except Exception:
        pass
    p.stdin = None  # already closed; communicate() must not flush it again
    hung = False
    try:
        out, err = p.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        p.kill()
        out, err = p.communicate(timeout=10)
        hung = True
    return out, err, p.returncode, hung


def split_lines(out):
    good, bad = [], []
    for l in out.split(b"\n"):
        if not l.strip():
            continue
        try:
            good.append(json.loads(l))
        except ValueError:
            bad.append(l)
    return good, bad


def slow_reader_run(n=40, pause=3.0, rsleep=0.02, chunk=3000, deadline=90):
    """Like the reviewer's probe4: burst of large responses mixed with rejected lines, client reads late and slowly."""
    data = enc(INIT) + enc(INITIALIZED)
    for i in range(n):
        data += enc(dict(TOOLS_LIST, id=100 + i)) + b"garbage %d\n[]\n" % i
    data += enc({"jsonrpc": "2.0", "id": 999, "method": "ping"})
    p = start()
    out = bytearray()

    def writer():
        try:
            p.stdin.write(data)
            p.stdin.flush()
        except Exception:
            pass
    threading.Thread(target=writer, daemon=True).start()
    time.sleep(pause)
    hung = False
    end = time.time() + deadline
    # read until every expected reply arrived or the deadline; keep stdin open so no reply is lost at shutdown
    want = 2 + 3 * n  # initialize, n tools/list, 2n error replies, ping
    while True:
        left = end - time.time()
        if left <= 0:
            hung = True
            break
        b = read_some(p.stdout, chunk, min(left, 5.0))
        if b is None:
            continue
        if not b:
            break
        out.extend(b)
        good, _ = split_lines(bytes(out))
        if len(good) >= want and bytes(out).endswith(b"\n"):
            break
        time.sleep(rsleep)
    rest, err_b, rc, hung2 = finish(p)
    out.extend(rest)
    hung = hung or hung2
    err = err_b.decode("utf-8", "replace")
    good, bad = split_lines(bytes(out))
    ids = [m.get("id") for m in good if isinstance(m, dict)]
    return {"rc": p.returncode, "hung": hung, "out": bytes(out), "bad": bad, "ids": ids, "err": err}


# ------------------------------------------------------------------ 1. slow reader, no torn lines
@pytest.mark.parametrize("rsleep", [0.0, 0.02])
def test_slow_stdout_reader_never_sees_torn_lines(rsleep):
    r = slow_reader_run(n=40, rsleep=rsleep)
    assert r["bad"] == [], f"{len(r['bad'])} torn lines, first: {r['bad'][0][:160]!r}"
    assert not r["hung"], r["err"]
    tl = [i for i in r["ids"] if isinstance(i, int) and 100 <= i < 140]
    assert sorted(tl) == list(range(100, 140))
    assert sum(1 for i in r["ids"] if i is None) == 80
    assert 999 in r["ids"]
    assert r["out"].endswith(b"\n")
    assert r["rc"] == 0
    assert "Traceback" not in r["err"]


def test_error_replies_are_whole_lines_under_backpressure_repeated():
    for _ in range(2):
        r = slow_reader_run(n=20, pause=2.0, rsleep=0.05, chunk=1000)
        assert r["bad"] == []
        assert len([i for i in r["ids"] if isinstance(i, int) and 100 <= i < 120]) == 20


# ------------------------------------------------------------------ 2. oversized invalid lines
def run_lines(lines, wait=3.0, timeout=30):
    """Send lines, keep stdin open for `wait` seconds while reading, then close stdin and collect the rest."""
    p = start()
    out = bytearray()
    try:
        def wr():
            try:
                for l in lines:
                    p.stdin.write(l)
                p.stdin.flush()
            except Exception:
                pass
        threading.Thread(target=wr, daemon=True).start()
        end = time.time() + wait
        while time.time() < end:
            b = read_some(p.stdout, 65536, end - time.time())
            if not b:
                break
            out.extend(b)
        rest, err_b, rc, hung = finish(p, timeout)
        out.extend(rest)
    finally:
        if p.poll() is None:
            p.kill()
    err = err_b.decode("utf-8", "replace")
    good, bad = split_lines(bytes(out))
    return rc, good, bad, err


SESSION = [enc(INIT), enc(INITIALIZED)]
PING10 = enc({"jsonrpc": "2.0", "id": 10, "method": "ping"})


def test_oversized_invalid_line_gets_parse_error():
    rc, good, bad, err = run_lines(SESSION + [b"x" * (5 * 1024 * 1024) + b"\n", PING10], wait=6.0)
    assert bad == []
    errs = [m for m in good if m.get("error")]
    assert len(errs) == 1 and errs[0]["error"]["code"] == -32700 and errs[0]["id"] is None
    assert any(m.get("id") == 10 and "result" in m for m in good)
    assert rc == 0 and "Traceback" not in err


def test_oversized_deep_line_gets_parse_error():
    rc, good, bad, err = run_lines(SESSION + [b"[" * (5 * 1024 * 1024) + b"\n", PING10], wait=8.0)
    assert bad == []
    errs = [m for m in good if m.get("error")]
    assert len(errs) == 1 and errs[0]["error"]["code"] == -32700
    assert any(m.get("id") == 10 and "result" in m for m in good)
    assert rc == 0


def test_oversized_batch_gets_invalid_request():
    big = b"[" + b",".join([b"1"] * (3 * 1024 * 1024)) + b"]\n"
    assert len(big) > 4 * 1024 * 1024
    rc, good, bad, err = run_lines(SESSION + [big, PING10], wait=10.0)
    assert bad == []
    errs = [m for m in good if m.get("error")]
    assert len(errs) == 1 and errs[0]["error"]["code"] == -32600
    assert any(m.get("id") == 10 and "result" in m for m in good)


def test_oversized_valid_request_still_forwarded():
    big = enc({"jsonrpc": "2.0", "id": 9, "method": "tools/call",
               "params": {"name": "get_template", "arguments": {"template": "a" * (5 * 1024 * 1024)}}})
    rc, good, bad, err = run_lines(SESSION + [big, PING10], wait=8.0)
    assert bad == []
    m9 = [m for m in good if m.get("id") == 9]
    assert len(m9) == 1 and "result" in m9[0]
    assert m9[0]["result"].get("isError") is True or "32768" in json.dumps(m9[0])  # refused by the tool, as before
    assert any(m.get("id") == 10 and "result" in m for m in good)


# ------------------------------------------------------------------ 3. normal traffic and shutdown
def test_normal_stdio_traffic_and_trailing_output_on_close():
    lines = SESSION + [enc(TOOLS_LIST), b"garbage\n", enc({"jsonrpc": "2.0", "id": 11, "method": "ping"}),
                       b'{"jsonrpc":"2.0","id":12,"method":"ping"}']  # last line without newline
    rc, good, bad, err = run_lines(lines, wait=3.0)
    assert bad == []
    ids = [m.get("id") for m in good]
    for rid in (1, 50, 11, 12):
        assert rid in ids, (rid, ids)
    assert None in ids
    assert rc == 0 and "Traceback" not in err


def test_paced_requests_keep_order_of_valid_replies():
    lines = SESSION + [enc({"jsonrpc": "2.0", "id": 200 + i, "method": "ping"}) for i in range(15)]
    rc, good, bad, err = run_lines(lines, wait=3.0)
    assert bad == []
    ids = [m.get("id") for m in good]
    assert ids == [1] + list(range(200, 215))
    assert rc == 0


def test_stdio_client_library_roundtrip_still_works():
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    async def run():
        params = StdioServerParameters(command=sys.executable, args=["-m", "onchain_mcp.server"], cwd=ROOT,
                                       env=dict(os.environ))
        async with stdio_client(params) as (rs, ws):
            async with ClientSession(rs, ws) as s:
                await s.initialize()
                tools = await s.list_tools()
                res = await s.call_tool("list_templates", {})
                return len(tools.tools), json.loads(res.content[0].text)
    n, data = asyncio.run(run())
    assert n > 0
    assert data["ok"] and data["chain_id"] == 31337


# ------------------------------------------------------------------ 4. stray prints miss the wire
def test_stray_print_goes_to_stderr_not_stdout():
    code = (
        "import sys, time, threading\n"
        "from onchain_mcp.stdio_lines import install\n"
        "install()\n"
        "def stray():\n"
        "    time.sleep(1.5)\n"
        "    print('STRAY-PRINT-MARKER', flush=True)\n"
        "    sys.stdout.write('STRAY-NO-NEWLINE')\n"
        "    sys.stdout.flush()\n"
        "threading.Thread(target=stray, daemon=True).start()\n"
        "from onchain_mcp.server import server\n"
        "server.run(transport='stdio')\n"
    )
    p = subprocess.Popen([sys.executable, "-c", code], cwd=ROOT, stdin=subprocess.PIPE,
                         stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    out = bytearray()
    try:
        p.stdin.write(b"".join(SESSION) + b"junk line\n" + PING10)
        p.stdin.flush()
        end = time.time() + 4.0
        while time.time() < end:
            b = read_some(p.stdout, 65536, end - time.time())
            if not b:
                break
            out.extend(b)
        rest, err_b, rc, hung = finish(p)
        out.extend(rest)
    finally:
        if p.poll() is None:
            p.kill()
    err = err_b
    good, bad = split_lines(bytes(out))
    assert bad == [], bad
    assert any(m.get("id") == 10 for m in good)
    assert any(m.get("id") is None and "error" in m for m in good)
    assert b"STRAY" not in bytes(out)
    assert b"STRAY-PRINT-MARKER" in err
    assert rc == 0 and not hung
