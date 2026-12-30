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


def test_public_mode_uses_cf_connecting_ip(monkeypatch):
    monkeypatch.setenv("ONCHAIN_MCP_HTTP_PUBLIC", "1")
    scope = {"client": ("10.0.0.2", 1234)}
    headers = {b"x-client-id": b"spoofed", b"cf-connecting-ip": b"198.51.100.7"}
    assert HttpGuard._client_key(scope, headers) == "ip:198.51.100.7"


def test_public_mode_without_allowed_hosts_refuses_unknown_host(monkeypatch):
    monkeypatch.setenv("ONCHAIN_MCP_HTTP_PUBLIC", "1")
    monkeypatch.delenv("ONCHAIN_MCP_HTTP_ALLOWED_HOSTS", raising=False)
    assert public_http_enabled()
    assert allowed_public_hosts() == ()
    guard = HttpGuard(app=None)
    assert guard._host_ok("mcp.example") is False


def test_public_mode_accepts_forwarded_original_host(monkeypatch):
    monkeypatch.setenv("ONCHAIN_MCP_HTTP_PUBLIC", "1")
    monkeypatch.setenv("ONCHAIN_MCP_HTTP_ALLOWED_HOSTS", "onchain-mcp.example,container")
    guard = HttpGuard(app=None)
    assert guard._host_ok("container")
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
        self.calls += 1
        if method == "eth_getCode":
            return "0x6080"
        return "0x" + "00" * 32

    def code(self, address):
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
    _wrong_order(tools, ctx, sigs, flags)
    # cache keeps this to one isValidSignature call per signature and signer, not an unbounded fan-out
    assert tools.rpc.calls <= n * n
    first = tools.rpc.calls
    _wrong_order(tools, ctx, sigs, flags)
    assert tools.rpc.calls == first
