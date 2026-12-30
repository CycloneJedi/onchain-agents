"""Streamable HTTP guard: request checks, a body size cap and a per-client rate limit.

Local mode binds 127.0.0.1. Hosted mode can bind a public interface when
ONCHAIN_MCP_HTTP_PUBLIC=1, with an allowlist of Host names.
Rate limiting uses the edge-set client IP only when a Worker secret header matches.
TLS is terminated by the host (for example Cloudflare), not by this process.
"""
import hmac
import ipaddress
import json
import math
import os
import re
import time

MAX_BODY_BYTES = 64 * 1024
RATE_PER_MINUTE = 60
RATE_BURST = 20
MAX_TRACKED_CLIENTS = 10000
IDLE_CLIENT_SECONDS = 600
CLIENT_ID = re.compile(r"[A-Za-z0-9._-]{1,64}")
LOOPBACK_HOSTS = ("127.0.0.1", "localhost", "[::1]")
EDGE_SECRET_HEADER = b"x-onchain-edge-secret"
EDGE_SECRET_ENV = "ONCHAIN_MCP_EDGE_SECRET"


def public_http_enabled():
    return os.environ.get("ONCHAIN_MCP_HTTP_PUBLIC", "").strip() in ("1", "true", "yes", "on")


def allowed_public_hosts():
    raw = os.environ.get("ONCHAIN_MCP_HTTP_ALLOWED_HOSTS", "")
    return tuple(h.strip().lower() for h in raw.split(",") if h.strip())


class TokenBuckets:
    """Token bucket per client: RATE_BURST tokens, refilled at RATE_PER_MINUTE per minute."""

    def __init__(self, per_minute=RATE_PER_MINUTE, burst=RATE_BURST, clock=time.monotonic):
        self.rate = per_minute / 60.0
        self.burst = burst
        self.clock = clock
        self.buckets = {}

    def allow(self, key):
        now = self.clock()
        self._evict_idle(now)
        tokens, last = self.buckets.get(key, (float(self.burst), now))
        tokens = min(self.burst, tokens + (now - last) * self.rate)
        if tokens >= 1:
            self.buckets[key] = (tokens - 1, now)
            self._trim()
            return True, 0
        self.buckets[key] = (tokens, now)
        self._trim()
        return False, max(1, math.ceil((1 - tokens) / self.rate))

    def _evict_idle(self, now):
        cutoff = now - IDLE_CLIENT_SECONDS
        for key, (_, last) in list(self.buckets.items()):
            if last < cutoff:
                del self.buckets[key]

    def _trim(self):
        if len(self.buckets) > MAX_TRACKED_CLIENTS:
            overflow = len(self.buckets) - MAX_TRACKED_CLIENTS
            for k, _ in sorted(self.buckets.items(), key=lambda kv: kv[1][1])[:overflow]:
                del self.buckets[k]


class HttpGuard:
    """ASGI wrapper around the MCP streamable HTTP app."""

    def __init__(self, app, max_body=MAX_BODY_BYTES, limiter=None, port=None):
        self.app = app
        self.max_body = max_body
        self.limiter = limiter or TokenBuckets()
        self.port = port

    @staticmethod
    async def _reply(send, status, message, headers=None):
        body = json.dumps({"ok": False, "error": message}).encode()
        hs = [(b"content-type", b"application/json"), (b"content-length", str(len(body)).encode())]
        hs += headers or []
        await send({"type": "http.response.start", "status": status, "headers": hs})
        await send({"type": "http.response.body", "body": body})

    def _host_ok(self, host):
        if not host:
            return False
        h = host.lower()
        hostname = h.rsplit(":", 1)[0] if h.count(":") == 1 or h.startswith("[") else h
        if h.startswith("["):
            hostname = h.split("]")[0] + "]"
        for base in LOOPBACK_HOSTS:
            if h == base:
                return True
            if h.startswith(base + ":") and h[len(base) + 1:].isdigit():
                return True
        if public_http_enabled():
            allowed = allowed_public_hosts()
            if not allowed:
                return False
            bare = hostname[1:-1] if hostname.startswith("[") and hostname.endswith("]") else hostname
            return bare in allowed or h in allowed
        return False

    def _origin_ok(self, origin):
        o = origin.lower()
        for scheme in ("http://", "https://"):
            if o.startswith(scheme):
                return self._host_ok(o[len(scheme):])
        return False

    @staticmethod
    def _valid_ip(value):
        try:
            return str(ipaddress.ip_address(value.strip()))
        except ValueError:
            return None

    @staticmethod
    def _edge_secret_ok(headers):
        expected = os.environ.get(EDGE_SECRET_ENV, "")
        if not expected:
            return False
        raw = headers.get(EDGE_SECRET_HEADER)
        if not raw:
            return False
        try:
            got = raw.decode("ascii")
        except UnicodeDecodeError:
            return False
        if len(got) != len(expected):
            hmac.compare_digest(expected, expected)
            return False
        return hmac.compare_digest(got, expected)

    @classmethod
    def _client_key(cls, scope, headers):
        if public_http_enabled() and cls._edge_secret_ok(headers):
            raw = headers.get(b"cf-connecting-ip")
            if raw:
                try:
                    ip = cls._valid_ip(raw.decode("ascii"))
                except UnicodeDecodeError:
                    ip = None
                if ip:
                    return "ip:" + ip
        peer = scope.get("client")
        return "ip:" + (peer[0] if peer else "unknown")

    async def __call__(self, scope, receive, send):
        if scope["type"] == "lifespan":
            return await self.app(scope, receive, send)
        if scope["type"] != "http":
            await send({"type": "websocket.close", "code": 1008})
            return
        headers = {}
        for k, v in scope.get("headers", []):
            headers.setdefault(k.lower(), v)
        host = headers.get(b"host", b"").decode("latin-1")
        forwarded = headers.get(b"x-onchain-original-host", b"").decode("latin-1")
        host_ok = self._host_ok(host) or (host.lower().split(":")[0] == "container" and self._host_ok(forwarded))
        if not host_ok:
            return await self._reply(send, 421, "host refused: this server only answers on an allowed host")
        if b"origin" in headers and not self._origin_ok(headers[b"origin"].decode("latin-1")):
            return await self._reply(send, 403, "origin refused")
        client_key = self._client_key(scope, headers)
        ok, retry = self.limiter.allow(client_key)
        if not ok:
            return await self._reply(send, 429, "rate limit exceeded; retry later",
                                     [(b"retry-after", str(retry).encode())])
        from .chain import CLIENT_KEY
        token = CLIENT_KEY.set(client_key)
        method = scope.get("method", "GET").upper()
        path = scope.get("path") or ""
        if method == "GET" and path in ("/mcp", "/mcp/"):
            CLIENT_KEY.reset(token)
            return await self._reply(send, 405, "method not allowed", [(b"allow", b"POST")])
        if method == "GET" and path in ("/health", "/healthz"):
            body = json.dumps({"ok": True, "service": "onchain-mcp", "signs": False, "sends": False}).encode()
            await send({"type": "http.response.start", "status": 200, "headers": [
                (b"content-type", b"application/json"), (b"content-length", str(len(body)).encode())]})
            await send({"type": "http.response.body", "body": body})
            CLIENT_KEY.reset(token)
            return
        if method == "POST":
            ctype = headers.get(b"content-type", b"").decode("latin-1").split(";")[0].strip().lower()
            if ctype != "application/json":
                CLIENT_KEY.reset(token)
                return await self._reply(send, 415, "content-type must be application/json")
        cl = headers.get(b"content-length")
        if cl is not None:
            try:
                if int(cl) > self.max_body:
                    CLIENT_KEY.reset(token)
                    return await self._reply(send, 413, f"request body larger than {self.max_body} bytes")
            except ValueError:
                CLIENT_KEY.reset(token)
                return await self._reply(send, 400, "bad content-length")
        # read the body with a running cap, so chunked bodies are capped too
        chunks, size = [], 0
        while True:
            msg = await receive()
            if msg["type"] == "http.disconnect":
                CLIENT_KEY.reset(token)
                return
            chunk = msg.get("body", b"")
            size += len(chunk)
            if size > self.max_body:
                CLIENT_KEY.reset(token)
                return await self._reply(send, 413, f"request body larger than {self.max_body} bytes")
            chunks.append(chunk)
            if not msg.get("more_body", False):
                break
        body = b"".join(chunks)
        delivered = False

        async def replay():
            nonlocal delivered
            if not delivered:
                delivered = True
                return {"type": "http.request", "body": body, "more_body": False}
            return await receive()

        try:
            return await self.app(scope, replay, send)
        finally:
            CLIENT_KEY.reset(token)
