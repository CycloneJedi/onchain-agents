"""Onboarding kit: Base Sepolia mode (ONCHAIN_MCP_NETWORK=base-sepolia). Offline tests.

A mocked remote node stands in for the public endpoint: the module opener is replaced, so nothing leaves this machine.
No key is read, stored or printed. The server never signs or sends."""
import io
import json
import os
import socket
import sys
import time
import urllib.error
import urllib.request

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

from onchain_mcp import chain as C  # noqa: E402
from onchain_mcp.chain import Allowlist, ReadOnlyRpc, Refused, ChainError  # noqa: E402
from onchain_mcp.tools import Tools  # noqa: E402

PINNED = "https://sepolia.base.org"
BUYER = "0x" + "11" * 20
PROVIDER = "0x" + "22" * 20


class FakeResp:
    def __init__(self, body, status=200, delay=0.0, chunk=65536):
        self.body = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.status = status
        self.delay = delay
        self.chunk = chunk
        self.pos = 0
        self.closed = False

    def read1(self, n):
        if self.delay:
            time.sleep(self.delay)
        n = min(n, self.chunk)
        out = self.body[self.pos:self.pos + n]
        self.pos += len(out)
        return out

    read = read1

    def close(self):
        self.closed = True

    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.close()


class FakeNode:
    """Records every request. answers: method -> result, or a callable(request dict) -> FakeResp / exception."""

    def __init__(self, chain_id=84532, answers=None, hook=None):
        self.chain_id = chain_id
        self.answers = answers or {}
        self.hook = hook
        self.calls = []
        self.urls = []

    def open(self, req, timeout=None):
        body = json.loads(req.data)
        self.calls.append(body["method"])
        self.urls.append(req.full_url)
        self.timeout = timeout
        if self.hook:
            r = self.hook(body)
            if r is not None:
                if isinstance(r, BaseException):
                    raise r
                return r
        m = body["method"]
        if m == "eth_chainId":
            res = hex(self.chain_id)
        elif m in self.answers:
            res = self.answers[m]
        else:
            res = "0x"
        return FakeResp({"jsonrpc": "2.0", "id": body["id"], "result": res})


@pytest.fixture
def bs(monkeypatch):
    monkeypatch.setenv("ONCHAIN_MCP_NETWORK", "base-sepolia")
    monkeypatch.delenv("ONCHAIN_MCP_RPC", raising=False)
    monkeypatch.delenv("ONCHAIN_MCP_BASE_SEPOLIA_RPC", raising=False)
    monkeypatch.setenv("ONCHAIN_MCP_RPC_CROSSCHECK", "0")


@pytest.fixture
def node(monkeypatch):
    n = FakeNode(answers={"eth_getCode": "0x6080", "eth_estimateGas": "0xc350"})
    monkeypatch.setattr(C._OPENER, "open", n.open)
    return n


def use(monkeypatch, n):
    monkeypatch.setattr(C._OPENER, "open", n.open)
    return n


# ------------------------------------------------------------------ mode selection
def test_default_mode_is_local(monkeypatch):
    monkeypatch.delenv("ONCHAIN_MCP_NETWORK", raising=False)
    assert C.network_mode() == "local" and C.default_chain_id() == 31337
    monkeypatch.setenv("ONCHAIN_MCP_NETWORK", "local")
    assert C.network_mode() == "local"
    monkeypatch.setenv("ONCHAIN_MCP_NETWORK", "")
    assert C.network_mode() == "local"


@pytest.mark.parametrize("v", ["Base-Sepolia", "base_sepolia", "sepolia", "mainnet", "base", "84532", " local"])
def test_unknown_network_setting_refused(monkeypatch, v):
    monkeypatch.setenv("ONCHAIN_MCP_NETWORK", v)
    with pytest.raises(Refused):
        ReadOnlyRpc()
    with pytest.raises(Refused):
        Allowlist()


def test_base_sepolia_mode_default_endpoint_is_pinned(bs, node):
    rpc = ReadOnlyRpc()
    assert rpc.remote and rpc._url == PINNED
    assert rpc.chain_id() == 84532
    assert set(node.urls) == {PINNED}


def test_base_sepolia_mode_accepts_exact_pinned_url(bs, node, monkeypatch):
    for u in (PINNED, PINNED + "/", "https://SEPOLIA.BASE.ORG", "https://sepolia.base.org:443"):
        monkeypatch.setenv("ONCHAIN_MCP_RPC", u)
        got = ReadOnlyRpc()._url
        assert got.lower() == PINNED


def test_base_sepolia_mode_accepts_allowlisted_secondary_rpc(bs, node, monkeypatch):
    custom = "https://base-sepolia.publicnode.com"
    monkeypatch.setenv("ONCHAIN_MCP_BASE_SEPOLIA_RPC", custom)
    rpc = ReadOnlyRpc()
    assert rpc._url == custom
    assert rpc.chain_id() == 84532


# ------------------------------------------------------------------ refusals: endpoints
REMOTE_BAD = [
    "http://sepolia.base.org",                       # not https
    "https://mainnet.base.org",                      # Base mainnet endpoint
    "https://mainnet.base.org/",
    "https://base.llamarpc.com",                     # not on the keyless allowlist
    "https://sepolia-preconf.base.org",
    "https://base-sepolia.example.invalid",
    "https://sepolia.base.org.example.invalid",
    "https://user:secret@sepolia.base.org",          # credentials in the URL
    "https://sepolia.base.org/?apikey=abc",          # key in the query
    "https://sepolia.base.org/v2/abc123",            # key in the path
    "https://sepolia.base.org:8443",                 # other port
    "https://sepolia.base.org/#x",
    "https://169.254.169.254/",                      # link-local metadata host
    "https://10.0.0.1/",                             # internal host
    "http://127.0.0.1:8657",                         # local endpoint in remote mode
    "http://localhost:8641",
    "https://127.0.0.1:8641",
    "ftp://sepolia.base.org",
    "sepolia.base.org",
]


@pytest.mark.parametrize("url", REMOTE_BAD)
def test_base_sepolia_mode_refuses_other_endpoints(bs, node, monkeypatch, url):
    monkeypatch.setenv("ONCHAIN_MCP_RPC", url)
    with pytest.raises(Refused) as e:
        ReadOnlyRpc()
    assert "secret" not in str(e.value) and "abc" not in str(e.value)
    assert node.calls == []


@pytest.mark.parametrize("url", [PINNED, "https://mainnet.base.org", "http://10.0.0.1:8545", "https://127.0.0.1:8641"])
def test_local_mode_never_accepts_remote_endpoint(node, monkeypatch, url):
    monkeypatch.delenv("ONCHAIN_MCP_NETWORK", raising=False)
    with pytest.raises(Refused):
        ReadOnlyRpc(url)
    monkeypatch.setenv("ONCHAIN_MCP_NETWORK", "local")
    with pytest.raises(Refused):
        ReadOnlyRpc(url)
    assert node.calls == []


def test_base_sepolia_mode_never_uses_local_deployment_files(bs, monkeypatch, tmp_path):
    dep = tmp_path / "local.json"
    dep.write_text(json.dumps({"escrow": {"address": BUYER}}))
    monkeypatch.setenv("ONCHAIN_MCP_LOCAL_DEPLOYMENTS", str(dep))
    a = Allowlist()
    assert a.local is None and a.local_path is None
    with pytest.raises(Refused):
        a.check_chain(31337)
    with pytest.raises(Refused):
        a.chain_entry(31337)
    assert a.template(84532, "jobboard")["address"] == "0xF329854b2002022202BF9D8ca7C26b362791Ab7A"


def test_base_sepolia_mode_ignores_unreadable_local_file(bs, monkeypatch, tmp_path):
    bad = tmp_path / "broken.json"
    bad.write_text("{not json")
    monkeypatch.setenv("ONCHAIN_MCP_LOCAL_DEPLOYMENTS", str(bad))
    assert Allowlist().local is None


# ------------------------------------------------------------------ refusals: chain ids
@pytest.mark.parametrize("cid", [1, 8453, 31337, 11155111, 84531, 0])
def test_base_sepolia_mode_refuses_other_requested_chains(bs, node, cid):
    t = Tools(rpc=ReadOnlyRpc(), allowlist=Allowlist())
    for r in (t.list_templates(cid), t.get_template("escrow", cid), t.quote_deal("escrow", 1000, cid),
              t.get_deal_status("escrow", 1, cid)):
        assert not r["ok"], r
    assert node.calls == []


@pytest.mark.parametrize("reported", [8453, 31337, 1, 11155111])
def test_node_reporting_other_chain_is_refused(bs, monkeypatch, reported):
    n = use(monkeypatch, FakeNode(chain_id=reported))
    rpc = ReadOnlyRpc()
    with pytest.raises(Refused) as e:
        rpc.chain_id()
    assert str(reported) in str(e.value)
    with pytest.raises(Refused):
        rpc.request("eth_getCode", [BUYER, "latest"])
    assert "eth_getCode" not in n.calls  # nothing else is read from a node on the wrong chain
    t = Tools(rpc=ReadOnlyRpc(), allowlist=Allowlist())
    r = t.quote_deal("escrow", 1000)
    assert not r["ok"] and "84532" in " ".join(r["refused"])


def test_node_with_bad_chain_id_reply_is_refused(bs, monkeypatch):
    use(monkeypatch, FakeNode(hook=lambda b: FakeResp({"jsonrpc": "2.0", "id": b["id"], "result": "not-hex"})
                              if b["method"] == "eth_chainId" else None))
    with pytest.raises(Refused):
        ReadOnlyRpc().request("eth_blockNumber")


def test_default_chain_in_base_sepolia_mode_is_84532(bs, node):
    t = Tools(rpc=ReadOnlyRpc(), allowlist=Allowlist())
    r = t.list_templates()
    assert r["ok"] and r["chain_id"] == 84532
    assert {x["template"] for x in r["templates"]} == {"escrow", "milestone", "split", "jobboard"}
    jb = [x for x in r["templates"] if x["template"] == "jobboard"][0]
    assert jb["version"] == "jobboard-v3.5"


# ------------------------------------------------------------------ refusals: transport
def redirect_hook(code):
    def hook(body):
        return urllib.error.HTTPError(PINNED, code, "Found", {"Location": "https://evil.example/"}, io.BytesIO(b""))
    return hook


@pytest.mark.parametrize("code", [301, 302, 303, 307, 308])
def test_redirect_is_refused(bs, monkeypatch, code):
    n = use(monkeypatch, FakeNode(hook=redirect_hook(code)))
    with pytest.raises(ChainError) as e:
        ReadOnlyRpc().chain_id()
    assert "redirect" in str(e.value)
    assert n.urls == [PINNED]  # the redirect target is never contacted


def test_opener_has_no_proxy_and_no_redirects():
    handlers = C._OPENER.handlers
    assert not any(isinstance(h, urllib.request.ProxyHandler) and h.proxies for h in handlers)
    assert any(isinstance(h, C._NoRedirects) for h in handlers)


def test_oversized_reply_is_refused(bs, monkeypatch):
    big = b'{"jsonrpc":"2.0","id":1,"result":"0x' + b"0" * (C.REMOTE_MAX_RESPONSE_BYTES + 10) + b'"}'
    use(monkeypatch, FakeNode(hook=lambda b: FakeResp(big, chunk=65536)))
    with pytest.raises(ChainError) as e:
        ReadOnlyRpc().chain_id()
    assert "size limit" in str(e.value)


def test_reply_just_under_cap_is_accepted(bs, monkeypatch):
    pad = C.REMOTE_MAX_RESPONSE_BYTES - 200
    body = b'{"jsonrpc":"2.0","id":1,"pad":"' + b"a" * pad + b'","result":"0x14a34"}'
    assert len(body) < C.REMOTE_MAX_RESPONSE_BYTES
    use(monkeypatch, FakeNode(hook=lambda b: FakeResp(body)))
    assert ReadOnlyRpc().chain_id() == 84532


def test_timeout_is_reported(bs, monkeypatch):
    use(monkeypatch, FakeNode(hook=lambda b: socket.timeout("timed out")))
    rpc = ReadOnlyRpc()
    assert rpc.timeout <= C.REMOTE_TIMEOUT_SECONDS
    with pytest.raises(ChainError) as e:
        rpc.chain_id()
    assert "cannot reach" in str(e.value)


def test_slow_trickle_hits_deadline(bs, monkeypatch):
    monkeypatch.setattr(C, "REMOTE_TIMEOUT_SECONDS", 0.3)
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "result": "0x14a34"}).encode()
    use(monkeypatch, FakeNode(hook=lambda b: FakeResp(body, delay=0.2, chunk=5)))
    with pytest.raises(ChainError) as e:
        ReadOnlyRpc().chain_id()
    assert "too long" in str(e.value)


def test_http_error_without_rpc_error_is_reported(bs, monkeypatch):
    def hook(b):
        return urllib.error.HTTPError(PINNED, 429, "Too Many Requests", {}, io.BytesIO(b"rate limited"))
    use(monkeypatch, FakeNode(hook=hook))
    with pytest.raises(ChainError):
        ReadOnlyRpc().chain_id()


def test_client_side_rate_limit(bs, node):
    rpc = ReadOnlyRpc()
    clock = [1000.0]
    lim = rpc._client_limiter()
    lim.clock = lambda: clock[0]
    lim.last = clock[0]
    ok = 0
    for _ in range(C.REMOTE_RATE_BURST + 5):
        try:
            rpc.chain_id()
            ok += 1
        except Refused as e:
            assert "rate limit" in str(e)
    assert ok == C.REMOTE_RATE_BURST
    assert len(node.calls) == C.REMOTE_RATE_BURST  # refused requests are not sent
    clock[0] += 60.0
    assert rpc.chain_id() == 84532


@pytest.mark.parametrize("m", ["eth_sendTransaction", "eth_sendRawTransaction", "eth_sign", "eth_signTransaction",
                               "personal_sign", "eth_accounts", "anvil_setBalance"])
def test_read_method_list_unchanged_in_base_sepolia_mode(bs, node, m):
    with pytest.raises(Refused):
        ReadOnlyRpc().request(m, [])
    assert node.calls == []


def test_read_methods_set_unchanged():
    assert C.READ_METHODS == frozenset({"eth_chainId", "eth_call", "eth_estimateGas", "eth_getCode", "eth_blockNumber",
                                        "eth_getBlockByNumber", "net_version"})


# ------------------------------------------------------------------ mocked remote node: reads and prepare
def encode_uint(n):
    return "0x" + hex(n)[2:].rjust(64, "0")


def test_mocked_prepare_approval_is_unsigned(bs, node):
    t = Tools(rpc=ReadOnlyRpc(), allowlist=Allowlist())
    spender = t.allow.template(84532, "escrow")["address"]
    r = t.prepare_approval(BUYER, spender, 100_000000)
    assert r["ok"], r
    tx = r["unsigned_transaction"]
    assert int(str(tx["chainId"]), 16 if str(tx["chainId"]).startswith("0x") else 10) == 84532
    assert tx["gas"] == hex(0xc350 * 12 // 10)
    assert tx["to"].lower() == t.allow.payment_currency(84532).lower()
    assert not ({"signature", "r", "s", "v", "raw"} & set(tx))
    assert node.calls[0] == "eth_chainId"


def test_mocked_retired_jobboards_refused(bs, node):
    a = Allowlist()
    for addr in ("0xc0B80E7b30D50f6C84b07F985B25bcB970482724", "0xE6422f9Ca7F21aF57d7A25B1BB239E3bfd631DC6",
                 "0x28Eb3B4684931cA32e3E6cBf7F4664B661d564A7"):
        with pytest.raises(Refused):
            a.check_target(84532, addr)
    with pytest.raises(Refused):
        a.check_target(84532, "0xD9B53917f8Ee7D372d984fD0fAa096d1d95a9292")


def test_server_starts_in_base_sepolia_mode_and_refuses_bad_config(bs, monkeypatch):
    from onchain_mcp import server
    assert server.check_startup_config() is None
    monkeypatch.setenv("ONCHAIN_MCP_RPC", "https://mainnet.base.org")
    msg = server.check_startup_config()
    assert msg and "mainnet.base.org" not in msg


def test_second_rpc_crosscheck_refuses_disagreement(bs, monkeypatch):
    monkeypatch.delenv("ONCHAIN_MCP_RPC_CROSSCHECK", raising=False)
    monkeypatch.setenv("ONCHAIN_MCP_RPC_SECONDARY", "https://base-sepolia.publicnode.com")

    class SplitNode(FakeNode):
        def open(self, req, timeout=None):
            body = json.loads(req.data)
            self.calls.append(body["method"])
            self.urls.append(req.full_url)
            if body["method"] == "eth_chainId" and "publicnode" in req.full_url:
                return FakeResp({"jsonrpc": "2.0", "id": body["id"], "result": hex(1)})
            if body["method"] == "eth_chainId":
                return FakeResp({"jsonrpc": "2.0", "id": body["id"], "result": hex(84532)})
            return FakeResp({"jsonrpc": "2.0", "id": body["id"], "result": "0x"})

    use(monkeypatch, SplitNode())
    with pytest.raises(Refused) as e:
        ReadOnlyRpc().chain_id()
    assert "disagree" in str(e.value) or "84532" in str(e.value) or "chain id" in str(e.value)
