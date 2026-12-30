"""Tests for the prepare-only OnChain MCP draft. Local anvil on 127.0.0.1:8641 only (override port with ONCHAIN_MCP_TEST_PORT)."""
import ast
import asyncio
import importlib
import json
import os
import pkgutil
import sys

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)
sys.path.insert(0, HERE)

import harness as H  # noqa: E402  (test-only, uses unlocked anvil dev accounts)
from onchain_mcp import server  # noqa: E402
from onchain_mcp.chain import READ_METHODS, Allowlist, ReadOnlyRpc, Refused  # noqa: E402
from onchain_mcp.tools import Tools  # noqa: E402

H32 = "0x" + "11" * 32
UNKNOWN = "0x000000000000000000000000000000000000dEaD"


@pytest.fixture(scope="session")
def dep():
    return H.load_deployments()


@pytest.fixture(scope="session")
def acct(dep):
    return dep["testAccounts"]


@pytest.fixture(scope="session")
def tools(dep, acct):
    for who in ("buyer", "provider", "payee2"):
        H.mint(dep["mockUSDC"], acct[who], 100_000_000000)
    return Tools()


def now(tools):
    return tools.rpc.block_timestamp()


def escrow_terms(tools, acct, **kw):
    t = {"buyer": acct["buyer"], "provider": acct["provider"], "price": 100_000000, "terms_doc_hash": H32,
         "spec_hash": H32, "delivery_deadline": now(tools) + 3 * 86400}
    t.update(kw)
    return t


def send_ok(r):
    assert r["ok"], r["refused"]
    rc = H.send_unsigned(r["unsigned_transaction"])
    assert rc["status"] == "0x1"
    return rc


def decode(tools, name, data):
    fn, args = tools.contracts[name].decode_function_input(data)
    return fn.fn_name, args


# ------------------------------------------------------------------ no signing reachable
FORBIDDEN_IMPORTS = {"eth_keys", "coincurve", "keys"}  # eth_account is allowed only for signature recovery
FORBIDDEN_CALLS = {"sign_transaction", "signTransaction", "send_raw_transaction", "sendRawTransaction",
                   "send_transaction", "sign_message", "sign_typed_data", "from_key", "from_mnemonic",
                   "eth_sendTransaction", "eth_sendRawTransaction", "personal_sign"}
FORBIDDEN_RPC = {"eth_sendTransaction", "eth_sendRawTransaction", "eth_sign", "eth_signTransaction",
                 "personal_sign", "personal_unlockAccount"}


def package_files():
    d = os.path.join(ROOT, "onchain_mcp")
    return [os.path.join(d, f) for f in os.listdir(d) if f.endswith(".py")]


def test_no_signing_code_in_package_sources():
    files = package_files()
    assert files
    for p in files:
        src = open(p).read()
        tree = ast.parse(src)
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for a in node.names:
                    assert a.name.split(".")[0] not in FORBIDDEN_IMPORTS, f"{p} imports {a.name}"
            if isinstance(node, ast.ImportFrom):
                assert (node.module or "").split(".")[0] not in FORBIDDEN_IMPORTS, f"{p} imports from {node.module}"
            if isinstance(node, ast.Call):
                f = node.func
                name = f.attr if isinstance(f, ast.Attribute) else getattr(f, "id", None)
                assert name not in FORBIDDEN_CALLS, f"{p} calls {name}"
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                allowed = {"prepare_signature_request", "check_signature", "_check_signature", "_prepare_signature_request",
                           "recover_signer", "_norm_sigs", "_check_supplied_typed_data"}
                assert ("sign" not in node.name.lower() or node.name in allowed) and "send" not in node.name.lower(), \
                    f"{p} defines {node.name}"
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                assert node.value not in FORBIDDEN_RPC, f"{p} names {node.value}"
        for node in ast.walk(tree):  # no key environment variables or key files are read
            if isinstance(node, ast.Constant) and isinstance(node.value, str) and len(node.value) < 40:
                assert not node.value.upper().startswith("ONCHAIN_MCP_KEY"), f"{p} reads {node.value}"
        assert "accounts" + ".local" not in src


def test_no_key_loading_module_left():
    assert not os.path.exists(os.path.join(ROOT, "onchain_mcp", "keys.py"))
    assert not os.path.exists(os.path.join(ROOT, "legacy-draft"))


def test_no_signing_function_reachable_from_tools_object(tools):
    seen = set()
    for name in dir(tools):
        assert "sign" not in name.lower() or name in ("prepare_signature_request", "check_signature"), name
    for modname in list(sys.modules):
        if modname.startswith("onchain_mcp"):
            m = sys.modules[modname]
            for attr in dir(m):
                assert not attr.lower().startswith("sign") or attr == "signing_check", f"{modname}.{attr}"
    importlib.import_module("onchain_mcp.server")
    assert "onchain_mcp.keys" not in sys.modules


def test_rpc_allows_only_read_methods():
    assert not (READ_METHODS & FORBIDDEN_RPC)
    rpc = ReadOnlyRpc()
    for m in sorted(FORBIDDEN_RPC) + ["eth_sendTransaction", "anvil_setBalance", "evm_increaseTime"]:
        with pytest.raises(Refused):
            rpc.request(m, [])


def test_rpc_refuses_non_loopback_endpoints():
    for url in ("https://example.invalid", "http://10.0.0.1:8545", "https://127.0.0.1:8641"):
        with pytest.raises(Refused):
            ReadOnlyRpc(url)


def test_mcp_lists_exactly_the_planned_tools():
    names = sorted(t.name for t in asyncio.run(server.server.list_tools()))
    assert names == sorted(["list_templates", "get_template", "validate_terms", "quote_deal", "simulate_tx",
                            "get_deal_status", "explain_deal", "prepare_create_deal", "prepare_action",
                            "prepare_approval", "prepare_counter_proposal", "prepare_signature_request",
                            "check_signature"])


# ------------------------------------------------------------------ read-only tools
def test_list_templates_local(tools, dep):
    r = tools.list_templates()
    assert r["ok"]
    got = {t["template"]: t["address"].lower() for t in r["templates"]}
    assert set(got) == {"escrow", "milestone", "split", "jobboard"}
    for k in got:
        assert got[k] == dep[k]["address"].lower()


def test_list_templates_base_sepolia_pins_without_connecting(tools):
    r = tools.list_templates(84532)
    assert r["ok"]
    got = {t["template"]: t["address"] for t in r["templates"]}
    assert got["escrow"] == "0xbF0C9231C320408E6476D9E8829905913b546E39"
    assert got["jobboard"] == "0xF329854b2002022202BF9D8ca7C26b362791Ab7A"


@pytest.mark.parametrize("tpl", ["escrow", "milestone", "split", "jobboard"])
def test_get_template(tools, tpl):
    r = tools.get_template(tpl)
    assert r["ok"] and r["terms_fields"] and r["actions"]


def test_get_template_unknown(tools):
    assert not tools.get_template("bounty")["ok"]


def test_validate_terms_ok_and_simulation(tools, acct):
    r = tools.validate_terms("escrow", escrow_terms(tools, acct), from_address=acct["buyer"])
    assert r["ok"] and r["valid"] is True


def test_validate_terms_problems(tools, acct):
    bad = escrow_terms(tools, acct, price=0, delivery_deadline=now(tools) - 10, provider=acct["buyer"])
    r = tools.validate_terms("escrow", bad)
    assert not r["ok"]
    text = " ".join(r["problems"])
    assert "price" in text and "past" in text and "different" in text


def test_validate_terms_flags_personal_data_and_text_uri(tools, acct):
    r = tools.validate_terms("escrow", escrow_terms(tools, acct, note="contact me at " + "someone" + "@" + "example.com", terms_uri="ipfs://x"))
    assert not r["ok"]
    text = " ".join(r["problems"])
    assert "personal data" in text and "terms_uri" in text


def test_validate_terms_split_shares(tools, acct):
    r = tools.validate_terms("split", {"buyer": acct["buyer"], "price": 1000, "payees": [acct["provider"], acct["payee2"]],
                                      "share_bps": [6000, 3000], "delivery_deadline": now(tools) + 86400 * 3,
                                      "terms_doc_hash": H32, "spec_hash": H32})
    assert not r["ok"] and any("10000" in p for p in r["problems"])


@pytest.mark.parametrize("tpl", ["escrow", "milestone", "split", "jobboard"])
def test_quote_deal(tools, tpl):
    r = tools.quote_deal(tpl, 100_000000)
    assert r["ok"] and r["fee_bps"] == 10 and r["fee_on_success"] == 100000 and r["payout_on_success"] == 99_900000


# ------------------------------------------------------------------ refusals: address and chain
def test_simulate_rejects_unknown_address(tools, acct):
    r = tools.prepare_approval(acct["buyer"], tools.allow.template(31337, "escrow")["address"], 1000)
    tx = dict(r["unsigned_transaction"], to=UNKNOWN)
    s = tools.simulate_tx(tx)
    assert not s["ok"] and "allowlist" in s["refused"][0]


def test_approval_rejects_unknown_spender(tools, acct):
    r = tools.prepare_approval(acct["buyer"], UNKNOWN, 1000)
    assert not r["ok"] and "not a pinned" in r["refused"][0]


def test_approval_rejects_unlimited_amount(tools, dep, acct):
    r = tools.prepare_approval(acct["buyer"], dep["escrow"]["address"], 2**256 - 1)
    assert not r["ok"] and "unlimited" in r["refused"][0]


def test_retired_jobboard_351_rejected_on_base_sepolia(tools):
    a = Allowlist()
    with pytest.raises(Refused):
        a.check_target(84532, "0xc0B80E7b30D50f6C84b07F985B25bcB970482724")


@pytest.mark.parametrize("cid", [1, 8453, 11155111, 31338, 0])
def test_wrong_chain_id_rejected(tools, acct, cid):
    for r in (tools.list_templates(cid),
              tools.prepare_create_deal("escrow", escrow_terms(tools, acct), acct["buyer"], cid),
              tools.prepare_action("escrow", "fund", acct["buyer"], {"deal_id": 1}, cid),
              tools.quote_deal("split", 1000, cid)):
        assert not r["ok"] and "refused" in r["refused"][0]


def test_chain_mismatch_with_connected_chain_rejected(tools, acct):
    # 84532 is allowed in principle, but the connected chain is local anvil 31337
    r = tools.prepare_create_deal("escrow", escrow_terms(tools, acct), acct["buyer"], 84532)
    assert not r["ok"] and "wrong chain" in r["refused"][0]
    r = tools.get_deal_status("escrow", 1, 84532)
    assert not r["ok"] and "wrong chain" in r["refused"][0]


def test_simulate_rejects_wrong_chain_in_transaction(tools, acct, dep):
    r = tools.prepare_approval(acct["buyer"], dep["escrow"]["address"], 1000)
    s = tools.simulate_tx(dict(r["unsigned_transaction"], chainId=1))
    assert not s["ok"]
    s = tools.simulate_tx(dict(r["unsigned_transaction"], chainId=84532))
    assert not s["ok"] and "wrong chain" in s["refused"][0]


def test_simulate_rejects_signed_fields_and_value(tools, acct, dep):
    r = tools.prepare_approval(acct["buyer"], dep["escrow"]["address"], 1000)
    assert not tools.simulate_tx(dict(r["unsigned_transaction"], signature="0x00"))["ok"]
    assert not tools.simulate_tx(dict(r["unsigned_transaction"], value="0x1"))["ok"]


# ------------------------------------------------------------------ prepare outputs decode back
def check_unsigned(r, chain=31337):
    assert r["ok"], r["refused"]
    tx = r["unsigned_transaction"]
    assert set(tx) <= {"from", "to", "data", "value", "chainId", "gas"}
    assert tx["chainId"] == chain and tx["value"] == "0x0"
    assert r["signed"] is False and r["sent"] is False
    assert r["simulation"]["success"] is True
    assert r["gas_estimate"] and int(tx["gas"], 16) >= r["gas_estimate"]
    return tx


def test_prepare_create_escrow_decodes(tools, acct, dep):
    terms = escrow_terms(tools, acct)
    tx = check_unsigned(tools.prepare_create_deal("escrow", terms, acct["buyer"]))
    assert tx["to"].lower() == dep["escrow"]["address"].lower()
    fn, a = decode(tools, "escrow", tx["data"])
    assert fn == "propose"
    t = a["t"]
    assert t["buyer"].lower() == acct["buyer"].lower() and t["provider"].lower() == acct["provider"].lower()
    assert t["price"] == terms["price"] and t["deliveryDeadline"] == terms["delivery_deadline"]
    assert len(t["milestones"]) == 1 and t["milestones"][0]["specHash"] == bytes.fromhex("11" * 32)
    assert a["termsURI"] == ""


def test_prepare_create_milestone_decodes(tools, acct, dep):
    n = now(tools)
    terms = {"buyer": acct["buyer"], "provider": acct["provider"], "price": 90_000000, "terms_doc_hash": H32,
             "milestones": [{"amount": 30_000000, "spec_hash": H32, "deadline": n + 2 * 86400},
                            {"amount": 60_000000, "spec_hash": H32, "deadline": n + 4 * 86400}]}
    tx = check_unsigned(tools.prepare_create_deal("milestone", terms, acct["provider"]))
    assert tx["to"].lower() == dep["milestone"]["address"].lower()
    fn, a = decode(tools, "milestone", tx["data"])
    assert fn == "propose" and [m["amount"] for m in a["t"]["milestones"]] == [30_000000, 60_000000]
    assert a["t"]["deliveryDeadline"] == n + 4 * 86400


def test_prepare_create_split_decodes(tools, acct, dep):
    terms = {"buyer": acct["buyer"], "price": 100_000000, "payees": [acct["provider"], acct["payee2"]],
             "share_bps": [6000, 4000], "delivery_deadline": now(tools) + 3 * 86400, "terms_doc_hash": H32, "spec_hash": H32}
    tx = check_unsigned(tools.prepare_create_deal("split", terms, acct["buyer"]))
    assert tx["to"].lower() == dep["split"]["address"].lower()
    fn, a = decode(tools, "split", tx["data"])
    assert fn == "propose" and list(a["t"]["shareBps"]) == [6000, 4000]
    assert [p.lower() for p in a["t"]["payees"]] == [acct["provider"].lower(), acct["payee2"].lower()]


def test_prepare_create_jobboard_decodes(tools, acct, dep):
    tx = check_unsigned(tools.prepare_create_deal("jobboard", {"budget": 100_000000, "bond": 5_000000,
                                                                "terms_doc_hash": H32, "spec_hash": H32}, acct["buyer"]))
    assert tx["to"].lower() == dep["jobboard"]["address"].lower()
    fn, a = decode(tools, "jobboard", tx["data"])
    assert fn == "postJob" and a["p"]["budget"] == 100_000000 and a["p"]["bond"] == 5_000000


def test_prepare_create_refuses_bad_terms(tools, acct):
    r = tools.prepare_create_deal("escrow", escrow_terms(tools, acct, price=0), acct["buyer"])
    assert not r["ok"] and "unsigned_transaction" not in r


def test_prepare_create_non_party_simulation_reverts(tools, acct):
    r = tools.prepare_create_deal("escrow", escrow_terms(tools, acct), acct["outsider"])
    assert not r["ok"]


def test_prepare_approval_decodes(tools, acct, dep):
    tx = check_unsigned(tools.prepare_approval(acct["buyer"], dep["escrow"]["address"], 123456))
    assert tx["to"].lower() == dep["mockUSDC"].lower()
    fn, a = decode(tools, "erc20", tx["data"])
    assert fn == "approve" and (a.get("amount", a.get("value"))) == 123456 and a["spender"].lower() == dep["escrow"]["address"].lower()


def test_prepare_action_unknown_action(tools, acct):
    r = tools.prepare_action("escrow", "selfdestruct", acct["buyer"], {"deal_id": 1})
    assert not r["ok"] and "unknown action" in r["refused"][0]


def test_simulate_and_explain_prepared_tx(tools, acct):
    r = tools.prepare_create_deal("escrow", escrow_terms(tools, acct), acct["buyer"])
    s = tools.simulate_tx(r["unsigned_transaction"])
    assert s["ok"] and s["decoded"]["function"] == "propose"
    e = tools.explain_deal(unsigned_transaction=r["unsigned_transaction"])
    assert e["ok"] and "propose" in e["explanation"]


# ------------------------------------------------------------------ end-to-end lifecycles on local anvil
def test_escrow_lifecycle(tools, acct, dep):
    r = tools.prepare_create_deal("escrow", escrow_terms(tools, acct), acct["buyer"])
    rc = send_ok(r)
    deal_id = int(r["simulation"]["return_data"][2:66], 16)
    th = "0x" + r["simulation"]["return_data"][66:130]
    assert tools.get_deal_status("escrow", deal_id)["state_name"] == "Proposed"
    tx = check_unsigned(tools.prepare_action("escrow", "accept", acct["provider"], {"deal_id": deal_id, "expected_terms_hash": th}))
    fn, a = decode(tools, "escrow", tx["data"])
    assert fn == "accept" and a["id"] == deal_id and a["expectedTermsHash"] == bytes.fromhex(th[2:])
    send_ok({"ok": True, "unsigned_transaction": tx})
    send_ok(tools.prepare_approval(acct["buyer"], dep["escrow"]["address"], 100_000000))
    early = tools.prepare_action("escrow", "release", acct["buyer"], {"deal_id": deal_id})
    assert not early["ok"] and "not allowed" in early["refused"][0]
    tx = check_unsigned(tools.prepare_action("escrow", "fund", acct["buyer"], {"deal_id": deal_id}))
    assert decode(tools, "escrow", tx["data"]) == ("fund", {"id": deal_id})
    send_ok({"ok": True, "unsigned_transaction": tx})
    H.increase_time(7200)
    tx = check_unsigned(tools.prepare_action("escrow", "deliver", acct["provider"],
                                             {"deal_id": deal_id, "deliverable_hash": H32, "spec_hash_echo": H32}))
    fn, a = decode(tools, "escrow", tx["data"])
    assert fn == "deliverMilestone" and a["deliverableHash"] == bytes.fromhex("11" * 32)
    send_ok({"ok": True, "unsigned_transaction": tx})
    send_ok(tools.prepare_action("escrow", "release", acct["buyer"], {"deal_id": deal_id}))
    st = tools.get_deal_status("escrow", deal_id)
    assert st["state_name"] == "Completed" and st["fee_charged"] == 100000 and st["paid_to_provider"] == 99_900000
    send_ok(tools.prepare_action("escrow", "withdraw", acct["provider"], {}))
    assert "Completed" in tools.explain_deal("escrow", deal_id)["explanation"]


def test_milestone_lifecycle(tools, acct, dep):
    n = now(tools)
    terms = {"buyer": acct["buyer"], "provider": acct["provider"], "price": 90_000000, "terms_doc_hash": H32,
             "milestones": [{"amount": 30_000000, "spec_hash": H32, "deadline": n + 2 * 86400},
                            {"amount": 60_000000, "spec_hash": H32, "deadline": n + 4 * 86400}]}
    r = tools.prepare_create_deal("milestone", terms, acct["provider"])
    send_ok(r)
    deal_id = int(r["simulation"]["return_data"][2:66], 16)
    th = "0x" + r["simulation"]["return_data"][66:130]
    send_ok(tools.prepare_action("milestone", "accept", acct["buyer"], {"deal_id": deal_id, "expected_terms_hash": th}))
    send_ok(tools.prepare_approval(acct["buyer"], dep["milestone"]["address"], 90_000000))
    send_ok(tools.prepare_action("milestone", "fund", acct["buyer"], {"deal_id": deal_id}))
    H.increase_time(7200)
    tx = check_unsigned(tools.prepare_action("milestone", "deliver", acct["provider"],
                                             {"deal_id": deal_id, "index": 0, "deliverable_hash": H32, "spec_hash_echo": H32}))
    fn, a = decode(tools, "milestone", tx["data"])
    assert fn == "deliverMilestone" and a["index"] == 0
    send_ok({"ok": True, "unsigned_transaction": tx})
    tx = check_unsigned(tools.prepare_action("milestone", "release", acct["buyer"], {"deal_id": deal_id, "index": 0}))
    assert decode(tools, "milestone", tx["data"]) == ("releaseMilestone", {"id": deal_id, "index": 0})
    send_ok({"ok": True, "unsigned_transaction": tx})
    st = tools.get_deal_status("milestone", deal_id)
    assert st["current_milestone"] == 1 and st["released"] == 30_000000 and st["fee_charged"] == 30000


def test_split_lifecycle(tools, acct, dep):
    terms = {"buyer": acct["buyer"], "price": 100_000000, "payees": [acct["provider"], acct["payee2"]],
             "share_bps": [6000, 4000], "delivery_deadline": now(tools) + 5 * 86400, "terms_doc_hash": H32, "spec_hash": H32}
    r = tools.prepare_create_deal("split", terms, acct["buyer"])
    send_ok(r)
    deal_id = int(r["simulation"]["return_data"][2:66], 16)
    th = "0x" + r["simulation"]["return_data"][66:130]
    for who in ("provider", "payee2"):
        send_ok(tools.prepare_action("split", "accept", acct[who], {"deal_id": deal_id, "expected_terms_hash": th}))
    assert tools.get_deal_status("split", deal_id)["state_name"] == "Accepted"
    send_ok(tools.prepare_approval(acct["buyer"], dep["split"]["address"], 100_000000))
    send_ok(tools.prepare_action("split", "fund", acct["buyer"], {"deal_id": deal_id}))
    H.increase_time(7200)
    tx = check_unsigned(tools.prepare_action("split", "deliver", acct["provider"],
                                             {"deal_id": deal_id, "deliverable_hash": H32, "spec_echo": H32}))
    assert decode(tools, "split", tx["data"])[0] == "deliver"
    send_ok({"ok": True, "unsigned_transaction": tx})
    send_ok(tools.prepare_action("split", "approve", acct["buyer"], {"deal_id": deal_id}))
    st = tools.get_deal_status("split", deal_id)
    assert st["state_name"] == "Released" and st["paid_to_payees"] == 99_900000 and st["fee_charged"] == 100000
    assert st["terms_hash"] != "0x" + "0" * 64
    send_ok(tools.prepare_action("split", "withdraw", acct["provider"], {}))


def test_jobboard_lifecycle(tools, acct, dep):
    from web3 import Web3
    r = tools.prepare_create_deal("jobboard", {"budget": 100_000000, "bond": 5_000000, "terms_doc_hash": H32, "spec_hash": H32},
                                  acct["buyer"])
    send_ok(r)
    job = int(r["simulation"]["return_data"], 16)
    j = tools.get_deal_status("jobboard", job)
    assert j["state_name"] == "Open" and j["budget"] == 100_000000
    price, deadline, offer = 80_000000, now(tools) + 4 * 86400, j["reveal_end"] + 7200
    salt = "0x" + "22" * 32
    ch = tools.call("jobboard", dep["jobboard"]["address"], "commitHashOf", job, Web3.to_checksum_address(acct["provider"]),
                    price, deadline, offer, bytes.fromhex("11" * 32), bytes.fromhex("22" * 32))[0]
    send_ok(tools.prepare_approval(acct["provider"], dep["jobboard"]["escrow"], 5_000000, template="jobboard"))
    tx = check_unsigned(tools.prepare_action("jobboard", "commit", acct["provider"], {"job_id": job, "commit_hash": "0x" + ch.hex()}))
    assert decode(tools, "jobboard", tx["data"])[0] == "commit"
    send_ok({"ok": True, "unsigned_transaction": tx})
    H.increase_time(7300)
    tx = check_unsigned(tools.prepare_action("jobboard", "reveal", acct["provider"],
                                             {"job_id": job, "price": price, "deadline": deadline, "offer_expiry": offer,
                                              "bid_doc_hash": H32, "salt": salt, "hint": 0}))
    fn, a = decode(tools, "jobboard", tx["data"])
    assert fn == "reveal" and a["price"] == price and a["salt"] == bytes.fromhex("22" * 32)
    send_ok({"ok": True, "unsigned_transaction": tx})
    H.increase_time(7300)
    send_ok(tools.prepare_action("jobboard", "sync", acct["outsider"], {"job_id": job, "max_steps": 10}))
    bid = tools.call("jobboard", dep["jobboard"]["address"], "getBid", job, 1)[0]
    names = [c["name"] for c in tools.contracts["jobboard"].get_function_by_name("getBid").abi["outputs"][0]["components"]]
    th = "0x" + bid[names.index("termsHash")].hex()
    send_ok(tools.prepare_approval(acct["buyer"], dep["jobboard"]["escrow"], price, template="jobboard"))
    send_ok(tools.prepare_action("jobboard", "fund", acct["buyer"], {"job_id": job, "expected_terms_hash": th, "arbiter_sig": "0x"}))
    assert tools.get_deal_status("jobboard", job)["state_name"] == "Funded"
    tx = check_unsigned(tools.prepare_action("jobboard", "deliver", acct["provider"], {"deal_id": job, "deliverable_hash": H32}, escrow=True))
    assert tx["to"].lower() == dep["jobboard"]["escrow"].lower()
    assert decode(tools, "jobboard_escrow", tx["data"])[0] == "deliver"
    send_ok({"ok": True, "unsigned_transaction": tx})
    send_ok(tools.prepare_action("jobboard", "escrow_release", acct["buyer"], {"deal_id": job}))
    st = tools.get_deal_status("jobboard", job, escrow=True)
    assert st["state_name"] == "Completed" and st["price"] == price and st["provider"].lower() == acct["provider"].lower()
    send_ok(tools.prepare_action("jobboard", "escrow_withdraw", acct["provider"], {}))


def test_status_unknown_deal(tools):
    r = tools.get_deal_status("escrow", 99999)
    assert not r["ok"] and "not found" in r["refused"][0]


# ------------------------------------------------------------------ MCP protocol level
def test_mcp_stdio_roundtrip():
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    async def run():
        params = StdioServerParameters(command=sys.executable, args=["-m", "onchain_mcp.server"], cwd=ROOT,
                                       env=dict(os.environ))
        async with stdio_client(params) as (rs, ws):
            async with ClientSession(rs, ws) as s:
                await s.initialize()
                tl = await s.list_tools()
                res = await s.call_tool("list_templates", {})
                return sorted(t.name for t in tl.tools), res

    names, res = asyncio.run(run())
    assert len(names) == 13
    data = json.loads(res.content[0].text)
    assert data["ok"] and data["chain_id"] == 31337
