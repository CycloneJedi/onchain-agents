# Host the OnChain MCP server

Testnet only: Base Sepolia, chain id 84532. The server never signs, never sends, and never holds keys or funds. Mainnet stays blocked. Not audited.

Nothing in this repository deploys a host or creates an account. These notes are instructions only.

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
  -e ONCHAIN_MCP_HTTP_ALLOWED_HOSTS=localhost,127.0.0.1 \
  onchain-mcp
```

The container listens on `0.0.0.0:8080`. Put TLS in front of it.

## Preferred host: Cloudflare Containers

Cloudflare Containers can run this Dockerfile. This is the preferred host.

Cost: Workers Paid is listed at $5 per month. Containers have no free tier. A `basic` instance that sleeps when idle can stay near that plan at low traffic. An always-on instance costs more. Check the current Cloudflare Containers pricing page before you sign up. Sign-up and deploy need the founder's approval.

Instructions, after that approval:

1. Install Wrangler and Docker on the machine that will deploy.
2. From `mcp-server/cloudflare`, set `compatibility_date` if needed, then run `npx wrangler deploy`.
3. The Worker sets `ONCHAIN_MCP_HTTP_ALLOWED_HOSTS` to the request hostname and `container`, and forwards the original Host in `X-Onchain-Original-Host`. Public mode refuses to start without that allowlist.
4. Confirm `GET /health` and an MCP `list_templates` call.

The Worker in `cloudflare/src/index.ts` starts one container, waits for `/health`, and forwards streamable HTTP. The container needs outbound internet so it can read Base Sepolia. Rate limits use `CF-Connecting-IP` when public mode is on.

## Other cheap hosts

If Cloudflare is not practical, a small container host in the $5 to $20 per month range can run the same Dockerfile (Fly.io, Railway, or a small VPS). Paid sign-up needs the founder's approval. Use only a keyless allowlisted Base Sepolia RPC. Do not put RPC keys in the image, the repository, or host environment variables.

## What stays blocked

- Chain id 8453 and any mainnet RPC host
- Any contract address that is not on the pinned allowlist
- Signing, sending, key files, and key environment variables
