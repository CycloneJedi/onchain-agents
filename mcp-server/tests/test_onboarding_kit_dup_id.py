"""Onboarding kit tests: a reused in-flight request id must not lose the other request's reply.

Regression found by the independent seventeenth-pass check: with a reused id (slow call 5, ping 5, cancel 5),
cancelling one request and closing stdin at once could lose the reply of the other request with that id.
The cancellation cleared the tracking, and the EOF reached the SDK before the slow reply was written.
A cancellation now clears a tracked id only when no other request with that id is still waiting and the id
was not reused while in flight. A normal cancellation (one request, one id) still exits fast.

Slow requests use the local loopback delay proxy from the sixteenth-pass tests, in front of the local chain
in use (ONCHAIN_MCP_TEST_PORT). Every wait has a timeout. No private key is read, stored or printed."""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)
sys.path.insert(0, HERE)

from test_fifteenth_pass import INIT, INITIALIZED, PING, enc  # noqa: E402
from test_sixteenth_pass import slow_rpc  # noqa: E402,F401
from test_seventeenth_pass import cancel, session  # noqa: E402

SLOW5 = {"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "list_templates", "arguments": {}}}
PING5 = dict(PING, id=5)


def replies_for(ids, rid):
    return sum(1 for i in ids if i == rid)


def test_reused_id_slow_call_ping_cancel_keeps_slow_reply(slow_rpc):
    ids, secs, exited = session(slow_rpc, [enc(INIT), enc(INITIALIZED), enc(SLOW5), enc(PING5), cancel(5)])
    assert exited, "server did not exit"
    assert replies_for(ids, 5) == 2, "expected both id 5 replies, got %r" % (ids,)
    assert secs < 60, "exit took %.1f s after stdin close" % secs


def test_reused_id_string_slow_call_ping_cancel_keeps_slow_reply(slow_rpc):
    slow = dict(SLOW5, id="d-1")
    ping = dict(PING, id="d-1")
    ids, secs, exited = session(slow_rpc, [enc(INIT), enc(INITIALIZED), enc(slow), enc(ping), cancel("d-1")])
    assert exited
    assert replies_for(ids, "d-1") == 2, "expected both replies for the string id, got %r" % (ids,)
    assert secs < 60, "exit took %.1f s after stdin close" % secs


def test_normal_cancellation_still_exits_fast(slow_rpc):
    call = dict(SLOW5, id=50)
    ids, secs, exited = session(slow_rpc, [enc(INIT), enc(INITIALIZED), enc(call), cancel(50)])
    assert exited, "server did not exit"
    assert secs < 60, "normal cancellation exit took %.1f s after stdin close" % secs


def test_reused_id_without_cancel_keeps_both_replies(slow_rpc):
    ids, secs, exited = session(slow_rpc, [enc(INIT), enc(INITIALIZED), enc(SLOW5), enc(PING5)])
    assert exited
    assert replies_for(ids, 5) == 2, ids
