"""Fifteenth pass tests: replies lost at shutdown when the client closes stdin right after a burst.

The SDK cancels requests still in flight when it sees stdin end. With a burst followed by an immediate stdin
close, the final ping reply (and sometimes later tools/list replies) went missing, especially when the client
read stdout slowly. The reader thread now delays telling the SDK that stdin ended until output has been quiet
for a moment. The fourteenth-pass torn-line fix is kept: no output line may be split by another writer.

Every wait has a timeout, so a stuck server fails the test instead of hanging it.
Local anvil on 127.0.0.1 only. No private key is read, stored or printed. These tests change no chain state."""
import json
import os
import subprocess
import sys
import threading
import time

import select

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)
sys.path.insert(0, HERE)

INIT = {"jsonrpc": "2.0", "id": 1, "method": "initialize",
        "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}}}
INITIALIZED = {"jsonrpc": "2.0", "method": "notifications/initialized"}
TOOLS_LIST = {"jsonrpc": "2.0", "id": 50, "method": "tools/list", "params": {}}
PING = {"jsonrpc": "2.0", "id": 999, "method": "ping"}
CALL = {"jsonrpc": "2.0", "id": 50, "method": "tools/call",
        "params": {"name": "list_templates", "arguments": {}}}


def enc(obj):
    return (json.dumps(obj) + "\n").encode()


def start():
    return subprocess.Popen([sys.executable, "-m", "onchain_mcp.server"], cwd=ROOT, stdin=subprocess.PIPE,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE)


def burst(n=40, rejected=True, call=False):
    data = enc(INIT) + enc(INITIALIZED)
    for i in range(n):
        data += enc(dict(CALL if call else TOOLS_LIST, id=100 + i))
        if rejected:
            data += b"garbage %d\n[]\n" % i
    return data + enc(PING)


def run(data, slow, pause=3.0, rsleep=0.05, chunk=3000, deadline=60, keep_open=False):
    """Write data in one burst. Close stdin at once unless keep_open. Read stdout slowly or promptly.
    Returns dict with ids, torn line count, exit code, hung flag, and whether output ends with newline."""
    p = start()
    out = bytearray()
    hung = False

    def writer():
        try:
            p.stdin.write(data)
            p.stdin.flush()
            if not keep_open:
                p.stdin.close()
        except Exception:
            pass
    threading.Thread(target=writer, daemon=True).start()
    if slow:
        time.sleep(pause)
    end = time.time() + deadline
    try:
        while True:
            left = end - time.time()
            if left <= 0:
                hung = True
                break
            r, _, _ = select.select([p.stdout], [], [], min(left, 5.0))
            if not r:
                if p.poll() is not None:
                    break
                continue
            b = p.stdout.read1(chunk if slow else 65536)
            if not b:
                break
            out.extend(b)
            if keep_open and bytes(out).endswith(b"\n"):
                ids_now = []
                try:
                    ids_now = [json.loads(l).get("id") for l in bytes(out).split(b"\n") if l.strip()]
                except ValueError:
                    pass
                if 999 in ids_now:
                    break
            if slow:
                time.sleep(rsleep)
        if keep_open:
            try:
                p.stdin.close()
            except Exception:
                pass
        try:
            p.wait(timeout=15)
        except subprocess.TimeoutExpired:
            hung = True
        if p.poll() is None:
            p.kill()
            p.wait(timeout=10)
        # drain anything left, bounded
        end2 = time.time() + 5
        while time.time() < end2:
            r, _, _ = select.select([p.stdout], [], [], 0.5)
            if not r:
                break
            b = p.stdout.read1(65536)
            if not b:
                break
            out.extend(b)
    finally:
        if p.poll() is None:
            p.kill()
            p.wait(timeout=10)
    ids, torn = [], 0
    for l in bytes(out).split(b"\n"):
        if not l.strip():
            continue
        try:
            ids.append(json.loads(l).get("id"))
        except ValueError:
            torn += 1
    return {"ids": ids, "torn": torn, "rc": p.returncode, "hung": hung,
            "ends_nl": bytes(out).endswith(b"\n")}


def check_full(r, n=40, rejected=True):
    assert not r["hung"], "server or reader hung"
    assert r["torn"] == 0, "torn lines: %d" % r["torn"]
    assert r["ends_nl"]
    tl = sorted(i for i in r["ids"] if isinstance(i, int) and 100 <= i < 100 + n)
    assert tl == list(range(100, 100 + n)), "missing tools/list replies: %d/%d" % (len(tl), n)
    if rejected:
        assert sum(1 for i in r["ids"] if i is None) == 2 * n
    assert 999 in r["ids"], "final ping reply missing"
    assert r["rc"] == 0


def test_slow_reader_immediate_close_keeps_final_ping_and_all_replies_repeated():
    """Like probe4_slowreader.py: burst, stdin closed at once, client reads stdout late and slowly. 15 repeats."""
    failures = []
    for k in range(15):
        r = run(burst(40), slow=True)
        try:
            check_full(r)
        except AssertionError as e:
            failures.append("run %d: %s" % (k, e))
    assert not failures, failures


def test_slow_reader_immediate_close_other_read_speed():
    for rsleep in (0.0, 0.01):
        check_full(run(burst(40), slow=True, rsleep=rsleep))


def test_prompt_reader_immediate_close_small_bursts():
    for n in (1, 5):
        for rejected in (False, True):
            check_full(run(burst(n, rejected=rejected), slow=False), n=n, rejected=rejected)


def test_prompt_reader_immediate_close_tool_calls():
    """Tool calls followed by ping and an immediate close: the call replies used to be lost."""
    r = run(burst(3, rejected=False, call=True), slow=False)
    assert not r["hung"] and r["torn"] == 0
    for rid in (1, 100, 101, 102, 999):
        assert rid in r["ids"], (rid, r["ids"])


def test_slow_reader_stdin_kept_open_still_delivers_all():
    check_full(run(burst(40), slow=True, keep_open=True))


def test_server_exits_after_stdin_close_with_no_requests():
    p = start()
    try:
        out, err = p.communicate(b"", timeout=20)
    except subprocess.TimeoutExpired:
        p.kill()
        p.communicate(timeout=10)
        raise AssertionError("server did not exit after stdin close")
    assert p.returncode == 0
    assert out == b""
