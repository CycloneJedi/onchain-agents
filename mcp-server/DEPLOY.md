# Host the OnChain MCP server

Testnet only: Base Sepolia, chain id 84532. The server never signs, never sends, and never holds keys or funds. Mainnet stays blocked. Not audited.

Nothing in this repository deploys a host or creates an account. These notes are instructions only.

The public server is prepare-only and has no authentication.

## Local stdio

```bash
cd mcp-server
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
ONCHAIN_MCP_NETWORK=base-sepolia .venv/bin/python -m onchain_mcp.server
```

Default Base Sepolia RPC: `https://sepolia.base.org`. Override with `ONCHAIN_MCP_BASE_SEPOLIA_RPC` or `ONCHAIN_MCP_RPC` only to another keyless URL on the allowlist: `https://sepolia.base.org` or `https://base-sepolia.publicnode.com`. Query strings, paths other than empty or `/`, and keyed RPC URLs are refused. Optional second RPC for cross-check: `ONCHAIN_MCP_RPC_SECONDARY` (default `https://base-sepolia.publicnode.com`). Set `ONCHAIN_MCP_RPC_CROSSCHECK=0` to turn the check off.

## Local streamable HTTP

```bash
ONCHAIN_MCP_NETWORK=base-sepolia .venv/bin/python -m onchain_mcp.server --http --port 8651
```

This binds `127.0.0.1` only. MCP endpoint: `http://127.0.0.1:8651/mcp`. Health: `http://127.0.0.1:8651/health`.

## Docker

```bash
docker build -t onchain-mcp mcp-server
docker run --rm -p 8080:8080 \
  -e ONCHAIN_MCP_NETWORK=base-sepolia \
  -e ONCHAIN_MCP_HTTP_PUBLIC=1 \
  -e ONCHAIN_MCP_HTTP_ALLOWED_HOSTS=mcp.example \
  onchain-mcp
```

The container listens on `0.0.0.0:8080`. Put TLS in front of it. Set `ONCHAIN_MCP_HTTP_ALLOWED_HOSTS` to your own hostname. Do not rely on the image default of localhost.

Public mode is supported only behind Cloudflare with the edge secret. The server trusts `CF-Connecting-IP` only when the request also carries `X-Onchain-Edge-Secret` matching `ONCHAIN_MCP_EDGE_SECRET`. Without that match, rate limits key on the socket peer address. The edge secret does not authenticate users. A changed edge secret applies only after the container restarts. The public server is prepare-only and has no user authentication.

## Preferred host: Cloudflare Containers

Cloudflare Containers can run this Dockerfile. This is the preferred host.

Cost: Workers Paid is listed at $5 per month. Containers have no free tier. A `basic` instance that sleeps when idle can stay near that plan at low traffic. An always-on instance costs more. Check the current Cloudflare Containers pricing page before you sign up. Sign-up and deploy need the founder's approval.

Instructions, after that approval:

1. Install Wrangler and Docker on the machine that will deploy.
2. From `mcp-server/cloudflare`, create the Worker secret with `npx wrangler secret put ONCHAIN_MCP_EDGE_SECRET`. The operator creates that value. No secret value is committed to this repository.
3. Set `compatibility_date` if needed, then run `npx wrangler deploy`.
4. The Worker sets `ONCHAIN_MCP_HTTP_ALLOWED_HOSTS` once at container start to the request hostname, and forwards the original Host in `X-Onchain-Original-Host`. The guard accepts Host `container` only when that forwarded host is on the allowlist. Public mode refuses to start without that allowlist.
5. Confirm `GET /health` and an MCP `list_templates` call.

The Worker in `cloudflare/src/index.ts` starts one container, waits for `/health`, and forwards streamable HTTP. The container needs outbound internet so it can read Base Sepolia. The Worker sets `X-Onchain-Edge-Secret` from the Worker secret binding when the container starts. The server trusts `CF-Connecting-IP` only when that header matches `ONCHAIN_MCP_EDGE_SECRET`. The edge secret does not authenticate users. A changed edge secret applies only after the container restarts. The secret is never logged or echoed.

## Other cheap hosts

Public mode is supported only behind Cloudflare with the edge secret. Other hosts run local mode, or they must add their own equivalent edge auth before they use public mode. A small container host can still run the same Dockerfile for local-mode or equivalent-auth setups (Fly.io, Railway, or a small VPS). Paid sign-up needs the founder's approval. Set `ONCHAIN_MCP_HTTP_ALLOWED_HOSTS` to that host's own hostname. Use only a keyless allowlisted Base Sepolia RPC. Do not put RPC keys in the image, the repository, or host environment variables. The public server is prepare-only and has no user authentication.

## What stays blocked

- Chain id 8453 and any mainnet RPC host
- Any contract address that is not on the pinned allowlist
- Signing, sending, key files, and key environment variables
