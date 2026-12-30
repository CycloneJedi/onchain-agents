"""Review fixes: hosted HTTP limits, GET /mcp, public host allowlist, signature fan-out."""
import asyncio
import json
import os
import sys

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

from onchain_mcp.http_guard import HttpGuard, allowed_public_hosts, public_http_enabled  # noqa: E402
from onchain_mcp.tools import Tools, _wrong_order  # noqa: E402


def test_client_key_ignores_x_client_id_and_uses_peer():
    scope = {"client": ("203.0.113.9", 1234)}
    headers = {b"x-client-id": b"spoofed", b"cf-connecting-ip": b"198.51.100.7"}
    assert HttpGuard._client_key(scope, headers) == "ip:203.0.113.9"


def test_public_mode_ignores_spoofed_cf_connecting_ip_without_secret(monkeypatch):
    monkeypatch.setenv("ONCHAIN_MCP_HTTP_PUBLIC", "1")
    monkeypatch.setenv("ONCHAIN_MCP_EDGE_SECRET", "edge-secret-for-tests")
    scope = {"client": ("10.0.0.2", 1234)}
    headers = {b"x-client-id": b"spoofed", b"cf-connecting-ip": b"198.51.100.7"}
    assert HttpGuard._client_key(scope, headers) == "ip:10.0.0.2"


def test_public_mode_uses_cf_connecting_ip_with_matching_secret(monkeypatch):
    monkeypatch.setenv("ONCHAIN_MCP_HTTP_PUBLIC", "1")
    monkeypatch.setenv("ONCHAIN_MCP_EDGE_SECRET", "edge-secret-for-tests")
    scope = {"client": ("10.0.0.2", 1234)}
    headers = {
        b"x-client-id": b"spoofed",
        b"cf-connecting-ip": b"198.51.100.7",
        b"x-onchain-edge-secret": b"edge-secret-for-tests",
    }
    assert HttpGuard._client_key(scope, headers) == "ip:198.51.100.7"


def test_public_mode_ignores_cf_connecting_ip_with_wrong_secret(monkeypatch):
    monkeypatch.setenv("ONCHAIN_MCP_HTTP_PUBLIC", "1")
    monkeypatch.setenv("ONCHAIN_MCP_EDGE_SECRET", "edge-secret-for-tests")
    scope = {"client": ("10.0.0.2", 1234)}
    headers = {
        b"cf-connecting-ip": b"198.51.100.7",
        b"x-onchain-edge-secret": b"wrong-secret-value",
    }
    assert HttpGuard._client_key(scope, headers) == "ip:10.0.0.2"


def test_rate_limit_map_evicts_idle_and_caps_size():
    from onchain_mcp.http_guard import IDLE_CLIENT_SECONDS, MAX_TRACKED_CLIENTS, TokenBuckets
    t = [0.0]
    buckets = TokenBuckets(clock=lambda: t[0])
    assert buckets.allow("idle")[0]
    t[0] = IDLE_CLIENT_SECONDS + 1
    assert buckets.allow("fresh")[0]
    assert "idle" not in buckets.buckets
    assert "fresh" in buckets.buckets
    buckets.buckets = {("k%d" % i): (1.0, t[0]) for i in range(MAX_TRACKED_CLIENTS)}
    assert buckets.allow("overflow")[0]
    assert len(buckets.buckets) <= MAX_TRACKED_CLIENTS
    assert "overflow" in buckets.buckets


def test_upstream_limiter_map_evicts_idle_and_caps_size(monkeypatch):
    from onchain_mcp import chain as C
    rpc = C.ReadOnlyRpc.__new__(C.ReadOnlyRpc)
    rpc._limiters = {}
    rpc._limiter_lock = __import__("threading").Lock()
    clock = [1000.0]
    monkeypatch.setattr(C.time, "monotonic", lambda: clock[0])
    token = C.CLIENT_KEY.set("ip:idle")
    try:
        first = rpc._client_limiter()
        clock[0] += C.IDLE_CLIENT_SECONDS + 1
        C.CLIENT_KEY.set("ip:fresh")
        rpc._client_limiter()
        assert "ip:idle" not in rpc._limiters
        assert "ip:fresh" in rpc._limiters
        rpc._limiters = {}
        for i in range(C.MAX_TRACKED_CLIENTS):
            lim = C._RateLimiter()
            lim.last_seen = clock[0]
            rpc._limiters["ip:%d" % i] = lim
        C.CLIENT_KEY.set("ip:overflow")
        rpc._client_limiter()
        assert len(rpc._limiters) <= C.MAX_TRACKED_CLIENTS
        assert "ip:overflow" in rpc._limiters
        assert first is not None
    finally:
        C.CLIENT_KEY.reset(token)


def test_public_mode_without_allowed_hosts_refuses_unknown_host(monkeypatch):
    monkeypatch.setenv("ONCHAIN_MCP_HTTP_PUBLIC", "1")
    monkeypatch.delenv("ONCHAIN_MCP_HTTP_ALLOWED_HOSTS", raising=False)
    assert public_http_enabled()
    assert allowed_public_hosts() == ()
    guard = HttpGuard(app=None)
    assert guard._host_ok("mcp.example") is False


def test_public_mode_accepts_forwarded_original_host(monkeypatch):
    monkeypatch.setenv("ONCHAIN_MCP_HTTP_PUBLIC", "1")
    monkeypatch.setenv("ONCHAIN_MCP_HTTP_ALLOWED_HOSTS", "onchain-mcp.example")
    guard = HttpGuard(app=None)
    assert not guard._host_ok("container")
    assert guard._host_ok("onchain-mcp.example")
    assert not guard._host_ok("evil.example")


def test_public_bind_requires_allowed_hosts(monkeypatch):
    from onchain_mcp.server import http_bind_host
    monkeypatch.setenv("ONCHAIN_MCP_HTTP_PUBLIC", "1")
    monkeypatch.delenv("ONCHAIN_MCP_HTTP_ALLOWED_HOSTS", raising=False)
    with pytest.raises(SystemExit):
        http_bind_host("0.0.0.0")
    monkeypatch.setenv("ONCHAIN_MCP_HTTP_ALLOWED_HOSTS", "onchain-mcp.example")
    assert http_bind_host("0.0.0.0") == "0.0.0.0"


class _CountRpc:
    def __init__(self):
        self.calls = 0

    def request(self, method, params=None):
        from onchain_mcp.chain import _charge_tool_budget
        _charge_tool_budget()
        self.calls += 1
        if method == "eth_getCode":
            return "0x6080"
        return "0x" + "00" * 32

    def code(self, address):
        from onchain_mcp.chain import _charge_tool_budget
        _charge_tool_budget()
        self.calls += 1
        return "0x6080"


def test_get_mcp_returns_405():
    import subprocess
    import time
    import urllib.error
    import urllib.request
    port = 18081
    env = dict(os.environ)
    env.pop("ONCHAIN_MCP_NETWORK", None)
    proc = subprocess.Popen([sys.executable, "-m", "onchain_mcp.server", "--http", "--port", str(port)],
                            cwd=ROOT, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        for _ in range(50):
            try:
                urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=1)
                break
            except Exception:
                time.sleep(0.1)
        req = urllib.request.Request(f"http://127.0.0.1:{port}/mcp", method="GET")
        try:
            urllib.request.urlopen(req, timeout=5)
            raise AssertionError("GET /mcp should be refused")
        except urllib.error.HTTPError as e:
            assert e.code == 405
            assert e.headers.get("Allow") == "POST"
    finally:
        proc.terminate()
        proc.wait(10)


def test_wrong_order_scan_with_eleven_signers_is_bounded():
    from onchain_mcp.chain import MAX_UPSTREAM_CALLS_PER_TOOL, begin_tool_budget
    tools = Tools.__new__(Tools)
    tools.rpc = _CountRpc()
    tools._erc1271_cache = {}
    n = 11
    ctx = {
        "digest": "0x" + "11" * 32,
        "signers": [("p%d" % i, "0x" + ("%02x" % (i + 1)) * 20) for i in range(n)],
    }
    flags = [True] * n
    sigs = ["0x" + ("%02x" % (i + 20)) * 65 for i in range(n)]
    begin_tool_budget()
    msg = _wrong_order(tools, ctx, sigs, flags)
    # cache keeps this to one isValidSignature call per signature and signer, not an unbounded fan-out
    assert tools.rpc.calls <= n * n
    assert tools.rpc.calls <= MAX_UPSTREAM_CALLS_PER_TOOL
    assert msg != "wrong-order check incomplete (call cap)"
    first = tools.rpc.calls
    _wrong_order(tools, ctx, sigs, flags)
    assert tools.rpc.calls == first


def test_wrong_order_scan_reports_incomplete_when_call_cap_hits():
    from onchain_mcp.chain import begin_tool_budget
    tools = Tools.__new__(Tools)
    tools.rpc = _CountRpc()
    tools._erc1271_cache = {}
    n = 11
    ctx = {
        "digest": "0x" + "11" * 32,
        "signers": [("p%d" % i, "0x" + ("%02x" % (i + 1)) * 20) for i in range(n)],
    }
    flags = [True] * n
    sigs = ["0x" + ("%02x" % (i + 20)) * 65 for i in range(n)]
    begin_tool_budget(5)
    msg = _wrong_order(tools, ctx, sigs, flags)
    assert msg == "wrong-order check incomplete (call cap)"
    assert tools.rpc.calls == 5
