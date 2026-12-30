"""Read-only JSON-RPC access and the pinned allowlist.

This module can only send READ methods to a chain. Every request goes through one
function that refuses any method outside READ_METHODS, so no code path can broadcast
a transaction. Only loopback RPC endpoints are accepted (local anvil).

Base Sepolia mode is opt-in with ONCHAIN_MCP_NETWORK=base-sepolia.
Local mode stays the default. In Base Sepolia mode the server reads a public
https endpoint (default https://sepolia.base.org, configurable by env), only if
the node reports chain id 84532. Base mainnet stays blocked.
"""
import contextvars
import json
import math
import os
import threading
import time
import urllib.parse
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
# Package data (onboarding kit): a normal (non-editable) install ships abi/ and pinned-allowlist.json inside
# the package, under onchain_mcp/data/. A source checkout without that folder uses the copies beside the package.
_DATA = os.path.join(HERE, "data")
ABI_DIR = os.path.join(_DATA, "abi") if os.path.isdir(os.path.join(_DATA, "abi")) else os.path.join(ROOT, "abi")
PINNED_ALLOWLIST = (os.path.join(_DATA, "pinned-allowlist.json") if os.path.isfile(os.path.join(_DATA, "pinned-allowlist.json"))
                    else os.path.join(ROOT, "pinned-allowlist.json"))

READ_METHODS = frozenset({
    "eth_chainId", "eth_call", "eth_estimateGas", "eth_getCode", "eth_blockNumber",
    "eth_getBlockByNumber", "net_version",
})
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
ALLOWED_CHAIN_IDS = (31337, 84532)
DEFAULT_RPC = "http://127.0.0.1:8641"

# ---- Base Sepolia mode (opt-in) ----
NETWORK_ENV = "ONCHAIN_MCP_NETWORK"
MODE_LOCAL = "local"
MODE_BASE_SEPOLIA = "base-sepolia"
BASE_SEPOLIA_CHAIN_ID = 84532
BASE_MAINNET_CHAIN_ID = 8453
# Exact allowlist of public, keyless Base Sepolia RPC endpoints. Override only with another URL on this list.
DEFAULT_BASE_SEPOLIA_RPC = "https://sepolia.base.org"
DEFAULT_BASE_SEPOLIA_RPC_SECONDARY = "https://base-sepolia.publicnode.com"
BASE_SEPOLIA_RPC_ALLOWLIST = (
    "https://sepolia.base.org",
    "https://base-sepolia.publicnode.com",
)
BLOCKED_RPC_HOST_MARKERS = ("mainnet.base.org", "mainnet.")
REMOTE_TIMEOUT_SECONDS = 10          # per request, connect and read
REMOTE_MAX_RESPONSE_BYTES = 1024 * 1024   # a larger reply is refused
REMOTE_RATE_PER_MINUTE = 120         # per-client limit on requests this server sends to the remote endpoint
REMOTE_RATE_BURST = 30
# 11 contract-wallet signers need at most 121 cached isValidSignature reads.
# Cross-check doubles eth_call and eth_getCode, so the cap covers that case.
MAX_UPSTREAM_CALLS_PER_TOOL = 280     # includes the second-RPC cross-check
MAX_TRACKED_CLIENTS = 10000
IDLE_CLIENT_SECONDS = 600
CLIENT_KEY = contextvars.ContextVar("onchain_mcp_client", default="process")
TOOL_BUDGET = contextvars.ContextVar("onchain_mcp_tool_budget", default=None)
# The public endpoint refuses the default Python user agent (HTTP 403), so remote reads send this plain name.
REMOTE_USER_AGENT = "onchain-mcp/0.2 (read-only)"
CROSSCHECK_METHODS = frozenset({
    "eth_chainId", "eth_call", "eth_getCode",
})


class _NoRedirects(urllib.request.HTTPRedirectHandler):
    """Never follow redirects, so a loopback endpoint cannot send a read somewhere else."""
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


# One opener for all reads: proxies from the environment are disabled and redirects are not followed.
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirects())
DEFAULT_LOCAL_DEPLOYMENTS = os.path.join(os.path.dirname(ROOT), "local-chain", "local-deployments-8641.json")


class Refused(Exception):
    """A request the server will not act on. The message is safe to return."""


class ChainError(Exception):
    """The chain could not be read."""


def network_mode():
    """'local' (default, also when ONCHAIN_MCP_NETWORK is unset or empty) or 'base-sepolia'. Anything else is refused."""
    v = os.environ.get(NETWORK_ENV)
    if v is None or v == "" or v == MODE_LOCAL:
        return MODE_LOCAL
    if v == MODE_BASE_SEPOLIA:
        return MODE_BASE_SEPOLIA
    raise Refused("network setting refused: ONCHAIN_MCP_NETWORK must be local (the default) or base-sepolia")


def default_chain_id():
    return BASE_SEPOLIA_CHAIN_ID if network_mode() == MODE_BASE_SEPOLIA else 31337


def _check_rpc_url(url):
    u = urllib.parse.urlparse(url)
    if u.scheme != "http" or (u.hostname or "").lower() not in LOOPBACK_HOSTS:
        # Never echo the URL back: it could carry a provider key.
        raise Refused("RPC endpoint refused: local mode only talks to a local anvil on this machine (loopback http)")
    return url


def configured_base_sepolia_rpc():
    return (os.environ.get("ONCHAIN_MCP_BASE_SEPOLIA_RPC") or os.environ.get("ONCHAIN_MCP_RPC")
            or DEFAULT_BASE_SEPOLIA_RPC)


def configured_base_sepolia_rpc_secondary():
    flag = os.environ.get("ONCHAIN_MCP_RPC_CROSSCHECK")
    if flag is not None and flag.strip() in ("0", "false", "no", "off"):
        return None
    explicit = os.environ.get("ONCHAIN_MCP_RPC_SECONDARY")
    if explicit is not None:
        explicit = explicit.strip()
        return explicit or None
    return DEFAULT_BASE_SEPOLIA_RPC_SECONDARY


def _check_base_sepolia_rpc_url(url):
    """Base Sepolia mode: exact match with a keyless allowlisted https endpoint. Never echoes the URL."""
    try:
        u = urllib.parse.urlparse(url)
        port = u.port
    except ValueError:
        raise Refused("RPC endpoint refused: Base Sepolia mode only uses a pinned public https endpoint") from None
    if (u.scheme != "https" or u.username is not None or u.password is not None or port not in (None, 443)
            or u.query or u.fragment or u.params):
        raise Refused("RPC endpoint refused: Base Sepolia mode only uses a pinned public https endpoint, with no key, "
                      "query or fragment, and with no port other than 443")
    host = (u.hostname or "").lower()
    path = u.path or ""
    if path not in ("", "/"):
        raise Refused("RPC endpoint refused: Base Sepolia mode only uses a pinned public https endpoint from its short list")
    if not host or host in LOOPBACK_HOSTS:
        raise Refused("RPC endpoint refused: Base Sepolia mode does not use a loopback endpoint")
    if any(marker in host for marker in BLOCKED_RPC_HOST_MARKERS) or host == "mainnet.base.org":
        raise Refused("RPC endpoint refused: Base mainnet stays blocked")
    for pinned in BASE_SEPOLIA_RPC_ALLOWLIST:
        p = urllib.parse.urlparse(pinned)
        if host == p.hostname:
            return pinned
    raise Refused("RPC endpoint refused: Base Sepolia mode only uses a pinned public https endpoint from its short list")


def begin_tool_budget(limit=MAX_UPSTREAM_CALLS_PER_TOOL):
    TOOL_BUDGET.set([limit])


def _charge_tool_budget():
    budget = TOOL_BUDGET.get()
    if budget is None:
        return
    if budget[0] <= 0:
        raise Refused("upstream call limit reached for this tool call")
    budget[0] -= 1


class _RateLimiter:
    """Token bucket for requests this server sends to the remote endpoint."""

    def __init__(self, per_minute=REMOTE_RATE_PER_MINUTE, burst=REMOTE_RATE_BURST, clock=time.monotonic):
        self.rate = per_minute / 60.0
        self.burst = float(burst)
        self.clock = clock
        self.tokens = float(burst)
        self.last = clock()
        self.last_seen = self.last
        self.lock = threading.Lock()

    def take(self):
        with self.lock:
            now = self.clock()
            self.tokens = min(self.burst, self.tokens + max(0.0, now - self.last) * self.rate)
            self.last = now
            self.last_seen = time.monotonic()
            if self.tokens >= 1:
                self.tokens -= 1
                return True
            return False


class _DeadlineReader:
    """Reads a response body with a size cap and a wall-clock deadline for the whole read."""

    def __init__(self, resp, cap, deadline):
        self.resp, self.cap, self.deadline = resp, cap, deadline

    def read(self):
        chunks, total = [], 0
        reader = getattr(self.resp, "read1", None) or self.resp.read
        while True:
            if time.monotonic() > self.deadline:
                raise ChainError("Base Sepolia endpoint took too long to answer")
            chunk = reader(65536)
            if not chunk:
                break
            total += len(chunk)
            if total > self.cap:
                raise ChainError("Base Sepolia endpoint reply refused: larger than the size limit")
            chunks.append(chunk)
        return b"".join(chunks)


class ReadOnlyRpc:
    def __init__(self, url=None, timeout=20):
        self.mode = network_mode()
        self._limiters = {}
        self._limiter_lock = threading.Lock()
        self._verified = False
        self._url2 = None
        if self.mode == MODE_BASE_SEPOLIA:
            self._url = _check_base_sepolia_rpc_url(url or configured_base_sepolia_rpc())
            secondary = configured_base_sepolia_rpc_secondary()
            if secondary:
                self._url2 = _check_base_sepolia_rpc_url(secondary)
                if self._url2.rstrip("/") == self._url.rstrip("/"):
                    self._url2 = None
            self.timeout = min(timeout, REMOTE_TIMEOUT_SECONDS)
        else:
            self._url = _check_rpc_url(url or os.environ.get("ONCHAIN_MCP_RPC") or DEFAULT_RPC)
            self.timeout = timeout
        self._id = 0

    @property
    def remote(self):
        return self.mode == MODE_BASE_SEPOLIA

    def _post(self, method, params, url=None):
        self._id += 1
        body = json.dumps({"jsonrpc": "2.0", "id": self._id, "method": method, "params": params or []}).encode()
        target = url or self._url
        req = urllib.request.Request(target, data=body, headers=({"Content-Type": "application/json", "User-Agent": REMOTE_USER_AGENT} if self.remote
                                                    else {"Content-Type": "application/json"}))
        if self.remote:
            return self._post_remote(req)
        try:
            # Never use a proxy from the environment (http_proxy and friends): the loopback host
            # check above would be bypassed if the request went to a proxy instead of the local chain.
            with _OPENER.open(req, timeout=self.timeout) as r:
                out = json.load(r)
        except urllib.error.HTTPError as e:  # some nodes return revert data in an HTTP error
            try:
                out = json.load(e)
            except Exception:
                raise ChainError("local chain returned an HTTP error") from None
        except Exception:
            raise ChainError("cannot reach the local chain") from None
        return out

    def _evict_limiters(self, now):
        cutoff = now - IDLE_CLIENT_SECONDS
        for key, lim in list(self._limiters.items()):
            if lim.last_seen < cutoff:
                del self._limiters[key]
        if len(self._limiters) > MAX_TRACKED_CLIENTS:
            overflow = len(self._limiters) - MAX_TRACKED_CLIENTS
            oldest = sorted(self._limiters.items(), key=lambda kv: kv[1].last_seen)[:overflow]
            for key, _ in oldest:
                del self._limiters[key]

    def _client_limiter(self):
        key = CLIENT_KEY.get() or "process"
        with self._limiter_lock:
            now = time.monotonic()
            self._evict_limiters(now)
            lim = self._limiters.get(key)
            if lim is None:
                lim = _RateLimiter()
                self._limiters[key] = lim
            lim.last_seen = now
            if len(self._limiters) > MAX_TRACKED_CLIENTS:
                self._evict_limiters(now)
            return lim

    def _post_remote(self, req):
        _charge_tool_budget()
        if not self._client_limiter().take():
            raise Refused("rate limit: too many reads sent to the Base Sepolia endpoint; try again shortly")
        deadline = time.monotonic() + self.timeout
        resp = None
        try:
            # Same opener as local mode: no proxies from the environment, redirects are not followed.
            try:
                resp = _OPENER.open(req, timeout=self.timeout)
            except urllib.error.HTTPError as e:
                resp = e
            status = getattr(resp, "status", None) or getattr(resp, "code", None)
            if status is not None and 300 <= status < 400:
                raise ChainError("Base Sepolia endpoint answered with a redirect, which is refused")
            raw = _DeadlineReader(resp, REMOTE_MAX_RESPONSE_BYTES, deadline).read()
            if status is not None and status >= 400:
                try:
                    out = json.loads(raw)
                except Exception:
                    raise ChainError("Base Sepolia endpoint returned an HTTP error") from None
                if not (isinstance(out, dict) and "error" in out):
                    raise ChainError("Base Sepolia endpoint returned an HTTP error")
                return out
            out = json.loads(raw)
        except (ChainError, Refused):
            raise
        except Exception:
            raise ChainError("cannot reach the Base Sepolia endpoint") from None
        finally:
            if resp is not None:
                try:
                    resp.close()
                except Exception:
                    pass
        if not isinstance(out, dict):
            raise ChainError("Base Sepolia endpoint returned an unreadable reply")
        return out

    def _raw_request(self, method, params=None):
        if method not in READ_METHODS:
            raise Refused(f"RPC method {method} is not allowed: this server only reads")
        out = self._post(method, params)
        if "error" in out:
            err = out["error"]
            raise RpcRevert(err.get("message", "rpc error"), err.get("data"))
        result = out.get("result")
        if self.remote and self._url2 and method in CROSSCHECK_METHODS:
            other = self._post(method, params, url=self._url2)
            if "error" in other:
                raise Refused("second RPC cross-check refused: the second endpoint returned an error")
            if other.get("result") != result:
                raise Refused("second RPC cross-check refused: the two Base Sepolia endpoints disagree")
        return result

    def _verify_remote_chain(self):
        """Base Sepolia mode: the node must report exactly 84532. Checked before the first other read."""
        if self._verified:
            return
        res = self._raw_request("eth_chainId")
        try:
            cid = int(res, 16)
        except Exception:
            raise Refused("Base Sepolia mode refused: the endpoint did not report a chain id") from None
        if cid != BASE_SEPOLIA_CHAIN_ID:
            raise Refused(f"Base Sepolia mode refused: the endpoint reports chain id {cid}, not 84532 (Base Sepolia)")
        self._verified = True

    def request(self, method, params=None):
        if method not in READ_METHODS:
            raise Refused(f"RPC method {method} is not allowed: this server only reads")
        if self.remote and method != "eth_chainId":
            self._verify_remote_chain()
        res = self._raw_request(method, params)
        if self.remote and method == "eth_chainId":
            try:
                cid = int(res, 16)
            except Exception:
                raise Refused("Base Sepolia mode refused: the endpoint did not report a chain id") from None
            if cid != BASE_SEPOLIA_CHAIN_ID:
                raise Refused(f"Base Sepolia mode refused: the endpoint reports chain id {cid}, not 84532 (Base Sepolia)")
            self._verified = True
        return res

    def chain_id(self):
        return int(self.request("eth_chainId"), 16)

    def block_timestamp(self):
        b = self.request("eth_getBlockByNumber", ["latest", False])
        return int(b["timestamp"], 16)

    def code(self, address):
        return self.request("eth_getCode", [address, "latest"])


class RpcRevert(Exception):
    def __init__(self, message, data=None):
        super().__init__(message)
        self.message = message
        self.data = data


def load_abi(name):
    with open(os.path.join(ABI_DIR, name + ".json")) as f:
        return json.load(f)


def _cs(a):
    from web3 import Web3
    return Web3.to_checksum_address(a)


class Allowlist:
    """Pinned addresses per chain. Nothing outside it can be a transaction target."""

    def __init__(self, pinned_path=None, local_path=None):
        with open(pinned_path or PINNED_ALLOWLIST) as f:
            self.pinned = json.load(f)
        self.mode = network_mode()
        self.local_path = None
        self.local = None
        if self.mode == MODE_BASE_SEPOLIA:
            return  # Base Sepolia mode never reads local deployment files
        self.local_path = local_path or os.environ.get("ONCHAIN_MCP_LOCAL_DEPLOYMENTS") or DEFAULT_LOCAL_DEPLOYMENTS
        if os.path.exists(self.local_path):
            with open(self.local_path) as f:
                self.local = json.load(f)

    def check_chain(self, chain_id):
        # Strict: a whole number, or a decimal string of digits. No bools, floats (even 31337.0),
        # hex strings or padded strings, so a caller cannot slip a different value past the check.
        if isinstance(chain_id, bool):
            raise Refused("chain_id must be a whole number (31337 local anvil, or 84532 Base Sepolia)")
        if isinstance(chain_id, int):
            cid = chain_id
        elif isinstance(chain_id, str) and 0 < len(chain_id) <= 10 and chain_id.isascii() and chain_id.isdigit():
            cid = int(chain_id)
        else:
            raise Refused("chain_id must be a whole number (31337 local anvil, or 84532 Base Sepolia)")
        if cid not in ALLOWED_CHAIN_IDS:
            raise Refused(f"chain id {cid} refused: only 31337 (local anvil) and 84532 (Base Sepolia) are allowed")
        if self.mode == MODE_BASE_SEPOLIA and cid != BASE_SEPOLIA_CHAIN_ID:
            raise Refused(f"chain id {cid} refused: Base Sepolia mode only serves chain 84532 (Base Sepolia)")
        return cid

    def chain_entry(self, cid):
        if cid == 31337:
            if self.mode == MODE_BASE_SEPOLIA:
                raise Refused("chain 31337 refused: Base Sepolia mode never uses local deployment files")
            if not self.local:
                raise Refused("no local deployment file for chain 31337")
            L = self.local
            t = {}
            for name in ("escrow", "milestone", "split", "jobboard"):
                e = dict(L[name])
                t[name] = e
            return {"name": "local anvil", "templates": t, "paymentCurrencies": {"mockUSDC": L["mockUSDC"]}}
        c = self.pinned["chains"].get(str(cid))
        if not c:
            raise Refused(f"no pinned addresses for chain {cid}")
        return c

    def targets(self, cid):
        """address(lower) -> (template, role) for every allowed transaction target on this chain."""
        e = self.chain_entry(cid)
        out = {}
        for name, t in e["templates"].items():
            out[t["address"].lower()] = (name, "template")
            if name == "jobboard" and t.get("escrow"):
                out[t["escrow"].lower()] = (name, "jobboard_escrow")
        for _, addr in e.get("paymentCurrencies", {}).items():
            out[addr.lower()] = ("payment_currency", "erc20")
        return out

    def retired(self, cid):
        return {k.lower(): v for k, v in self.pinned.get("retired", {}).get(str(cid), {}).items()}

    def template(self, cid, name):
        e = self.chain_entry(cid)
        if name not in e["templates"]:
            raise Refused(f"unknown template {name!r}: v0 templates are escrow, milestone, split, jobboard")
        return e["templates"][name]

    def check_target(self, cid, to, expect_template=None, expect_role=None):
        if not isinstance(to, str) or not to.startswith("0x") or len(to) != 42:
            raise Refused("target address is not a 20-byte hex address")
        low = to.lower()
        if low in self.retired(cid):
            raise Refused(f"target {to} refused: {self.retired(cid)[low]}")
        t = self.targets(cid).get(low)
        if t is None:
            raise Refused(f"target {to} is not on the pinned allowlist for chain {cid}")
        if expect_template and t[0] != expect_template:
            raise Refused(f"target {to} belongs to {t[0]}, not {expect_template}")
        if expect_role and t[1] != expect_role:
            raise Refused(f"target {to} is a {t[1]}, not a {expect_role}")
        return t

    def payment_currency(self, cid):
        return self.chain_entry(cid)["paymentCurrencies"]["mockUSDC"]
