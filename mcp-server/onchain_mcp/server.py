"""OnChain MCP server, PREPARE-ONLY.

Run stdio (default):            python -m onchain_mcp.server
Run streamable HTTP (local):    python -m onchain_mcp.server --http --port 8651
Run streamable HTTP (hosted):   ONCHAIN_MCP_HTTP_PUBLIC=1 python -m onchain_mcp.server --http --host 0.0.0.0 --port 8080

No tool signs or sends. No key is loaded. Testnet only. Mainnet stays blocked.
"""
import argparse
import os
import sys
from typing import Any, Optional

from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations

from . import __version__
from .chain import ReadOnlyRpc, Refused
from .tools import NOTICE, Tools

INSTRUCTIONS = f"""{NOTICE}
Find a template (list_templates, get_template), check terms (validate_terms, quote_deal), get UNSIGNED transactions
(prepare_create_deal, prepare_action, prepare_approval), check them (simulate_tx) and read deals (get_deal_status, explain_deal).
Allowed chains: 31337 (local anvil) and 84532 (Base Sepolia). Targets must be on the pinned allowlist."""

server = MCPServer(name="onchain-prepare", title="OnChain templates, prepare-only", version=__version__,
                   instructions=INSTRUCTIONS)
RO = ToolAnnotations(read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=False)
PREP = ToolAnnotations(read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=False)

_tools: Optional[Tools] = None


class _RefusedTools:
    """Stand-in when the configuration is refused: every tool returns a clean refusal object."""

    def __init__(self, reason: str):
        self._reason = reason

    def __getattr__(self, name):
        def refused(*a, **kw):
            return {"tool": name, "ok": False, "refused": [self._reason], "notice": NOTICE}
        return refused


def T():
    global _tools
    if _tools is None:
        try:
            _tools = Tools()
        except Refused as e:
            # Configuration refused (for example a non-loopback ONCHAIN_MCP_RPC). Do not raise, so the SDK
            # does not log a traceback with local paths. The message never echoes the configured URL.
            return _RefusedTools(str(e))
    return _tools


def check_startup_config() -> Optional[str]:
    """Return a short refusal message if the RPC configuration is refused, else None."""
    try:
        ReadOnlyRpc()
    except Refused as e:
        return str(e)
    return None


@server.tool(annotations=RO)
def list_templates(chain_id: Optional[int] = None) -> dict[str, Any]:
    """READ-ONLY. List the v0 templates (escrow, milestone, split, JobBoard) with version and pinned address."""
    return T().list_templates(chain_id)


@server.tool(annotations=RO)
def get_template(template: str, chain_id: Optional[int] = None) -> dict[str, Any]:
    """READ-ONLY. Terms fields, actions and limits of one template."""
    return T().get_template(template, chain_id)


@server.tool(annotations=RO)
def validate_terms(template: str, terms: dict[str, Any], chain_id: Optional[int] = None,
                   from_address: Optional[str] = None) -> dict[str, Any]:
    """READ-ONLY. Check filled terms; with from_address also runs an eth_call simulation."""
    return T().validate_terms(template, terms, chain_id, from_address)


@server.tool(annotations=RO)
def quote_deal(template: str, price: int, chain_id: Optional[int] = None,
               milestone_count: Optional[int] = None) -> dict[str, Any]:
    """READ-ONLY. Fee and payout for a price under the template's current fee setting."""
    return T().quote_deal(template, price, chain_id, milestone_count)


@server.tool(annotations=RO)
def simulate_tx(unsigned_transaction: dict[str, Any], chain_id: Optional[int] = None) -> dict[str, Any]:
    """READ-ONLY. Check an unsigned transaction: pinned target, known function, eth_call result."""
    return T().simulate_tx(unsigned_transaction, chain_id)


@server.tool(annotations=RO)
def get_deal_status(template: str, deal_id: int, chain_id: Optional[int] = None, escrow: bool = False) -> dict[str, Any]:
    """READ-ONLY. State, parties, amounts and deadlines of a deal (escrow=true reads a JobBoard escrow deal)."""
    return T().get_deal_status(template, deal_id, chain_id, escrow)


@server.tool(annotations=RO)
def explain_deal(template: Optional[str] = None, deal_id: Optional[int] = None,
                 unsigned_transaction: Optional[dict[str, Any]] = None, chain_id: Optional[int] = None,
                 escrow: bool = False) -> dict[str, Any]:
    """READ-ONLY. Plain-language explanation of a deal or of an unsigned transaction."""
    return T().explain_deal(template, deal_id, unsigned_transaction, chain_id, escrow)


@server.tool(annotations=PREP)
def prepare_create_deal(template: str, terms: dict[str, Any], from_address: str,
                        chain_id: Optional[int] = None) -> dict[str, Any]:
    """PREPARE-ONLY. Unsigned transaction to propose a deal (or post a JobBoard job). Never signs or sends."""
    return T().prepare_create_deal(template, terms, from_address, chain_id)


@server.tool(annotations=PREP)
def prepare_action(template: str, action: str, from_address: str, args: Optional[dict[str, Any]] = None,
                   chain_id: Optional[int] = None, escrow: bool = False) -> dict[str, Any]:
    """PREPARE-ONLY. Unsigned transaction for a deal step. Refuses steps the current state does not allow."""
    return T().prepare_action(template, action, from_address, args, chain_id, escrow)


@server.tool(annotations=PREP)
def prepare_approval(from_address: str, spender: str, amount: int, chain_id: Optional[int] = None,
                     template: Optional[str] = None) -> dict[str, Any]:
    """PREPARE-ONLY. Unsigned approval of the test currency for a limited amount (below 2^128, never unlimited), to a
    pinned template contract. The amount is not compared with any deal amount."""
    return T().prepare_approval(from_address, spender, amount, chain_id, template)


@server.tool(annotations=PREP)
def prepare_counter_proposal(template: str, parent_deal_id: int, terms: dict[str, Any], from_address: str,
                             chain_id: Optional[int] = None) -> dict[str, Any]:
    """PREPARE-ONLY. Unsigned counterPropose transaction for an escrow or milestone offer (caller is the counterparty)."""
    return T().prepare_counter_proposal(template, parent_deal_id, terms, from_address, chain_id)


@server.tool(annotations=RO)
def prepare_signature_request(template: str, kind: str, deal_id: int, params: Optional[dict[str, Any]] = None,
                              chain_id: Optional[int] = None) -> dict[str, Any]:
    """READ-ONLY. Exact EIP-712 typed data for an off-chain signature (mutual_cancel, split_accept, mutual_settle,
    arbiter_accept, step_in_reaccept, step_in_fund). Never signs; the agent's own wallet signs."""
    return T().prepare_signature_request(template, kind, deal_id, params, chain_id)


@server.tool(annotations=PREP)
def check_signature(template: str, kind: str, deal_id: int, signatures: list[str],
                    params: Optional[dict[str, Any]] = None, typed_data: Optional[dict[str, Any]] = None,
                    from_address: Optional[str] = None, chain_id: Optional[int] = None,
                    prepare: bool = True) -> dict[str, Any]:
    """VERIFY-ONLY. Recover the signer of each supplied signature and compare with the expected signer; if all match,
    return the unsigned transaction that carries them. Never signs or sends."""
    return T().check_signature(template, kind, deal_id, signatures, params, typed_data, from_address, chain_id, prepare)


HTTP_HOST = "127.0.0.1"  # default bind; hosted mode sets --host and ONCHAIN_MCP_HTTP_PUBLIC=1


def http_bind_host(requested=None):
    from .http_guard import public_http_enabled
    host = requested or os.environ.get("ONCHAIN_MCP_HTTP_HOST") or HTTP_HOST
    if host in ("127.0.0.1", "localhost", "::1"):
        return host
    if public_http_enabled() and host in ("0.0.0.0", "::"):
        from .http_guard import allowed_public_hosts
        if not allowed_public_hosts():
            raise SystemExit("onchain MCP not started: public mode needs ONCHAIN_MCP_HTTP_ALLOWED_HOSTS")
        return host
    raise SystemExit("onchain MCP not started: public bind needs ONCHAIN_MCP_HTTP_PUBLIC=1")


def build_http_app(max_body=None, host=None):
    """Streamable HTTP app (stateless, JSON responses) wrapped with the request guard."""
    from .http_guard import MAX_BODY_BYTES, HttpGuard
    bind = host or HTTP_HOST
    inner = server.streamable_http_app(stateless_http=True, json_response=True,
                                       max_request_body_size=max_body or MAX_BODY_BYTES, host=bind)
    return HttpGuard(inner, max_body=max_body or MAX_BODY_BYTES)


def _reject_unknown_get_template_args():
    """get_template refuses unknown extra arguments, like the other argument checks in this draft."""
    tool = server._tool_manager.get_tool("get_template")
    model = tool.fn_metadata.arg_model
    model.model_config = type(model.model_config)({**model.model_config, "extra": "forbid"})
    model.model_rebuild(force=True)


_reject_unknown_get_template_args()


def main():
    import os
    ap = argparse.ArgumentParser()
    ap.add_argument("--http", action="store_true", help="streamable HTTP (stdio is the default)")
    ap.add_argument("--host", default=None, help="HTTP bind address (default 127.0.0.1)")
    ap.add_argument("--port", type=int, default=int(os.environ.get("PORT") or 8651))
    a = ap.parse_args()
    problem = check_startup_config()
    if problem:
        print(f"onchain MCP not started: {problem}", file=sys.stderr, flush=True)
        sys.exit(2)
    if a.http:
        import uvicorn
        host = http_bind_host(a.host)
        uvicorn.run(build_http_app(host=host), host=host, port=a.port, log_level="warning")
    else:
        from .stdio_lines import install
        install()
        server.run(transport="stdio")


if __name__ == "__main__":
    main()
