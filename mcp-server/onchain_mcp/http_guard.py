"""Streamable HTTP guard: request checks, a body size cap and a per-client rate limit.

Local mode binds 127.0.0.1. Hosted mode can bind a public interface when
ONCHAIN_MCP_HTTP_PUBLIC=1, with an allowlist of Host names.
The client id is only a label for rate limiting. It is not authentication.
TLS is terminated by the host (for example Cloudflare), not by this process.
"""
import json
import math
import os
import re
import time

MAX_BODY_BYTES = 64 * 1024
RATE_PER_MINUTE = 60
RATE_BURST = 20
MAX_TRACKED_CLIENTS = 10000
CLIENT_ID = re.compile(r"[A-Za-z0-9._-]{1,64}")
LOOPBACK_HOSTS = ("127.0.0.1", "localhost", "[::1]")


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
        tokens, last = self.buckets.get(key, (float(self.burst), now))
        tokens = min(self.burst, tokens + (now - last) * self.rate)
        if tokens >= 1:
            self.buckets[key] = (tokens - 1, now)
            self._trim()
            return True, 0
        self.buckets[key] = (tokens, now)
        return False, max(1, math.ceil((1 - tokens) / self.rate))

    def _trim(self):
        if len(self.buckets) > MAX_TRACKED_CLIENTS:
            # drop the least recently seen half
            for k, _ in sorted(self.buckets.items(), key=lambda kv: kv[1][1])[: len(self.buckets) // 2]:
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
                return True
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
    def _client_key(scope, headers):
        cid = headers.get(b"x-client-id")
        if cid is not None:
            try:
                c = cid.decode("ascii")
            except UnicodeDecodeError:
                c = ""
            if CLIENT_ID.fullmatch(c):
                return "id:" + c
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
        if not self._host_ok(host):
            return await self._reply(send, 421, "host refused: this server only answers on 127.0.0.1 or localhost")
        if b"origin" in headers and not self._origin_ok(headers[b"origin"].decode("latin-1")):
            return await self._reply(send, 403, "origin refused")
        ok, retry = self.limiter.allow(self._client_key(scope, headers))
        if not ok:
            return await self._reply(send, 429, "rate limit exceeded; retry later",
                                     [(b"retry-after", str(retry).encode())])
        method = scope.get("method", "GET").upper()
        path = scope.get("path") or ""
        if method == "GET" and path in ("/health", "/healthz"):
            body = json.dumps({"ok": True, "service": "onchain-mcp", "signs": False, "sends": False}).encode()
            await send({"type": "http.response.start", "status": 200, "headers": [
                (b"content-type", b"application/json"), (b"content-length", str(len(body)).encode())]})
            await send({"type": "http.response.body", "body": body})
            return
        if method == "POST":
            ctype = headers.get(b"content-type", b"").decode("latin-1").split(";")[0].strip().lower()
            if ctype != "application/json":
                return await self._reply(send, 415, "content-type must be application/json")
        cl = headers.get(b"content-length")
        if cl is not None:
            try:
                if int(cl) > self.max_body:
                    return await self._reply(send, 413, f"request body larger than {self.max_body} bytes")
            except ValueError:
                return await self._reply(send, 400, "bad content-length")
        # read the body with a running cap, so chunked bodies are capped too
        chunks, size = [], 0
        while True:
            msg = await receive()
            if msg["type"] == "http.disconnect":
                return
            chunk = msg.get("body", b"")
            size += len(chunk)
            if size > self.max_body:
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

        return await self.app(scope, replay, send)
